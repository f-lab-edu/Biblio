"""Paired runs of two unmodified application revisions on the dedicated pipeline DB."""
import argparse
import asyncio
import json
import os
import shutil
import signal
import sys
import time
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import asyncpg
import psutil
from alembic.script import ScriptDirectory

from tools.contention import run
from . import burst, compare_metrics as metrics
from .safety import DSN, OUT, ROOT, check_memory, offline, require_empty

BASE = OUT / "comparison"
WORKER = ROOT / "services/pipeline-worker"
BEFORE_SCHEMA = "0016_pipeline_failed_stages"
AFTER_SCHEMAS = frozenset({
    "0019_pipeline_references",
    "0020_pipeline_message_handoff",
    "0021_stt_operation_checkpoint",
})
REDELIVERY_QUEUES = (
    "PREPROCESS_REQUEST",
    "NORMALIZE_VIDEO",
    "TRANSCRIBE_PART",
    "ASSEMBLE_CHUNKS",
    "ENRICH_CHUNK",
    "EMBED_BATCH",
)
SCOPE = "SELECT oid FROM pg_database WHERE datname=current_database()"
RESET_STATS = f"SELECT pg_stat_statements_reset(0,({SCOPE}),0)"
REJECT = """
    CREATE FUNCTION bench_deny_enqueue() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN RAISE EXCEPTION 'comparison: injected failure on PREPROCESS_REQUEST'; END $$;
    CREATE TRIGGER bench_deny BEFORE INSERT ON pgmq.q_preprocess_request
    FOR EACH ROW EXECUTE FUNCTION bench_deny_enqueue();
"""
RESTORE = """
    DROP TRIGGER bench_deny ON pgmq.q_preprocess_request;
    DROP FUNCTION bench_deny_enqueue();
"""


def save(folder, name, value):
    (folder / name).write_text(json.dumps(value, default=str, indent=2, ensure_ascii=False))


def copy_delays(folder, offset):
    samples = json.loads((BASE / "delays.json").read_text())
    for stage in ("stt", "vision", "embed"):
        delays = samples[stage]
        if len(delays) != 24 or min(delays) <= 0:
            raise ValueError("Expected 24 positive provider durations")
        samples[stage] = delays[offset:] + delays[:offset]
    save(folder, "delays.json", samples)


def source(args, service):
    tree = OUT / "baseline-src" if args.side == "before" else ROOT
    path = tree / "services" / service
    if path.resolve() != path or not (path / "src").is_dir():
        raise ValueError("Expected local benchmark sources")
    return path


def source_schema_head(api_dir: Path) -> str:
    alembic_dir = api_dir / "alembic"
    if not alembic_dir.is_dir():
        raise RuntimeError(f"Missing Alembic directory: {alembic_dir}")
    heads = ScriptDirectory(str(alembic_dir)).get_heads()
    if len(heads) != 1:
        raise RuntimeError(f"Expected a single Alembic head in {alembic_dir}, found {heads}")
    return heads[0]


def expected_schema(args) -> str:
    head = source_schema_head(source(args, "core-api"))
    if args.side == "before":
        if head != BEFORE_SCHEMA:
            raise RuntimeError(
                f"Unexpected before source schema {head}; expected {BEFORE_SCHEMA}"
            )
        return head
    if head not in AFTER_SCHEMAS:
        raise RuntimeError(
            f"Unsupported after source schema {head}; expected one of {sorted(AFTER_SCHEMAS)}"
        )
    return head


async def verify_schema(db, args) -> str:
    expected = expected_schema(args)
    rows = await db.fetch("SELECT version_num FROM alembic_version")
    versions = [row["version_num"] for row in rows]
    if versions != [expected]:
        actual = versions[0] if len(versions) == 1 else versions
        raise RuntimeError(
            f"Unexpected schema {actual} for {args.side} source; expected {expected}"
        )
    return expected


async def start_api(args, folder, user):
    api = source(args, "core-api")
    env = dict(os.environ, PYTHONPATH=str(api), INGEST_SOCKETS="6", INGEST_HTTP_CLIENT="stream",
               PER_MINUTE=str(args.rate), SECONDS_TOTAL=str(args.duration))
    with (folder / "api.log").open("wb") as log:
        return await asyncio.create_subprocess_exec(
            ROOT / "services/core-api/.venv/bin/python", "-u", Path(__file__).with_name("compare_api.py"),
            folder, str(user), str(args.count), args.side, env=env, cwd=api,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=log,
            start_new_session=True,
        )


async def worker(args, folder):
    check_memory()
    env = dict(os.environ, PYTHONPATH=str(WORKER))
    if args.mode == "real":
        for key in ("GOOGLE_APPLICATION_CREDENTIALS", "CLOUDSDK_CONFIG"):
            del env[key]
    with (folder / "worker.log").open("ab") as log:
        return await asyncio.create_subprocess_exec(
            sys.executable, "-m", "tools.scale_out.compare_worker", folder, args.mode, args.side,
            env=env, cwd=source(args, "pipeline-worker"), stdout=log, stderr=log,
        )


async def reply(api, command=None):
    if command:
        api.stdin.write((command + "\n").encode())
        await api.stdin.drain()
    raw = await api.stdout.readline()
    if not raw:
        raise RuntimeError("API stopped. Check api.log and k6.log")
    return raw.decode().strip()


async def stop_api(api):
    try:
        if api.returncode is None:
            api.stdin.close()
            await asyncio.wait_for(api.wait(), 6)
    except TimeoutError:
        pass
    finally:
        with suppress(ProcessLookupError):
            os.killpg(api.pid, signal.SIGKILL)
        await api.wait()


@asynccontextmanager
async def fleet(args, folder, user):
    children, processes = [], {}
    api = await start_api(args, folder, user)
    try:
        processes["api"] = psutil.Process(api.pid)
        for index in range(args.workers):
            child = await worker(args, folder)
            children.append(child)
            processes[f"w{index+1}"] = psutil.Process(child.pid)
        if args.mode == "real":
            processes["gpu_server"] = psutil.Process(int((BASE / "gpu.pid").read_text()))
        async with asyncio.timeout(90):
            if await reply(api) != "ready":
                raise RuntimeError("API initialization failed")
            while sum(ev["op"] == "worker" for ev in burst.read_events(folder)) != args.workers:
                check_workers(children)
                await asyncio.sleep(.1)
        yield api, children, processes
    finally:
        await asyncio.gather(stop_api(api), *(run.stop(child) for child in children))
        save(folder, "exit.json", dict(api=api.returncode, workers={c.pid: c.returncode for c in children}))


def check_workers(workers):
    check_memory()
    if any(child.returncode is not None for child in workers):
        raise RuntimeError("Unexpected worker exit. See worker.log")


async def drained(db, legacy):
    if not legacy:
        return await burst.drained(db)
    return not await db.fetchval("SELECT EXISTS(" + " UNION ALL ".join(
        f"SELECT FROM pgmq.q_{queue.lower()}" for queue in run.QUEUES
    ) + ")")


async def warm(db, api, workers, folder, args):
    started = time.time()
    started_mono = time.monotonic()
    async with asyncio.timeout(180):
        if await reply(api, "warm") != "warm":
            raise RuntimeError("Warmup registration failed")
        if workers:
            while True:
                check_workers(workers)
                status = await db.fetchval("SELECT status FROM video")
                if status == "FAILED":
                    raise RuntimeError("Warmup failed. See worker.log")
                if status == "READY" and await drained(db, args.side == "before"):
                    break
                await asyncio.sleep(.05)
            (folder / "events.jsonl").rename(folder / "warmup.jsonl")
        await db.execute(RESET_STATS)
    return dict(seconds=time.monotonic() - started_mono, video=str(await db.fetchval("SELECT id FROM video")),
                started=started, mono=started_mono)


async def fail_delivery(folder, workers, kills, signal_name):
    sig, target = (signal.SIGKILL, "stt") if signal_name == "kill" else (signal.SIGTERM, "vision")
    await burst.inject(folder, workers, kills, sig, target, SimpleNamespace(replace_killed=False))


def rows(path):
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def traffic(folder, args):
    if args.rate:
        return rows(folder / "k6-requests.log")
    return rows(folder / "http.jsonl")[1:]


async def complete(db, args, folder, workers, stats):
    pending = {UUID(r["video"]) for r in traffic(folder, args) if r["status"] == 202}
    terminals = stats["terminal"]
    while True:
        check_memory()
        if any(w.returncode is not None and w.pid not in {k["pid"] for k in stats["kills"]} for w in workers):
            raise RuntimeError("Worker exited")
        if pending:
            await observe_ready(db, folder, terminals, stats["warm"]["video"])
            pending.difference_update(map(UUID, terminals))
        if not pending and await drained(db, args.side == "before"):
            break
        await asyncio.sleep(.05)


async def observe_ready(db, folder, terminal, exclude):
    ready = await db.fetch("SELECT id,status,failed_stage,failure_code FROM video WHERE status IN ('READY','FAILED')")
    now = time.time()
    monotonic_now = time.monotonic()
    for row in ready:
        video = str(row["id"])
        if video not in terminal and video != exclude:
            terminal[video] = dict(t=now, mono=monotonic_now, status=row["status"],
                                   failed=row["failed_stage"], code=row["failure_code"])
            metrics.append(folder / "terminal.jsonl", dict(video=video, **terminal[video]))


async def offer(db, api, workers, args, folder, stats):
    if args.fault == "publish":
        await db.execute(REJECT)
    try:
        stats.update(start=time.time(), mono=time.monotonic(), terminal={}, kills=[])
        async with asyncio.TaskGroup() as group:
            if args.fault in ("kill", "term"):
                group.create_task(fail_delivery(folder, workers, stats["kills"], args.fault))
            submit = group.create_task(reply(api, "rate" if args.rate else "burst"))
            while not submit.done():
                check_memory()
                if workers:
                    await observe_ready(db, folder, stats["terminal"], stats["warm"]["video"])
                await asyncio.wait([submit], timeout=.05)
            stats["ingress"] = json.loads(submit.result())
            stats["sent_end"] = time.time()
            stats["sent_end_mono"] = time.monotonic()
        if workers:
            await complete(db, args, folder, workers, stats)
        stats["drained"] = time.time()
        stats["drained_mono"] = time.monotonic()
    finally:
        if args.fault == "publish":
            await db.execute(RESTORE)


async def audit(db, args, folder, stats):
    submitted = traffic(folder, args)
    receipts = [(r["video"], r["trace"]) for r in submitted if r["status"] == 202]
    ids = [UUID(v) for v, _ in receipts]
    queued = await db.fetch("""
        SELECT message->'video_ids'->>0, message->>'trace_id' FROM (
            SELECT message FROM pgmq.q_preprocess_request UNION ALL
            SELECT message FROM pgmq.a_preprocess_request
        ) s WHERE message->'video_ids'->>0 <> $1
    """, stats["warm"]["video"])
    videos = await db.fetch("SELECT id,status FROM video WHERE id<>$1", UUID(stats["warm"]["video"]))
    actual = {str(r["id"]) for r in videos}
    registered = {v for v, _ in receipts}
    stats.update(submitted=len(submitted), acknowledged=len(ids), video_rows=len(videos),
                 orphan=len(actual - {row[0] for row in queued}), lost=len(registered-actual),
                 missing_receipts=len(set(receipts)-set(map(tuple, queued))),
                 duplicate_receipts=len(ids)-len(registered), duplicate_messages=len(queued)-len(set(map(tuple, queued))),
                 unconfirmed=len(actual-registered), echo_errors=sum(not r["echo"] for r in submitted))
    stats.update(await run.audit(db))
    stats["queues"] = {q: await db.fetchval(f"select count(*) from pgmq.q_{q.lower()}") for q in run.QUEUES}
    stats["archives"] = {q: await db.fetchval(f"select count(*) from pgmq.a_{q.lower()}") for q in run.QUEUES}
    if args.workers:
        warm_video = stats["warm"]["video"]
        stats.update(burst.analyze(folder, stats["kills"]))
        stats["incomplete"] = await burst.verify_results(db, ids, single_chunk=args.mode == "short")
        stats["matched"] = await burst.verified_archives(db, require_trace=args.side == "after")
        stats["stuck"] = len(registered-set(stats["terminal"]))
        published = await published_retries(db, exclude_video=UUID(warm_video))
        stats["published_attempts"] = published
        stats["attempts"] = published
        stats["redeliveries"] = await same_receipt_redeliveries(db, exclude_video=warm_video)
        stats["pending_handoffs"] = await active_db_handoffs(db)
    stats["deadlocks"] = (await burst.counters(db))["deadlocks"] - stats["deadlocks_at_start"]


PUBLISHED_RETRIES = """
SELECT
 COALESCE((SELECT sum(greatest(normalization_attempt_count-1,0)) FROM pipeline_run
           WHERE ($1::uuid IS NULL OR video_id <> $1)), 0) AS normalize,
 COALESCE((SELECT sum(greatest(p.attempt_count-1,0)) FROM pipeline_audio_part p
           JOIN pipeline_run r ON r.id = p.pipeline_run_id
           WHERE ($1::uuid IS NULL OR r.video_id <> $1)), 0) AS stt,
 COALESCE((SELECT sum(greatest(w.enrichment_attempt_count-1,0)) FROM pipeline_chunk_work w
           JOIN pipeline_run r ON r.id = w.pipeline_run_id
           WHERE ($1::uuid IS NULL OR r.video_id <> $1)), 0) AS vision,
 COALESCE((SELECT sum(greatest(b.attempt_count-1,0)) FROM pipeline_embedding_batch b
           WHERE ($1::uuid IS NULL OR NOT EXISTS (
               SELECT 1 FROM pipeline_chunk_work w
               JOIN pipeline_run r ON r.id = w.pipeline_run_id
               WHERE w.embedding_batch_id = b.batch_id AND r.video_id = $1
           ))), 0) AS embed
"""
RETRIES = PUBLISHED_RETRIES


async def published_retries(db, *, exclude_video: UUID | None = None) -> dict[str, int]:
    row = await db.fetchrow(PUBLISHED_RETRIES, exclude_video)
    return {key: int(value or 0) for key, value in dict(row).items()}


def _redelivery_filter(queue: str) -> str:
    if queue == "PREPROCESS_REQUEST":
        return "($1::text IS NULL OR message->'video_ids'->>0 IS DISTINCT FROM $1)"
    if queue == "EMBED_BATCH":
        return (
            "($1::text IS NULL OR NOT EXISTS ("
            "SELECT 1 FROM pipeline_chunk_work w "
            "JOIN pipeline_run r ON r.id = w.pipeline_run_id "
            "WHERE w.embedding_batch_id::text = message->>'batch_id' AND r.video_id::text = $1))"
        )
    return "($1::text IS NULL OR message->>'video_id' IS DISTINCT FROM $1)"


async def same_receipt_redeliveries(
    db,
    *,
    queues=REDELIVERY_QUEUES,
    exclude_video: str | None = None,
) -> dict[str, int]:
    counts: dict[str, int] = {}
    for queue in queues:
        if queue not in REDELIVERY_QUEUES:
            raise ValueError(f"Unsupported redelivery queue: {queue}")
        lower = queue.lower()
        tables = []
        for prefix in ("q", "a"):
            table_name = f"pgmq.{prefix}_{lower}"
            if await db.fetchval("SELECT to_regclass($1) IS NOT NULL", table_name):
                tables.append(table_name)
        if not tables:
            counts[queue] = 0
            continue
        predicate = _redelivery_filter(queue)
        union_sql = " UNION ALL ".join(
            f"SELECT read_ct FROM {table_name} WHERE {predicate}" for table_name in tables
        )
        total = await db.fetchval(
            f"SELECT COALESCE(sum(greatest(read_ct - 1, 0)), 0) FROM ({union_sql}) deliveries",
            exclude_video,
        )
        counts[queue] = int(total or 0)
    return counts


async def active_db_handoffs(db) -> dict[str, int]:
    if not await db.fetchval("SELECT to_regclass('pipeline_message_handoff') IS NOT NULL"):
        return {}
    rows = await db.fetch(
        "SELECT queue_name, COALESCE(sum(handoff_count), 0) AS total "
        "FROM pipeline_message_handoff GROUP BY queue_name"
    )
    return {row["queue_name"]: int(row["total"] or 0) for row in rows}


async def clean(db, user, legacy):
    ids = [row[0] for row in await db.fetch("SELECT id FROM video WHERE user_id=$1", user)]
    async with db.transaction():
        await run.cleanup(db, user, ids)
        if not legacy:
            await db.execute("DELETE FROM pipeline_consumer_slot; DELETE FROM pipeline_worker_policy")
            if await db.fetchval("SELECT to_regclass('pipeline_message_handoff') IS NOT NULL"):
                await db.execute("DELETE FROM pipeline_message_handoff")
    await require_empty(db)
    for q in run.QUEUES:
        if await db.fetchval(f"SELECT EXISTS(SELECT FROM pgmq.q_{q.lower()} UNION ALL SELECT FROM pgmq.a_{q.lower()})"):
            raise RuntimeError(f"Unexpected queue residue: {q}")


async def measure(args, folder, user, db, stats):
    legacy = args.side == "before"
    sampler = await asyncpg.connect(DSN + ("_before" if legacy else ""), command_timeout=10)
    try:
        async with fleet(args, folder, user) as (api, workers, processes), asyncio.TaskGroup() as group:
            task = group.create_task(metrics.samples(sampler, folder, processes, legacy))
            try:
                stats["warm"] = await warm(db, api, workers, folder, args)
                stats["deadlocks_at_start"] = (await burst.counters(db))["deadlocks"]
                save(folder, "warm.json", stats["warm"])
                try:
                    async with asyncio.timeout(args.timeout):
                        await offer(db, api, workers, args, folder, stats)
                except TimeoutError:
                    stats.update(timeout=True, stopped=time.time(), stopped_mono=time.monotonic())
                await metrics.statements(db, folder, "work")
                await metrics.plans(db, folder, legacy)
                await audit(db, args, folder, stats)
            finally:
                task.cancel()
    finally:
        await sampler.close()


async def experiment(args):
    offline()
    legacy = args.side == "before"
    expected_schema(args)
    folder = BASE / args.name
    user = uuid4()
    if folder.resolve() != folder or folder.parent != BASE or BASE.resolve() != BASE:
        raise ValueError("Invalid comparison path")
    folder.mkdir()
    (folder / "workdirs").mkdir()
    save(folder, "videos.json", {str(uuid4()): "short"})
    if args.mode == "short":
        save(folder, "delays.json", {s: [args.delay] for s in ("stt", "vision", "embed")})
    elif args.mode == "replay":
        copy_delays(folder, args.offset)
    stats = dict(args=vars(args), user=user, timeout=False)
    save(folder, "config.json", stats)
    db = await asyncpg.connect(DSN + ("_before" if legacy else ""), command_timeout=180)
    try:
        await require_empty(db)
        stats["schema"] = await verify_schema(db, args)
        await run.prepare(db)
        for queue in run.QUEUES:
            if await db.fetchval(f"SELECT EXISTS(SELECT FROM pgmq.a_{queue.lower()})"):
                raise RuntimeError("Archives not empty")
        try:
            async with metrics.monitors(folder, args.mode == "real"):
                await measure(args, folder, user, db, stats)
        finally:
            save(folder, "result.json", stats)
            started = time.monotonic()
            await clean(db, user, legacy)
            stats["cleanup_seconds"] = time.monotonic() - started
            for leaf in ("objects", "workdirs"):
                if (folder / leaf).is_dir():
                    shutil.rmtree(folder / leaf)
            save(folder, "result.json", stats)
    finally:
        await db.close()
    print(json.dumps({k: v for k, v in stats.items() if k != "terminal"}, default=str), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("name")
    parser.add_argument("side", choices=("before", "after"))
    parser.add_argument("count", type=int)
    parser.add_argument("--mode", choices=("short", "replay", "real"), default="short")
    parser.add_argument("--fault", choices=("kill", "term", "publish"))
    parser.add_argument("--rate", type=int, default=0)
    parser.add_argument("--duration", type=int, default=180)
    parser.add_argument("--delay", type=float, default=.25)
    parser.add_argument("--offset", type=int, choices=range(24), default=0)
    parser.add_argument("--timeout", type=float, default=1800)
    parameters = parser.parse_args()
    parameters.workers = 0 if parameters.fault == "publish" else 4
    if parameters.rate and parameters.rate * parameters.duration != parameters.count * 60:
        parser.error("Expected an integral request count matching k6 rate and duration")
    if parameters.mode == "real" and (parameters.count != 4 or parameters.rate or parameters.fault):
        parser.error("Only four real measured videos per run")
    asyncio.run(experiment(parameters))
