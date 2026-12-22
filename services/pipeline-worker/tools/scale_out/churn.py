"""Measure the effect of an open queue transaction on repeated deliveries."""
import argparse
import asyncio
import json
import statistics
import time
from uuid import uuid4

from src.infra.queue.pgmq_client import PGMQBrokerClient, _claim_sql
from src.infra.queue.worker_session import WorkerSession
from .safety import check_memory, guarded_db, limited_login, service_url
from .slots import LIMITS, QUEUE, discard_seed, seed

STEP = 1024
CYCLES = STEP * 4


async def sample(session):
    async with session.acquire() as db:
        txn = db.transaction()
        await txn.start()
        try:
            result = await db.fetchval(
                "EXPLAIN (ANALYZE, BUFFERS, TIMING OFF, FORMAT JSON) " + _claim_sql(QUEUE),
                QUEUE, session.owner, None,
            )
        finally:
            await txn.rollback()
    plan = json.loads(result)[0]
    root = plan["Plan"]
    assert root["Actual Rows"] == 1
    return dict(hits=root["Shared Hit Blocks"], reads=root["Shared Read Blocks"],
                server_ms=plan["Execution Time"])


async def measure(session, tag):
    client = PGMQBrokerClient(session)
    samples = [await sample(session)]
    for _ in range(CYCLES // STEP):
        latencies = []
        for index in range(STEP):
            if index % 128 == 0:
                check_memory()
            start = time.perf_counter()
            [delivery] = await client.consume(QUEUE)
            assert delivery.payload["trace_id"] == str(tag)
            await client.ack(QUEUE, delivery.receipt_handle)
            latencies.append((time.perf_counter() - start) * 1000)
        samples.append(dict(await sample(session), p50_ms=statistics.median(latencies)))
    return samples


async def set_distinct_times(db, tag):
    await db.execute("""
        UPDATE pgmq.q_normalize_video
        SET vt = timestamptz '2000-01-01 00:00+00' + msg_id * interval '1 microsecond'
        WHERE message->>'trace_id'=$1
    """, str(tag))
    await db.execute("VACUUM (ANALYZE) pgmq.q_normalize_video")


async def queue_hits(db):
    return await db.fetchval("""
        SELECT heap_blks_hit FROM pg_statio_user_tables
        WHERE schemaname='pgmq' AND relname='q_normalize_video'
    """)


async def run_trial(db, session, lock, distinct):
    tag = uuid4()
    for table in ("pipeline_consumer_slot", "pgmq.q_normalize_video", "pgmq.a_normalize_video"):
        await db.execute(f"VACUUM (ANALYZE) {table}")
    try:
        await seed(db, CYCLES + 2, tag)
        if distinct:
            await set_distinct_times(db, tag)
        before = await queue_hits(db)
        if lock:
            async with db.transaction():
                await db.fetchval("""
                    SELECT msg_id FROM pgmq.q_normalize_video
                    ORDER BY msg_id DESC LIMIT 1 FOR UPDATE
                """)
                samples = await measure(session, tag)
        else:
            samples = await measure(session, tag)
        async with session.acquire() as connection:
            await connection.execute("SELECT pg_stat_force_next_flush()")
        hits = await queue_hits(db) - before
        archived = await db.fetchval(
            "SELECT count(*) FROM pgmq.a_normalize_video WHERE message->>'trace_id'=$1", str(tag),
        )
        assert archived == CYCLES
        print(json.dumps(dict(locked=lock, distinct=distinct, archived=archived, step=STEP, queue_hits=hits, samples=samples)), flush=True)
    finally:
        await discard_seed(db, tag)


async def main(distinct):
    db = await guarded_db()
    try:
        await db.execute("SELECT pgmq.create($1)", QUEUE)
        if await db.fetchval("SELECT EXISTS (SELECT FROM pgmq.q_normalize_video)"):
            raise RuntimeError("Existing work")
        async with limited_login(db, "owner", [QUEUE]):
            session = await WorkerSession.open(
                service_url("owner").replace("+asyncpg", ""), LIMITS, db_budget=32, pool_size=3,
            )
            try:
                for lock in (False, True, True, False):
                    await run_trial(db, session, lock, distinct)
            finally:
                await session.close()
                await db.execute("DELETE FROM pipeline_consumer_slot; DELETE FROM pipeline_worker_policy")
    finally:
        await db.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--distinct", action="store_true", help="Assign a distinct visibility time to each receipt")
    asyncio.run(main(parser.parse_args().distinct))
