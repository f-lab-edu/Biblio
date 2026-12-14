import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from time import monotonic
from typing import Any

from src.infra.queue.broker import BrokerClient, BrokerMessage
from src.infra.queue.worker_session import WorkerSession
from src.schemas.messages import MessageType


_RESCAN_AFTER_CLAIMS = 16
_RESCAN_AFTER_SECONDS = 0.25


@dataclass(frozen=True, slots=True)
class _ScanPosition:
    visible_at: datetime
    expires: float
    claims: int

    def usable(self, now: float) -> bool:
        return self.claims < _RESCAN_AFTER_CLAIMS and now < self.expires


def _visible_sql(queue: str, window: str) -> str:
    return f"""
        SELECT q.msg_id, q.vt FROM {queue} AS q
        WHERE {window} AND q.vt <= statement_timestamp()
          AND (q.read_ct = 0 OR NOT EXISTS (
              SELECT FROM pipeline_consumer_slot AS active
              WHERE active.queue_name = $1 AND active.message_id = q.msg_id
          ))
        ORDER BY q.vt LIMIT 1 FOR UPDATE SKIP LOCKED
    """


@lru_cache(maxsize=len(MessageType))
def _claim_sql(queue_name: str) -> str:
    # Only enum literals may be interpolated as PGMQ table names.
    queue = "pgmq.q_" + MessageType(queue_name).value.lower()
    # Use PGMQ's visibility index directly. Equal vt values have no ordering dependency.
    # Row locks serialize first delivery. Recheck ownership if a read message becomes visible again.
    return f"""
        WITH following AS MATERIALIZED (
            {_visible_sql(queue, "q.vt >= COALESCE($3::timestamptz, '-infinity'::timestamptz)")}
        ), skipped AS MATERIALIZED (
            {_visible_sql(queue, "q.vt < $3 AND NOT EXISTS (SELECT FROM following)")}
        ), visible AS MATERIALIZED (
            SELECT * FROM following UNION ALL SELECT * FROM skipped
        ), available AS MATERIALIZED (
            SELECT slot, message_id FROM pipeline_consumer_slot AS s
            WHERE queue_name = $1 AND CASE
                WHEN owner IS NULL THEN EXISTS (SELECT FROM visible)
                WHEN owner = $2 THEN false
                WHEN pg_try_advisory_xact_lock(hashtext('pipeline_owner'), owner) THEN
                    EXISTS (
                        SELECT FROM {queue} q WHERE q.msg_id = s.message_id
                        FOR UPDATE SKIP LOCKED
                    )
                ELSE false
            END
            ORDER BY message_id NULLS LAST, slot
            LIMIT 1 FOR UPDATE SKIP LOCKED
        ), candidate AS (
            SELECT slot, message_id AS interrupted,
                   COALESCE(message_id, (SELECT msg_id FROM visible)) AS id
            FROM available
        ), delivery AS (
            UPDATE {queue} AS q
            SET vt = 'infinity', last_read_at = statement_timestamp(),
                read_ct = q.read_ct + (c.interrupted IS NULL)::int
            FROM candidate c WHERE q.msg_id = c.id
            RETURNING c.slot, q.msg_id, q.message, q.enqueued_at, q.read_ct,
                      CASE WHEN c.interrupted IS NULL THEN (SELECT vt FROM visible) END AS visible_at
        )
        UPDATE pipeline_consumer_slot AS s SET owner = $2, message_id = d.msg_id
        FROM delivery d WHERE s.queue_name = $1 AND s.slot = d.slot
        RETURNING d.msg_id, d.message, d.enqueued_at, d.read_ct, d.visible_at
    """


_RELEASE = """
    WITH released AS (
        UPDATE pipeline_consumer_slot SET owner = NULL, message_id = NULL
        WHERE queue_name = $1 AND owner = $2 AND message_id = $3
        RETURNING slot
    )
"""


class PGMQBrokerClient(BrokerClient):
    def __init__(self, pool: WorkerSession) -> None:
        self._pool = pool
        self._positions: dict[str, _ScanPosition] = {}

    async def enqueue(self, queue_name: str, payload: dict) -> None:
        async with self._pool.acquire() as connection:
            await connection.execute("SELECT pgmq.send($1, $2::jsonb)", queue_name, json.dumps(payload))

    # pgmq에서 메세지 가져옴
    async def consume(self, queue_name: str, *, limit: int = 1) -> list[BrokerMessage]:
        if limit != 1:
            raise ValueError("A consumer may only reserve one delivery at a time")
        query = _claim_sql(queue_name)
        async with self._pool.acquire() as connection:
            now = monotonic()
            position = self._positions.pop(queue_name, None)
            if position and not position.usable(now):
                position = None
            lower = position.visible_at if position else None
            row = await connection.fetchrow(query, queue_name, self._pool.owner, lower)
            if row is None:
                return []
            if row["visible_at"] is not None:
                self._positions[queue_name] = _ScanPosition(
                    visible_at=row["visible_at"],
                    expires=position.expires if position else now + _RESCAN_AFTER_SECONDS,
                    claims=position.claims + 1 if position else 1,
                )
            return [self._to_broker_message(row)]

    # consume에서 가져온 한행을 내부 메세지로 변환
    def _to_broker_message(
        self,
        row: Mapping[str, Any],
    ) -> BrokerMessage:
        return BrokerMessage(
            receipt_handle=str(row["msg_id"]),
            payload=self._normalize_payload(row["message"]),
            enqueued_at=row["enqueued_at"],
            read_ct=int(row["read_ct"]),
        )

    async def retry(self, queue_name: str, message: BrokerMessage, delay_sec: int) -> None:
        async with self._pool.acquire() as connection:
            result = await connection.fetchval(
                _RELEASE + "SELECT (pgmq.set_vt($1, $3, $4::integer)).msg_id FROM released",
                queue_name, self._pool.owner, int(message.receipt_handle), delay_sec,
            )
            if result is None:
                raise RuntimeError("Retry lost ownership of the delivery")

    async def ack(self, queue_name: str, receipt_handle: str) -> None:
        async with self._pool.acquire() as connection:
            archived = await connection.fetchval(
                _RELEASE + "SELECT pgmq.archive($1, $3) FROM released",
                queue_name, self._pool.owner, int(receipt_handle),
            )
            if not archived:
                raise RuntimeError("Acknowledgement lost ownership of the delivery")

    @staticmethod
    def _normalize_payload(raw_payload: Any) -> dict:
        if isinstance(raw_payload, dict):
            return raw_payload
        if isinstance(raw_payload, str):
            parsed = json.loads(raw_payload)
            if not isinstance(parsed, dict):
                raise TypeError("PGMQ message payload must decode to a JSON object")
            return parsed
        return dict(raw_payload)
