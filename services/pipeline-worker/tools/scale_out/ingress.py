"""Run with core-api on sys.path, against the isolated database only."""
import asyncio
import json
import logging
import os
import sys
import time
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import asdict, replace
from uuid import UUID, uuid4

from safety import (
    DSN, URL, active_requests, check_memory, guarded_db, limited_login, monitor, offline, service_url, submission_counts,
)
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.infra.pgmq_client import PGMQBrokerClient
from src.schemas.video_dto import ExternalUrlVideoCreateRequest
from src.services.video_service import VideoService


@asynccontextmanager
async def service_sender(mode, request, user, stats):
    if mode == "legacy":
        # Use this mode only with core-api at dda96d8.
        engine = create_async_engine(URL, pool_size=8, max_overflow=0)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        broker = PGMQBrokerClient(dsn=DSN)
    else:
        from src.core.config import Settings
        from src.core.dependencies import _build_db_session_factory

        config = Settings.model_construct(database_url=service_url())
        factory = _build_db_session_factory(config)
        engine = factory.kw["bind"]
        broker = PGMQBrokerClient(session_factory=factory)
    options = {}
    if mode == "batch":
        from src.services.external_video_ingest import (
            ExternalVideoIngestBatcher, ExternalVideoIngestWriter, build_ingest_batch_policy,
        )
        policy = replace(build_ingest_batch_policy(config), **json.loads(os.getenv("INGEST_POLICY", "{}")))
        stats["policy"] = asdict(policy)
        writer = ExternalVideoIngestWriter(
            db_session_factory=factory, broker_client=broker,
        )
        options["external_video_ingest"] = ExternalVideoIngestBatcher(flush_batch=writer.write, policy=policy)
    service = VideoService(db_session_factory=factory, storage_client=object(), broker_client=broker, **options)

    async def send(trace_id, _size):
        result = await service.create_video(request, requester_user_id=user, trace_id=trace_id)
        return [(str(result.payload.video_id), str(trace_id))]

    try:
        yield send
    finally:
        try:
            if "external_video_ingest" in options:
                await options["external_video_ingest"].close()
        finally:
            await engine.dispose()


def retry_overload(send, stats):
    width = int(os.getenv("INGEST_RETRY_WIDTH", "0"))
    if not 0 <= width <= 32:
        raise ValueError("Invalid retry concurrency")
    if not width:
        return send
    slots = asyncio.Semaphore(width)
    counts = stats["retry"] = Counter()

    async def submit(trace_id, size):
        for attempt, pause in enumerate((0, .1, .2, .4, .8, 1.6)):
            try:
                if not attempt:
                    return await send(trace_id, size)
                await asyncio.sleep(pause)
                async with slots:
                    counts["resubmissions"] += 1
                    receipts = await send(trace_id, size)
                counts["recovered_requests"] += 1
                counts["recovered_videos"] += size
                return receipts
            except OverloadRejected:
                if not attempt:
                    counts["initial_requests_503"] += 1
                    counts["initial_videos_503"] += size
        raise OverloadRejected("HTTP 503: SERVICE_UNAVAILABLE")

    return submit


class OverloadRejected(RuntimeError):
    """Only a confirmed pre-admission rejection permits a retry in this test."""


@asynccontextmanager
async def http_sender(mode, request, user, stats):
    from local_http import http_client
    from src.core.config import Settings
    from src.infra.inmemory_storage import InMemoryStorageClient
    from src.main import create_app
    from src.services.external_video_ingest import build_ingest_batch_policy
    from tests.support import TEST_JWT_SIGNING_KEY, auth_headers, create_token

    settings = Settings(
        _env_file=None, GCP_PROJECT_ID="offline", GCS_VIDEO_BUCKET_NAME="offline",
        JWT_SECRET_KEY=TEST_JWT_SIGNING_KEY, DATABASE_URL=service_url(), BROKER_TYPE="pgmq",
    )
    stats["policy"] = asdict(build_ingest_batch_policy(settings)) if settings.external_ingest_batch_enabled else None
    app = create_app(settings=settings)
    app.state.container.storage_client = InMemoryStorageClient()
    headers = auth_headers(create_token(TEST_JWT_SIGNING_KEY, str(user)))
    item = request.model_dump_json().encode()
    bulk = mode.endswith("-batch")
    endpoint = "/api/v1/videos/batch" if bulk else "/api/v1/videos"
    headers["content-type"] = "application/json"
    async with http_client(app, mode, stats) as post:
        async def send(trace_id, size):
            body = b'{"videos":[' + b",".join([item] * size) + b"]}" if bulk else item
            response = await post(endpoint, headers={**headers, "X-Trace-Id": str(trace_id)}, content=body)
            if response.headers.get("X-Trace-Id") != str(trace_id):
                raise RuntimeError("Trace ID mismatch")
            if response.status_code != 202:
                code = response.json().get("code")
                if response.status_code == 503 and code == "SERVICE_UNAVAILABLE":
                    raise OverloadRejected("HTTP 503: SERVICE_UNAVAILABLE")
                raise RuntimeError(f"HTTP {response.status_code}: {code}")
            if bulk:
                receipts = response.json()["videos"]
                assert len(receipts) == size
                return [(receipt["video_id"], receipt["trace_id"]) for receipt in receipts]
            return [(response.json()["video_id"], str(trace_id))]

        yield retry_overload(send, stats)


async def produce(count, user, *, barrier=False):
    mode = os.getenv("INGEST_MODE", "batch")
    if mode not in {"asgi", "asgi-batch", "http", "http-batch", "batch", "legacy", "direct"}:
        raise ValueError("Unknown ingress mode")
    stats = {"offered": count, "mode": mode, "loop": type(asyncio.get_running_loop()).__module__}
    request = ExternalUrlVideoCreateRequest(
        title="scale-out", category="IT", input_type="EXTERNAL_URL", source_url="https://youtu.be/offline",
    )
    sender = http_sender if mode.startswith(("asgi", "http")) else service_sender
    async with sender(mode, request, user, stats) as send:
        if barrier:
            print("ready", flush=True)
            if sys.stdin.readline().strip() != "go":
                raise RuntimeError("Missing go signal")
        return await timed_burst(count, send, stats)


async def timed_burst(count, send, stats):
    group = int(os.environ.get("INGEST_GROUP_SIZE", 256)) if stats["mode"].endswith("-batch") else 1
    if not 0 < group <= 256:
        raise ValueError("Invalid batch size")
    errors = Counter()
    elapsed = []
    start = time.perf_counter()

    async def create(index):
        if index % 256 == 0:
            check_memory()
        size = min(group, count-index)
        try:
            receipts = await send(uuid4(), size)
            elapsed.append(time.perf_counter() - start)
            return receipts
        except MemoryError:
            raise
        except Exception as exc:
            errors[f"{type(exc).__name__}: {str(exc)[:140]}"] += size

    waves = int(os.getenv("INGEST_WAVES", "1"))
    if not 0 < waves <= count:
        raise ValueError("Invalid wave count")
    calls = range(0, count, group)
    width = (len(calls) + waves - 1) // waves
    responses = []
    for offset in range(0, len(calls), width):
        responses.extend(await asyncio.gather(*(create(i) for i in calls[offset:offset+width])))
    end = time.perf_counter()
    elapsed.sort()
    stats.update(start=start, end=end, waves=waves, errors=errors, requests=len(responses), group_size=group,
                 rejected_requests=sum(response is None for response in responses),
                 p99=elapsed[int(.99 * len(elapsed))] if elapsed else None)
    return stats, [pair for group in responses if group for pair in group]


async def parallel(count, user, clients):
    if not 1 <= clients <= min(count, 16):
        raise ValueError("Invalid producer count")
    workers = []
    try:
        for i in range(clients):
            check_memory()
            worker = await asyncio.create_subprocess_exec(
                sys.executable, __file__, "producer", str(count // clients + int(i < count % clients)), str(user),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            )
            workers.append(worker)
        for worker in workers:
            if await worker.stdout.readline() != b"ready\n":
                raise RuntimeError("Ingress producer did not start")
        replies = await asyncio.gather(*(worker.communicate(b"go\n") for worker in workers))
        return [json.loads(reply) for reply, _ in replies]
    finally:
        for worker in workers:
            if worker.returncode is None:
                worker.kill()
            await worker.wait()


async def audit(db, user, reports, stats):
    duration = max(r["end"] for r, _ in reports) - min(r["start"] for r, _ in reports)
    pairs = [tuple(pair) for _, responses in reports for pair in responses]
    rows = await db.fetch("select id::text from video where user_id=$1", user)
    queued = await db.fetch("""select message->'video_ids'->>0,message->>'trace_id'
                               from pgmq.q_preprocess_request""")
    ids = {row[0] for row in queued}
    errors = sum((Counter(r["errors"]) for r, _ in reports), Counter())
    stats.update(**submission_counts(reports), group_size=reports[0][0]["group_size"],
                 mode=reports[0][0]["mode"], policy=reports[0][0].get("policy"), seconds=duration,
                 loop=reports[0][0]["loop"], accepted=len(pairs),
                 http_client=reports[0][0].get("http_client"), sockets=reports[0][0].get("sockets"), waves=reports[0][0]["waves"],
                 rps=len(pairs)/duration, video=len(rows), queued=len(queued),
                 rejected_requests=sum(r["rejected_requests"] for r, _ in reports),
                 missing=len(set(pairs)-{tuple(r) for r in queued}), orphan=len({r[0] for r in rows}-ids),
                 duplicates=len(queued)-len(ids), errors=errors,
                 max_client_p99=max((r["p99"] or 0) for r, _ in reports))
    if "activity" in reports[0][0]:
        stats.update(active_requests(reports))
        assert stats["server_requests"] == stats.get("attempts", stats["requests"])
    print(json.dumps(stats), flush=True)
    assert stats["peak_api_admitted"] <= 32
    if os.environ.get("SCALE_ROLE_LIMITS") == "1":
        assert stats["peak_api_connections"] <= 32
    assert len(rows) == len(queued) == len(pairs) == len(ids) == len({trace for _, trace in pairs})
    assert not stats["missing"] and not stats["orphan"]
    assert len(pairs) + sum(errors.values()) == stats["offered"]


async def run(count):
    db = await guarded_db()
    user = uuid4()
    clients = int(os.getenv("INGEST_CLIENTS", "1"))
    stats = {"offered": count, "clients": clients, "role_limits": os.getenv("SCALE_ROLE_LIMITS") == "1"}
    try:
        await db.execute("select pgmq.create('PREPROCESS_REQUEST')")
        if await db.fetchval("select count(*) from pgmq.q_preprocess_request"):
            raise RuntimeError("Nonempty ingress queue")
        async with limited_login(db, "api"), asyncio.TaskGroup() as tasks:
            sample = tasks.create_task(monitor(db, stats))
            if clients == 1:
                reports = [await produce(count, user)]
            else:
                reports = await parallel(count, user, clients)
            sample.cancel()
        await audit(db, user, reports, stats)
    finally:
        try:
            started = time.perf_counter()
            await cleanup(db, user)
            print(json.dumps({"cleanup_seconds": time.perf_counter() - started}), flush=True)
        finally:
            await db.close()


async def cleanup(db, user):
    async with db.transaction():
        # Refresh empty-table estimates after measurement, before joins and per-row FK checks.
        await db.execute("ANALYZE video, pgmq.q_preprocess_request")
        await db.execute("SET LOCAL enable_nestloop=off")
        await db.execute("""delete from pgmq.q_preprocess_request q using video v
            where (q.message->'video_ids'->>0)::uuid=v.id and v.user_id=$1""", user)
        await db.execute("SET LOCAL enable_nestloop=DEFAULT")
        await db.execute("delete from video where user_id=$1", user)


def client_runner():
    loop = os.getenv("INGEST_LOOP", "asyncio")
    if loop == "asyncio":
        factory = None
    elif loop == "uvloop":
        import uvloop

        factory = uvloop.new_event_loop
    else:
        raise ValueError("Unexpected producer event loop")
    return asyncio.Runner(loop_factory=factory)


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    if sys.argv[1] == "batch":
        offline()
        results = asyncio.run(parallel(int(sys.argv[2]), UUID(sys.argv[3]), int(sys.argv[4])))
        print(json.dumps(results))
    elif sys.argv[1] == "producer":
        offline()
        with client_runner() as runner:
            print(json.dumps(runner.run(produce(int(sys.argv[2]), UUID(sys.argv[3]), barrier=True))))
    else:
        for n in sys.argv[1:]:
            with client_runner() as runner:
                runner.run(run(int(n)))
