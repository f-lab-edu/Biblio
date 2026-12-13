"""전용 app DB가 비어 있을 때만 재생하고, 이번 실행이 만든 행만 정리한다."""

import argparse
import asyncio
import json
import os
import random
import signal
import sys
import tempfile
import time
from collections import Counter, defaultdict
from datetime import UTC, datetime
from uuid import UUID, uuid4

import asyncpg

from .replay import ART, DATABASE, SPEED, bootstrap, checked, load_sources, require_offline

QUEUES = bootstrap.QUEUE_NAMES
SEED = 20261213
IDENTITIES = {
    "pipeline_run": "video_id",
    "pipeline_audio_part": "pipeline_run_id,part_index",
    "pipeline_frame_candidate": "pipeline_run_id,frame_index",
    "transcript_segment": "video_id,segment_index",
    "pipeline_chunk_work": "pipeline_run_id,chunk_index",
    "chunk": "video_id,chunk_index",
    "asset": "video_id,storage_path",
    "vector_index_entry": "index_name,chunk_id",
}


async def prepare(db):
    if not await db.fetchval("SELECT pg_try_advisory_lock(hashtext('contention_replay'))"):
        raise RuntimeError("다른 실험이 실행 중입니다.")
    if await db.fetchval("SELECT EXISTS(SELECT FROM video UNION ALL SELECT FROM pipeline_embedding_batch)"):
        raise RuntimeError("app DB에 기존 영상이나 배치가 있습니다.")
    for queue in QUEUES:
        await db.execute("SELECT pgmq.create($1)", queue)
        if await db.fetchval("SELECT queue_length FROM pgmq.metrics($1)", queue):
            raise RuntimeError(f"빈 큐가 아닙니다. {queue}")


async def seed_videos(db, mapping, user_id):
    async with db.transaction():
        for video_id in mapping:
            await db.execute("""
                INSERT INTO video(id,user_id,title,category,input_type,status,storage_path)
                VALUES ($1,$2,'contention','IT','LOCAL_FILE','UPLOADED',$3)
            """, UUID(video_id), user_id, video_id)
            payload = dict(
                message_type="PREPROCESS_REQUEST", payload_version="v1",
                trace_id=str(uuid4()), attempt=1, video_ids=[video_id],
                issued_at=datetime.now(UTC).isoformat(),
            )
            await db.execute("SELECT pgmq.send('PREPROCESS_REQUEST',$1::jsonb)", json.dumps(payload))


async def cleanup(db, user_id, ids):
    async with db.transaction():
        if await db.fetchval("SELECT EXISTS(SELECT FROM video WHERE user_id <> $1)", user_id):
            raise RuntimeError("실험과 무관한 영상이 있어 정리하지 않습니다.")
        batches = await db.fetch("""
            SELECT DISTINCT embedding_batch_id FROM pipeline_chunk_work
            WHERE embedding_batch_id IS NOT NULL
        """)
        batch_ids = [row[0] for row in batches]
        for queue in QUEUES:
            for prefix in ("q", "a"):
                await db.execute(f"""
                    DELETE FROM pgmq.{prefix}_{queue.lower()}
                    WHERE (message->>'video_id')::uuid = ANY($1::uuid[])
                       OR (message->'video_ids'->>0)::uuid = ANY($1::uuid[])
                       OR (message->>'batch_id')::uuid = ANY($2::uuid[])
                """, ids, batch_ids)
        for table in ("pipeline_run", "vector_index_entry", "chunk", "asset", "transcript_segment"):
            await db.execute(f"DELETE FROM {table} WHERE video_id = ANY($1::uuid[])", ids)
        await db.execute("DELETE FROM pipeline_embedding_batch WHERE batch_id = ANY($1::uuid[])", batch_ids)
        await db.execute("DELETE FROM video WHERE user_id=$1", user_id)


async def snapshot(db):
    rows = await db.fetch("""
        SELECT v.id, v.status, v.failed_stage, v.failure_code, r.id AS run_id,
               r.normalization_status, r.total_part_count, r.next_part_index,
               r.next_chunk_index, r.assembly_completed,
               (SELECT count(*) FROM pipeline_audio_part p WHERE p.pipeline_run_id=r.id
                   AND p.status='COMPLETED') AS parts
        FROM video v LEFT JOIN pipeline_run r ON v.id=r.video_id ORDER BY v.id
    """)
    return [dict(row) for row in rows]


async def audit(db):
    counts, duplicates = {}, {}
    for table, identity in IDENTITIES.items():
        count, distinct = await db.fetchrow(f"SELECT count(*),count(DISTINCT ({identity})) FROM {table}")
        counts[table] = count
        duplicates[table] = count - distinct
    running = await db.fetchval("""
        SELECT (SELECT count(*) FROM pipeline_run WHERE normalization_status IN ('RUNNING','DISPATCHED'))
          + (SELECT count(*) FROM pipeline_audio_part WHERE status IN ('RUNNING','DISPATCHED'))
          + (SELECT count(*) FROM pipeline_chunk_work WHERE enrichment_status IN ('RUNNING','DISPATCHED')
                OR embedding_status IN ('RUNNING','DISPATCHED'))
          + (SELECT count(*) FROM pipeline_embedding_batch WHERE status IN ('RUNNING','DISPATCHED'))
    """)
    return dict(rows=counts, duplicates=duplicates, running=running)


def count_deadlocks(folder):
    lines = checked(folder / "worker.log").read_text().splitlines()
    return sum(line.startswith("asyncpg.exceptions.DeadlockDetectedError:") for line in lines)


def calls(folder):
    by_op = defaultdict(list)
    for line in checked(folder / "events.jsonl").read_text().splitlines():
        event = json.loads(line)
        by_op[event["op"]].append(event)
    counts = {name: len(events) for name, events in by_op.items()}
    repeats = {name: len(events) - len({e["key"] for e in events}) for name, events in by_op.items()}
    probes = by_op["probe"]
    times = [e["t"] for e in probes if e["key"] == probes[0]["key"]]
    return dict(calls=counts, repeated_calls=repeats,
                probe_intervals=[round(b - a, 3) for a, b in zip(times, times[1:])])


async def launch(folder, tmp, scenario, module):
    with checked(folder / "worker.log").open("ab") as log:
        return await asyncio.create_subprocess_exec(
            sys.executable, "-m", module, str(folder), scenario,
            env={**os.environ, "TMPDIR": tmp}, stdout=log, stderr=log,
        )


async def stop(worker):
    if worker.returncode is None:
        worker.terminate()
        try:
            await asyncio.wait_for(worker.wait(), timeout=15)
        except TimeoutError:
            worker.kill()
    await worker.wait()


async def kill_and_verify(worker, db, folder, delay):
    if delay is not None:
        await asyncio.sleep(delay)
        worker.kill()
    if await asyncio.wait_for(worker.wait(), timeout=30) != -signal.SIGKILL:
        raise RuntimeError("SIGKILL 실패")
    rows = await snapshot(db)
    checked(folder / "killed.json").write_text(json.dumps(rows, default=str, indent=2))
    if not any(row["status"] == "PROCESSING" for row in rows):
        raise RuntimeError("처리 중이 아닙니다.")
    if delay is None:
        target = next(iter(json.loads(checked(folder / "videos.json").read_text())))
        row = next(row for row in rows if str(row["id"]) == target)
        if not row["parts"] or row["parts"] != row["total_part_count"] or row["assembly_completed"]:
            raise RuntimeError(f"마지막 조각 커밋 시점 불일치 {row}")


async def watch(worker, db, limit):
    end = time.monotonic() + limit
    while time.monotonic() < end:
        if worker.returncode is not None:
            raise RuntimeError(f"워커 종료 {worker.returncode}. worker.log 확인")
        if await db.fetchval("SELECT bool_and(status IN ('READY','FAILED')) FROM video"):
            return True
        await asyncio.sleep(0.05)
    return False


async def run_worker(db, folder, scenario, delay, limit, *, module="tools.contention.replay"):
    start = time.monotonic()
    with tempfile.TemporaryDirectory() as tmp:
        worker = await launch(folder, tmp, scenario, module)
        try:
            if scenario in {"last", "random"}:
                await kill_and_verify(worker, db, folder, delay)
                worker = await launch(folder, tmp, "normal", module)
            finished = await watch(worker, db, limit)
            elapsed = time.monotonic() - start
        finally:
            await stop(worker)
    return finished, elapsed


async def trial(db, folder, args, delay):
    folder.mkdir(parents=True)
    sources = list(load_sources())
    mapping = {str(uuid4()): source for source in sources[:args.videos]}
    checked(folder / "videos.json").write_text(json.dumps(mapping, indent=2))
    user_id = uuid4()
    await seed_videos(db, mapping, user_id)
    try:
        finished, elapsed = await run_worker(db, folder, args.scenario, delay, args.limit)
        rows = await snapshot(db)
        checked(folder / "final.json").write_text(json.dumps(rows, default=str, indent=2))
        statuses = Counter(row["status"] for row in rows)
        summary = dict(
            scenario=args.scenario, seed=SEED, kill_delay=delay, speed=SPEED,
            finished=finished, seconds=round(elapsed, 3), statuses=dict(statuses),
            videos_min=round(statuses["READY"] * 60 / elapsed, 5),
            deadlocks=count_deadlocks(folder),
            **await audit(db), **calls(folder),
        )
        checked(folder / "summary.json").write_text(json.dumps(summary, indent=2))
        print(folder.name, json.dumps(summary), flush=True)
    finally:
        await cleanup(db, user_id, [UUID(k) for k in mapping])


async def main():
    require_offline()
    parser = argparse.ArgumentParser()
    parser.add_argument("label")
    parser.add_argument("scenario", choices=["normal", "random", "last", "retry", "permanent", "exhaust"])
    parser.add_argument("--videos", type=int, choices=range(1, 27), default=26)
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--limit", type=int, default=200)
    args = parser.parse_args()
    rng = random.Random(SEED)
    folder = checked(ART / "runs" / args.label)
    if folder.parent != ART / "runs":
        raise ValueError("잘못된 실험 이름")
    db = await asyncpg.connect(DATABASE, command_timeout=15)
    try:
        await prepare(db)
        for i in range(1, args.repeat + 1):
            delay = round(rng.uniform(6, 69), 3) if args.scenario == "random" else None
            await trial(db, checked(folder / f"{i:02d}"), args, delay)
    finally:
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
