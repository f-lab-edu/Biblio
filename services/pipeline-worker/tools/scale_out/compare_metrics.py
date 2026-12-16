"""Time-aligned PostgreSQL, container and process samples for local comparisons."""
import asyncio
import json
import time
from contextlib import asynccontextmanager
from pathlib import Path

import psutil

from .compare_worker import LIMITS
from .safety import check_memory

STAGES = tuple(LIMITS)
LEGACY_STATES = {
    "NORMALIZE_VIDEO": ("pipeline_run", "normalization_status"),
    "TRANSCRIBE_PART": ("pipeline_audio_part", "status"),
    "ENRICH_CHUNK": ("pipeline_chunk_work", "enrichment_status"),
    "EMBED_BATCH": ("pipeline_chunk_work", "embedding_status"),
}
DB_SQL = """
SELECT
  (SELECT count(*) FROM video) AS registered,
  (SELECT count(*) FROM video WHERE status='READY') AS ready,
  (SELECT count(*) FROM video WHERE status='FAILED') AS failed,
  (SELECT count(*) FROM pg_stat_activity WHERE backend_type='client backend') AS clients,
  current_setting('max_connections')::int AS connection_limit,
  count(*) AS connections, count(*) FILTER (WHERE state='active') AS active,
  count(*) FILTER (WHERE wait_event_type='Lock') AS blocked,
  array_agg(coalesce(wait_event_type||':'||wait_event,'CPU')) FILTER(WHERE state='active'
     AND pid<>pg_backend_pid()) AS waits,
  pg_database_size(current_database()) AS db_bytes,
  (SELECT deadlocks FROM pg_stat_database WHERE datname=current_database()) AS deadlocks,
  (SELECT sum(pg_total_relation_size(relid)) FROM pg_stat_user_tables
     WHERE schemaname='pgmq' AND left(relname,2)='q_') AS queue_bytes,
  (SELECT sum(pg_total_relation_size(relid)) FROM pg_stat_user_tables
     WHERE schemaname='pgmq' AND left(relname,2)='a_') AS archive_bytes,
  (SELECT sum(n_dead_tup) FROM pg_stat_user_tables) AS dead_tuples,
  (SELECT sum(autovacuum_count) FROM pg_stat_user_tables) AS autovacuum,
  (SELECT sum(pg_total_relation_size(relid)) FROM pg_stat_user_tables
     WHERE schemaname='public') AS public_bytes
FROM pg_stat_activity WHERE datname=current_database()
"""


def queue_sql(legacy):
    queries = []
    for stage in STAGES:
        if legacy and stage == "ASSEMBLE_CHUNKS":
            continue
        queue = "pgmq.q_" + stage.lower()
        if not legacy:
            busy = f"(SELECT count(*) FROM pipeline_consumer_slot WHERE queue_name='{stage}' AND owner IS NOT NULL)"
            total = f"(SELECT count(*) FROM {queue})"
        elif stage in LEGACY_STATES:
            table, field = LEGACY_STATES[stage]
            total = f"(SELECT count(*) FROM {table} WHERE {field} IN ('READY','DISPATCHED','RUNNING'))"
            busy = f"(SELECT count(*) FROM {table} WHERE {field}='RUNNING')"
        else:
            total = f"(SELECT count(*) FROM {queue})"
            busy = f"(SELECT count(*) FROM {queue} WHERE vt>clock_timestamp())"
        queries.append(f"SELECT '{stage}' AS stage,{total} AS total,{busy} AS busy,"
                       f"(SELECT count(*) FROM {queue}) AS messages,"
                       f"(SELECT count(*) FROM pgmq.a_{stage.lower()}) AS archived")
    return " UNION ALL ".join(queries)


def resources(processes):
    results = {}
    for label, proc in processes.items():
        try:
            with proc.oneshot():
                mem = proc.memory_full_info()
                tasks = Path(f"/proc/{proc.pid}/task")
                waiting = 0
                for file in tasks.glob("*/schedstat"):
                    try:
                        waiting += int(file.read_text().split()[1])
                    except FileNotFoundError:
                        continue
                results[label] = dict(pid=proc.pid, cpu=proc.cpu_percent(), rss=mem.rss,
                                      mem_pct=proc.memory_percent(), swap=mem.swap,
                                      run_wait_ns=waiting, threads=proc.num_threads())
        except (psutil.NoSuchProcess, FileNotFoundError, ProcessLookupError):
            continue
    return results


def append(path, record):
    with path.open("a") as stream:
        print(json.dumps(record, default=str, ensure_ascii=False), file=stream)


async def samples(db, folder, processes, legacy):
    sql = queue_sql(legacy)
    deadline = time.monotonic()
    while True:
        available = check_memory()
        if "k6" not in processes and (folder / "generator.pid").exists():
            try:
                processes["k6"] = psutil.Process(int((folder / "generator.pid").read_text()))
            except psutil.NoSuchProcess:
                pass
        sample = dict(await db.fetchrow(DB_SQL))
        stages = {row["stage"]: dict(busy=row["busy"], waiting=max(0, row["total"]-row["busy"]),
                                     messages=row["messages"], archive=row["archived"])
                  for row in await db.fetch(sql)}
        t = time.time()
        mono = time.monotonic()
        sample.update(stages=stages, t=t, mono=mono, mib=available,
                      procs=resources(processes), iowait=psutil.cpu_times_percent().iowait,
                      available_disk=psutil.disk_usage(folder).free, swap=psutil.swap_memory().used)
        append(folder / "samples.jsonl", sample)
        deadline += 1
        await asyncio.sleep(max(0, deadline - time.monotonic()))


async def record_stream(process, path):
    while line := await process.stdout.readline():
        raw = line.decode().split("\x1b[H")[-1].strip()
        if path.name == "docker.jsonl" and "{" not in raw:
            continue
        if "{" in raw:
            raw, _ = json.JSONDecoder().raw_decode(raw[raw.index("{"):])
        append(path, dict(t=time.time(), mono=time.monotonic(), reading=raw))
    raise RuntimeError(f"Unexpected end of {path.name}")


@asynccontextmanager
async def monitors(folder, gpu):
    commands = {"docker": ["docker", "stats", "--format", "{{json .}}", "biblio-pipe-db"]}
    if gpu:
        commands["gpu"] = ["nvidia-smi", "--query-gpu=timestamp,utilization.gpu,memory.used,memory.total",
                           "--format=csv,noheader,nounits", "-l", "1"]
    children = []
    try:
        async with asyncio.TaskGroup() as group:
            tasks = []
            for name, command in commands.items():
                proc = await asyncio.create_subprocess_exec(*command, stdout=asyncio.subprocess.PIPE)
                children.append(proc)
                tasks.append(group.create_task(record_stream(proc, folder / (name + ".jsonl"))))
            try:
                yield
            finally:
                for task in tasks:
                    task.cancel()
    finally:
        for child in children:
            if child.returncode is None:
                child.terminate()
            await child.wait()


async def statements(db, folder, name):
    rows = await db.fetch("""
        SELECT queryid, calls, total_exec_time, mean_exec_time, max_exec_time, rows,
               shared_blks_hit, shared_blks_read, temp_blks_written, wal_bytes, query
        FROM pg_stat_statements WHERE dbid=(SELECT oid FROM pg_database WHERE datname=current_database())
        ORDER BY total_exec_time DESC
    """)
    (folder / (name + ".json")).write_text(json.dumps([dict(row) for row in rows], default=str, indent=2))


async def plans(db, folder, legacy):
    from src.infra.queue.pgmq_client import _claim_sql

    if legacy:
        sql = """SELECT r.id,r.video_id FROM pipeline_run r JOIN video v ON v.id=r.video_id
            WHERE r.is_active IS TRUE AND r.normalization_status='READY' AND v.status<>'DELETING'
            ORDER BY r.normalization_ready_at,r.video_id"""
    else:
        sql = """SELECT msg_id FROM pgmq.q_normalize_video WHERE vt<=clock_timestamp()
                 ORDER BY vt LIMIT 1 FOR UPDATE SKIP LOCKED"""
    async with db.transaction():
        rows = await db.fetch("EXPLAIN (ANALYZE, BUFFERS) " + sql)
    (folder / "normalize.plan").write_text(sql + "\n" + "\n".join(r[0] for r in rows))
    queue = "TRANSCRIBE_PART"
    command = "SELECT * FROM pgmq.read($1, $2, $3)" if legacy else _claim_sql(queue)
    bindings = (queue, 120, 1) if legacy else (queue, -1, None)
    transaction = db.transaction()
    await transaction.start()
    try:
        plan = await db.fetch("EXPLAIN (ANALYZE, BUFFERS) " + command, *bindings)
        (folder / "read.plan").write_text(command + "\n" + "\n".join(row[0] for row in plan))
    finally:
        await transaction.rollback()
