"""Only the local, empty scale-out database and disposable experiment directory."""
import asyncio
import heapq
import os
import re
import secrets
import socket
import sys
from collections import Counter
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import asyncpg

ROOT = Path("/home/artyom9/project/Biblio-pipeline")
OUT = ROOT / "artifacts/load-tests/2026-12-pipeline-scale-out"
URL = "postgresql+asyncpg://postgres:bench@127.0.0.1:55800/app"
DSN = URL.replace("+asyncpg", "")


_listeners = set()


@contextmanager
def loopback_listener():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(512)
        listener.setblocking(False)
        address = listener.getsockname()
        _listeners.add(address)
        try:
            yield listener
        finally:
            _listeners.discard(address)


def offline():
    if OUT.resolve() != OUT or Path(os.environ["TMPDIR"]).resolve() != OUT:
        raise RuntimeError("Wrong experiment path")
    if any(os.environ.get(k) != "/nonexistent" for k in ("GOOGLE_APPLICATION_CREDENTIALS", "CLOUDSDK_CONFIG")):
        raise RuntimeError("Credentials must be disabled")

    def local_only(event, args):
        if event == "socket.connect" and args[1][:2] != ("127.0.0.1", 55800) and args[1][:2] not in _listeners:
            raise RuntimeError("Blocked non-benchmark connection")

    sys.addaudithook(local_only)
    check_memory()


ROLE_LIMITS = {"api": 32, "owner": 8, "orm": 24}


def service_url(service="api"):
    login = os.environ.get(f"SCALE_{service.upper()}_LOGIN")
    if not login:
        return URL
    if service not in ROLE_LIMITS or not re.fullmatch(rf"scale_{service}_[0-9a-f]{{16}}:[0-9a-f]{{48}}", login):
        raise ValueError("Invalid local test login")
    return URL.replace("postgres:bench@", login + "@")


def _role_access(service, queues):
    if any(not re.fullmatch("[A-Z_]+", name) for name in queues):
        raise ValueError("Invalid queue")
    queue_tables = [f"pgmq.q_{name.lower()}" for name in queues]
    sequences = [table + "_msg_id_seq" for table in queue_tables]
    grants = ["USAGE ON SCHEMA pgmq"]
    if service == "api":
        grants += ["INSERT, SELECT ON video, pgmq.q_preprocess_request",
                   "USAGE ON SEQUENCE pgmq.q_preprocess_request_msg_id_seq"]
    elif service == "owner":
        archive_tables = [f"pgmq.a_{name.lower()}" for name in queues]
        tables = [
            "pipeline_consumer_slot", "pipeline_worker_policy", "pipeline_message_handoff",
            *queue_tables, *archive_tables,
        ]
        grants.append("SELECT, INSERT, UPDATE, DELETE ON " + ", ".join(tables))
    elif service == "orm":
        grants += ["SELECT ON model_release",
                   "SELECT, INSERT, UPDATE, DELETE ON video, asset, transcript_segment, chunk, "
                   "vector_index_entry, pipeline_run, pipeline_audio_part, pipeline_frame_candidate, "
                   "pipeline_chunk_work, pipeline_embedding_batch",
                   "SELECT, INSERT ON " + ", ".join(queue_tables),
                   "USAGE ON SEQUENCE " + ", ".join(sequences)]
    return grants


@asynccontextmanager
async def limited_login(db, service, queues=()):
    if os.environ.get("SCALE_ROLE_LIMITS") != "1":
        yield
        return
    env = f"SCALE_{service.upper()}_LOGIN"
    if env in os.environ or service not in ROLE_LIMITS:
        raise RuntimeError("Expected a clean parent environment")
    role = f"scale_{service}_{secrets.token_hex(8)}"
    password = secrets.token_hex(24)
    expiry = (datetime.now(UTC) + timedelta(hours=2)).isoformat()
    grants = _role_access(service, queues)
    async with db.transaction():
        await db.execute(f"""
            CREATE ROLE {role} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT
            CONNECTION LIMIT {ROLE_LIMITS[service]} PASSWORD '{password}' VALID UNTIL '{expiry}'
        """)
        for grant in grants:
            await db.execute(f"GRANT {grant} TO {role}")
    os.environ[env] = f"{role}:{password}"
    try:
        yield
    finally:
        del os.environ[env]
        await db.execute(f"ALTER ROLE {role} NOLOGIN")
        async with asyncio.timeout(10):
            while await db.fetchval("SELECT count(*) FROM pg_stat_activity WHERE usename=$1", role):
                await asyncio.sleep(.05)
        async with db.transaction():
            for grant in reversed(grants):
                await db.execute(f"REVOKE {grant} FROM {role}")
            await db.execute(f"DROP ROLE {role}")


def check_memory():
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemAvailable:") and (available := int(line.split()[1])) > 1200 * 1024:
            return available // 1024
    raise MemoryError("Host memory guard")


async def guarded_db():
    offline()
    db = await asyncpg.connect(DSN, command_timeout=60)
    try:
        await require_empty(db)
    except BaseException:
        await db.close()
        raise
    return db


async def require_empty(db):
    if not await db.fetchval("select pg_try_advisory_lock(hashtext('contention_replay'))"):
        raise RuntimeError("Concurrent experiment")
    if await db.fetchval("select exists(select from video union all select from pipeline_embedding_batch)"):
        raise RuntimeError("Experiment database must be empty")
    if await db.fetchval("""
        select exists(select from pg_stat_activity where datname=current_database()
                      and application_name in ('pipeline-owner','biblio-api','pipeline-orm'))
    """):
        raise RuntimeError("Stop other API and worker sessions before testing")
    if await db.fetchval("select to_regclass('pipeline_worker_policy') is not null"):
        if await db.fetchval("select exists(select from pipeline_worker_policy union all select from pipeline_consumer_slot)"):
            raise RuntimeError("Refuse to overwrite an existing worker policy")


def submission_counts(reports):
    requests = sum(stats["requests"] for stats, _ in reports)
    counts = Counter()
    for stats, _ in reports:
        counts.update(stats.get("retry", {}))
    if not counts:
        return dict(requests=requests)
    return dict(requests=requests, attempts=requests + counts["resubmissions"], **counts)


def active_requests(reports):
    # Monotonic timestamps share a clock across local Uvicorn processes.
    live = peak = total = 0
    for _, change in heapq.merge(*(stats["activity"] for stats, _ in reports)):
        live += change
        total += change > 0
        peak = max(peak, live)
    assert live == 0
    return dict(server_requests=total, peak_active_requests=peak)


async def monitor(db, stats):
    while True:
        available = check_memory()
        stats["min_available_mib"] = min(available, stats.get("min_available_mib", available))
        count, worker, api, owners, pooled, admitted, replicas = await db.fetchrow("""
            select count(*), count(*) filter (where application_name in ('pipeline-owner','pipeline-orm')),
                count(*) filter (where application_name='biblio-api'),
                count(*) filter (where application_name='pipeline-owner'),
                count(*) filter (where application_name='pipeline-orm'),
                (select count(*) from pg_locks where locktype='advisory' and objsubid=2 and granted
                    and database=(select oid from pg_database where datname=current_database())
                    and classid=hashtext('biblio_api_connection')::oid),
                (select count(*) from pg_locks where locktype='advisory' and objsubid=2 and granted
                    and database=(select oid from pg_database where datname=current_database())
                    and classid=hashtext('pipeline_worker')::oid)
            from pg_stat_activity where datname=current_database()
        """)
        stats["peak_owner_connections"] = max(stats.get("peak_owner_connections", 0), owners)
        stats["peak_orm_connections"] = max(stats.get("peak_orm_connections", 0), pooled)
        stats["peak_api_admitted"] = max(stats.get("peak_api_admitted", 0), admitted)
        stats["peak_workers_admitted"] = max(stats.get("peak_workers_admitted", 0), replicas)
        stats["peak_worker_connections"] = max(stats.get("peak_worker_connections", 0), worker)
        stats["peak_api_connections"] = max(stats.get("peak_api_connections", 0), api)
        stats["peak_connections"] = max(stats.get("peak_connections", 0), count)
        await asyncio.sleep(.025)
