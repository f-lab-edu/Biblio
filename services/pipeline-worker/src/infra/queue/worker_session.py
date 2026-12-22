"""A worker owns one PostgreSQL session and a fixed allocation of ORM connections."""
import asyncio
import json
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import asyncpg

from src.schemas.messages import MessageType


OWNER_TCP_KEEPALIVES_IDLE_SEC = 15
OWNER_TCP_KEEPALIVES_INTERVAL_SEC = 5
OWNER_TCP_KEEPALIVES_COUNT = 3


def _build_owner_server_settings(
    *,
    tcp_keepalives_idle_sec: int,
    tcp_keepalives_interval_sec: int,
    tcp_keepalives_count: int,
) -> dict[str, str]:
    values = (
        tcp_keepalives_idle_sec,
        tcp_keepalives_interval_sec,
        tcp_keepalives_count,
    )
    if any(isinstance(value, bool) or not isinstance(value, int) or value < 1 for value in values):
        raise ValueError("Worker owner TCP keepalive settings must be positive integers")
    return {
        "application_name": "pipeline-owner",
        "tcp_keepalives_idle": str(tcp_keepalives_idle_sec),
        "tcp_keepalives_interval": str(tcp_keepalives_interval_sec),
        "tcp_keepalives_count": str(tcp_keepalives_count),
    }


class WorkerCapacityError(RuntimeError):
    """Another worker already reserved the remaining database capacity."""


class WorkerSession:
    def __init__(self, connection: asyncpg.Connection, owner: int) -> None:
        self._connection = connection
        self._mutex = asyncio.Lock()
        self.owner = owner
        self.lost = asyncio.Event()
        connection.add_termination_listener(lambda _: self.lost.set())

    @classmethod
    async def open(
        cls,
        dsn: str,
        limits: dict[str, int],
        *,
        db_budget: int,
        pool_size: int,
        tcp_keepalives_idle_sec: int = OWNER_TCP_KEEPALIVES_IDLE_SEC,
        tcp_keepalives_interval_sec: int = OWNER_TCP_KEEPALIVES_INTERVAL_SEC,
        tcp_keepalives_count: int = OWNER_TCP_KEEPALIVES_COUNT,
    ) -> "WorkerSession":
        if not 0 < pool_size < db_budget or not limits:
            raise ValueError("Worker database budget must cover the pool and its owner session")
        if any(MessageType(name).value != name or limit < 1 for name, limit in limits.items()):
            raise ValueError("Invalid consumer limits")
        server_settings = _build_owner_server_settings(
            tcp_keepalives_idle_sec=tcp_keepalives_idle_sec,
            tcp_keepalives_interval_sec=tcp_keepalives_interval_sec,
            tcp_keepalives_count=tcp_keepalives_count,
        )
        try:
            connection = await asyncpg.connect(
                dsn,
                timeout=10,
                command_timeout=10,
                server_settings=server_settings,
            )
        except asyncpg.TooManyConnectionsError as error:
            raise WorkerCapacityError("PostgreSQL refused another pipeline owner session") from error
        owner = secrets.randbits(31)
        try:
            async with connection.transaction():
                await connection.execute("SELECT pg_advisory_xact_lock(hashtext('pipeline_init'))")
                server_limit = int(await connection.fetchval("SHOW max_connections"))
                db_budget = min(db_budget, server_limit // 3)
                await cls._configure(connection, limits, db_budget, pool_size)
                await cls._reserve(connection, owner, db_budget // (pool_size + 1))
            # A generic plan cached while PGMQ is empty can sort the entire next burst.
            # Scope the index preference to this queue connection, outside the ORM pool.
            await connection.execute("SET enable_seqscan = off")
            return cls(connection, owner)
        except BaseException:
            await connection.close()
            raise

    @staticmethod
    async def _reserve(connection: asyncpg.Connection, owner: int, workers: int) -> None:
        acquired = await connection.fetchval(
            "SELECT pg_try_advisory_lock(hashtext('pipeline_owner'), $1)", owner,
        )
        if not acquired or await connection.fetchval(
            "SELECT EXISTS (SELECT FROM pipeline_consumer_slot WHERE owner=$1)", owner,
        ):
            raise WorkerCapacityError("Worker session identity collision")
        for position in range(workers):
            if await connection.fetchval(
                "SELECT pg_try_advisory_lock(hashtext('pipeline_worker'), $1)", position,
            ):
                await connection.execute("SELECT pg_advisory_lock_shared(hashtext('pipeline_policy'))")
                return
        raise WorkerCapacityError("Pipeline database connection budget exhausted")

    @staticmethod
    async def _configure(
        connection: asyncpg.Connection, limits: dict[str, int], budget: int, pool_size: int,
    ) -> None:
        policy = json.dumps(dict(queues=limits, budget=budget, pool_size=pool_size))
        matches = await connection.fetchval(
            "SELECT limits = $1::jsonb FROM pipeline_worker_policy WHERE singleton", policy,
        )
        if matches:
            return
        if not await connection.fetchval(
            "SELECT pg_try_advisory_xact_lock(hashtext('pipeline_policy'))"
        ):
            raise ValueError("Inconsistent limits across live pipeline workers")
        missing = await connection.fetch("""
            SELECT queue FROM unnest($1::text[]) queue
            WHERE to_regclass('pgmq.q_' || lower(queue)) IS NULL
               OR to_regclass('pgmq.a_' || lower(queue)) IS NULL
        """, list(limits))
        for row in missing:
            await connection.execute("SELECT pgmq.create($1)", row["queue"])
        # Only a stopped fleet may change the policy. Make interrupted deliveries visible again.
        interrupted = await connection.fetch(
            "SELECT DISTINCT queue_name FROM pipeline_consumer_slot WHERE owner IS NOT NULL"
        )
        for row in interrupted:
            name = MessageType(row["queue_name"]).value
            # The next ordinary claim increments read_ct. A crash is not a business retry,
            # but still counts toward per-message abnormal handoffs.
            await connection.execute(f"""
                WITH restored AS (
                    UPDATE pgmq.q_{name.lower()} q
                    SET vt = statement_timestamp(), read_ct = greatest(q.read_ct - 1, 0)
                    FROM pipeline_consumer_slot s
                    WHERE s.queue_name = $1 AND s.message_id = q.msg_id AND s.owner IS NOT NULL
                    RETURNING q.msg_id
                )
                INSERT INTO pipeline_message_handoff (queue_name, message_id, handoff_count)
                SELECT $1, msg_id, 1 FROM restored
                ON CONFLICT (queue_name, message_id)
                DO UPDATE SET handoff_count = pipeline_message_handoff.handoff_count + 1
            """, name)
        await connection.execute("DELETE FROM pipeline_consumer_slot")
        await connection.executemany("""
            INSERT INTO pipeline_consumer_slot(queue_name, slot)
            SELECT $1, generate_series(1, $2::integer)
        """, limits.items())
        await connection.execute("""
            INSERT INTO pipeline_worker_policy(singleton, limits) VALUES (true, $1::jsonb)
            ON CONFLICT (singleton) DO UPDATE SET limits = excluded.limits
        """, policy)

    async def release_owned(self) -> int:
        """Release slots held by this session during graceful shutdown without counting a crash."""
        if self.lost.is_set():
            return 0
        async with self.acquire() as connection:
            async with connection.transaction():
                queues = await connection.fetch(
                    """
                    SELECT DISTINCT queue_name
                    FROM pipeline_consumer_slot
                    WHERE owner = $1 AND message_id IS NOT NULL
                    ORDER BY queue_name
                    """,
                    self.owner,
                )
                released_total = 0
                for row in queues:
                    name = MessageType(row["queue_name"]).value
                    released_count = await connection.fetchval(
                        f"""
                        WITH held AS MATERIALIZED (
                            SELECT message_id FROM pipeline_consumer_slot
                            WHERE queue_name = $1 AND owner = $2 AND message_id IS NOT NULL
                            FOR UPDATE
                        ), released AS (
                            UPDATE pipeline_consumer_slot
                            SET owner = NULL, message_id = NULL
                            WHERE queue_name = $1 AND owner = $2 AND message_id IS NOT NULL
                        ), restored AS (
                            UPDATE pgmq.q_{name.lower()} AS q
                            SET vt = statement_timestamp(),
                                read_ct = greatest(q.read_ct - 1, 0)
                            FROM held h
                            WHERE q.msg_id = h.message_id
                            RETURNING q.msg_id
                        )
                        SELECT count(*) FROM restored
                        """,
                        name,
                        self.owner,
                    )
                    released_total += int(released_count or 0)
                return released_total

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[asyncpg.Connection]:
        async with self._mutex:
            if self.lost.is_set():
                raise ConnectionError("Pipeline worker session lost")
            try:
                yield self._connection
            except BaseException:
                # A lost reply may have committed a delivery. Fence all further use of this session.
                self.lost.set()
                raise

    async def close(self) -> None:
        await self._connection.close(timeout=5)
