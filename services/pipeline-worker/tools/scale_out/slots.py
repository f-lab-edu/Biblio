"""Compare a full consumer slot against the historical full scheduler, without media I/O."""
import asyncio
import json
import os
import statistics
import time
from contextlib import AsyncExitStack
from uuid import uuid4

from src.infra.queue.pgmq_client import PGMQBrokerClient, _claim_sql
from src.infra.queue.worker_session import WorkerCapacityError, WorkerSession
from .safety import OUT, check_memory, guarded_db, limited_login, monitor, service_url

QUEUE = "NORMALIZE_VIDEO"
LIMITS = {QUEUE: 1}


async def seed(db, count, tag):
    for offset in range(0, count, 1000):
        check_memory()
        await db.execute("""
            SELECT pgmq.send_batch('NORMALIZE_VIDEO', array_agg(jsonb_build_object(
                'trace_id', $1::uuid, 'video_id', gen_random_uuid(), 'pipeline_run_id', gen_random_uuid(),
                'message_type', 'NORMALIZE_VIDEO', 'attempt', 1, 'payload_version', 'v1',
                'pipeline_version', 'work-unit-v1', 'issued_at', now()
            ))) FROM generate_series(1, $2::int)
        """, tag, min(1000, count-offset))


async def discard_seed(db, tag):
    for table in ("q_normalize_video", "a_normalize_video"):
        await db.execute(f"DELETE FROM pgmq.{table} WHERE message->>'trace_id'=$1", str(tag))


async def open_fleet(stack, db):
    parallelism = int(os.getenv("SLOTS_PARALLEL", "8"))
    if not 1 <= parallelism <= 64 or parallelism + 10 >= int(await db.fetchval("show max_connections")):
        raise ValueError("Insufficient connection headroom for this test")
    admission = asyncio.Semaphore(parallelism)

    async def reserve():
        async with admission:
            try:
                session = await WorkerSession.open(service_url("owner").replace("+asyncpg", ""), LIMITS, db_budget=32, pool_size=3)
            except WorkerCapacityError:
                return None
            stack.push_async_callback(session.close)
            planner = os.environ.get("SLOTS_PLAN")
            if planner in {"cached", "custom"}:
                async with session.acquire() as db:
                    await db.execute("SET enable_seqscan = on")
                    if planner == "custom":
                        await db.execute("SET plan_cache_mode = force_custom_plan")
            return PGMQBrokerClient(session)

    stats = {}
    async with asyncio.TaskGroup() as group:
        sampler = group.create_task(monitor(db, stats))
        attempts = await asyncio.gather(*(reserve() for _ in range(64)))
        sampler.cancel()
    clients = [client for client in attempts if client is not None]
    print(json.dumps(dict(attempts=len(attempts), admitted=len(clients), reserved=len(clients)*4,
                          parallelism=parallelism, **stats)), flush=True)
    assert stats["peak_workers_admitted"] <= 8
    if os.environ.get("SCALE_ROLE_LIMITS") == "1":
        assert stats["peak_worker_connections"] <= 8
    assert len(clients) == 8
    return clients


async def capture_plan(client, size):
    label = os.environ.get("SLOTS_PLAN")
    if not label or not label.isalnum() or size != 100000:
        return
    async with client._pool.acquire() as db:
        name = await db.fetchval("SELECT name FROM pg_prepared_statements WHERE statement=$1", _claim_sql(QUEUE))
        if not name or not name.replace("_", "").isalnum():
            return
        await db.execute("BEGIN")
        try:
            query = f"EXPLAIN (ANALYZE, BUFFERS) EXECUTE {name}('{QUEUE}', 0, NULL)"
            rows = await db.fetch(query)
            (OUT / f"slots-{label}.plan").write_text("\n".join(row[0] for row in rows))
        finally:
            await db.execute("ROLLBACK")


async def measure(db, clients, size, tag):
    begin = time.perf_counter()
    await seed(db, size, tag)
    seed_time = time.perf_counter() - begin
    await capture_plan(clients[0], size)
    durations = []
    for n in range(12):
        start = time.perf_counter()
        [delivery] = await clients[0].consume(QUEUE)
        durations.append(round((time.perf_counter()-start)*1000, 3))
        assert delivery.payload["trace_id"] == str(tag)
        if n != 11:
            await clients[0].ack(QUEUE, delivery.receipt_handle)
    start = time.perf_counter()
    waiting = await asyncio.gather(*(clients[i % len(clients)].consume(QUEUE) for i in range(1000)))
    elapsed = time.perf_counter()-start
    assert not any(waiting)
    depth = await db.fetchval("select count(*) from pgmq.q_normalize_video")
    assert depth == size - 11
    print(json.dumps(dict(backlog=size, seed_seconds=seed_time, single_ms=durations,
                          p50_ms=statistics.median(durations), contended_s=elapsed,
                          extra_claims=sum(map(len, waiting)), queue_depth=depth)), flush=True)
    await clients[0].ack(QUEUE, delivery.receipt_handle)


async def main():
    db = await guarded_db()
    tag = uuid4()
    try:
        await db.execute("SELECT pgmq.create($1)", QUEUE)
        if await db.fetchval("""select exists(select from pgmq.q_normalize_video
            union all select from pipeline_consumer_slot where owner is not null)"""):
            raise RuntimeError("Existing work")
        try:
            async with limited_login(db, "owner", [QUEUE]), AsyncExitStack() as stack:
                clients = await open_fleet(stack, db)
                for size in (100, 1000, 10000, 30000, 100000):
                    try:
                        await measure(db, clients, size, tag)
                    finally:
                        await discard_seed(db, tag)
        finally:
            await db.execute("delete from pipeline_consumer_slot; delete from pipeline_worker_policy")
    finally:
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
