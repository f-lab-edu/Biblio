"""Check cached PGMQ candidate plans on a session-local table with the same indexes."""
import asyncio
import json
import statistics
import time

from .safety import OUT, check_memory, guarded_db

ORDERS = {
    "receipt": "msg_id",
    "tie_break": "vt, msg_id",
    "visibility": "vt",
}
BURST = 100_000
REPETITIONS = 12


async def prepare(db):
    await db.execute("""
        CREATE TEMP TABLE candidates (LIKE pgmq.q_normalize_video INCLUDING INDEXES);
        SET enable_seqscan = off;
        SET plan_cache_mode = force_generic_plan;
        INSERT INTO candidates(msg_id, read_ct, enqueued_at, vt, message)
        SELECT id, 1, now(), 'infinity', to_jsonb(repeat('z', 260)) FROM generate_series(1, 8) id;
        ANALYZE pg_temp.candidates
    """)
    for key, order in ORDERS.items():
        await db.execute(f"""
            PREPARE claim_{key} AS SELECT msg_id FROM pg_temp.candidates
            WHERE vt <= statement_timestamp() ORDER BY {order} LIMIT 1 FOR UPDATE SKIP LOCKED
        """)
        assert await db.fetchval(f"EXECUTE claim_{key}") is None
    await db.execute("DELETE FROM pg_temp.candidates")
    await db.execute("""
        INSERT INTO pg_temp.candidates(msg_id, read_ct, enqueued_at, vt, message)
        SELECT id, 0, now(), now(), to_jsonb(repeat('z', 260)) FROM generate_series(1, $1::int) id
    """, BURST)


async def compare(db, state, report):
    for key in ORDERS:
        check_memory()
        statement = f"EXECUTE claim_{key}"
        receipt = await db.fetchval(statement)
        if state == "idle":
            assert receipt is None
        else:
            assert receipt is not None and (state == "ready" or receipt > BURST - 10)
        plans = []
        for _ in range(REPETITIONS):
            query = "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + statement
            plans.append(json.loads(await db.fetchval(query))[0])
        elapsed = [plan["Execution Time"] for plan in plans]
        summary = dict(state=state, order=key, p50_ms=statistics.median(elapsed), server_ms=elapsed)
        print(json.dumps(summary), flush=True)
        report.append(dict(summary, last_plan=plans[-1]))


async def main():
    db = await guarded_db()
    report = []
    try:
        await prepare(db)
        await compare(db, "ready", report)
        await db.execute("""
            UPDATE pg_temp.candidates SET vt = now() + interval '1 hour' WHERE msg_id <= $1
        """, BURST - 10)
        await compare(db, "mixed", report)
        await db.execute("""
            UPDATE pg_temp.candidates SET vt = now() + interval '1 hour' WHERE msg_id > $1
        """, BURST - 10)
        await compare(db, "idle", report)
        output = OUT / f"candidate-plans-{time.time_ns()}.json"
        output.write_text(json.dumps(report, indent=2))
        print(output.name, flush=True)
    finally:
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
