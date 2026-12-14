"""Measure writes and latency for empty queue checks on real worker sessions."""
import asyncio
import json
import statistics
import time
from contextlib import AsyncExitStack

from src.infra.queue.pgmq_client import PGMQBrokerClient, _claim_sql
from src.infra.queue.worker_session import WorkerSession
from src.schemas.messages import MessageType
from .safety import check_memory, guarded_db, limited_login, service_url

QUEUES = tuple(stage.value for stage in MessageType)
LIMITS = dict.fromkeys(QUEUES, 4)
WORKERS = 8
ROUNDS = 60
INTERVAL = 0.1


async def prepare_queues(db):
    for name in QUEUES:
        await db.execute("SELECT pgmq.create($1)", name)
        if await db.fetchval(f"SELECT EXISTS (SELECT FROM pgmq.q_{name.lower()})"):
            raise RuntimeError(f"Nonempty queue {name}")


async def empty_plan(session):
    query = "EXPLAIN (ANALYZE, WAL, BUFFERS, TIMING OFF, FORMAT JSON) " + _claim_sql(QUEUES[0])
    async with session.acquire() as connection:
        result = json.loads(await connection.fetchval(query, QUEUES[0], session.owner, None))[0]["Plan"]
    assert not result["Actual Rows"]
    return {key: result[key] for key in ("WAL Records", "WAL Bytes", "Shared Hit Blocks")}


async def poll(client, name, rounds):
    durations = []
    for index in range(rounds):
        if index:
            await asyncio.sleep(INTERVAL)
        start = time.perf_counter()
        messages = await client.consume(name)
        assert not messages
        durations.append((time.perf_counter() - start) * 1000)
    return durations


async def run_rounds(db, clients, rounds):
    check_memory()
    before = await db.fetchval("SELECT pg_current_wal_insert_lsn()")
    start = time.perf_counter()
    async with asyncio.TaskGroup() as group:
        tasks = [
            group.create_task(poll(client, queue, rounds))
            for client in clients for queue in QUEUES
        ]
    elapsed = time.perf_counter() - start
    written = await db.fetchval("SELECT pg_wal_lsn_diff(pg_current_wal_insert_lsn(), $1)::bigint", before)
    durations = sorted(value for task in tasks for value in task.result())
    assert len(durations) == rounds * len(QUEUES) * len(clients)
    return dict(checks=len(durations), workers=len(clients), seconds=elapsed, wal_bytes=written,
                p50_ms=statistics.median(durations), p95_ms=durations[len(durations)*95//100])


async def measure(db, stack):
    sessions = []
    for _ in range(WORKERS):
        session = await WorkerSession.open(
            service_url("owner").replace("+asyncpg", ""), LIMITS, db_budget=32, pool_size=3,
        )
        stack.push_async_callback(session.close)
        sessions.append(session)
    clients = [PGMQBrokerClient(session) for session in sessions]
    await run_rounds(db, clients, 6)
    print(json.dumps(dict(plan=await empty_plan(sessions[0]))), flush=True)
    for count in (1, WORKERS, WORKERS, 1):
        print(json.dumps(await run_rounds(db, clients[:count], ROUNDS)), flush=True)


async def main():
    db = await guarded_db()
    try:
        await prepare_queues(db)
        async with limited_login(db, "owner", QUEUES):
            try:
                async with AsyncExitStack() as stack:
                    await measure(db, stack)
            finally:
                await db.execute("DELETE FROM pipeline_consumer_slot; DELETE FROM pipeline_worker_policy")
    finally:
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
