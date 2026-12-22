"""Use only a disposable, empty PostgreSQL database with PGMQ installed.

Covers repeated abnormal handoffs of delete and preprocess messages: quarantine with a
durable receipt, continued progress for later messages, operator requeue, and the
fresh/stale PROCESSING split. Set PIPELINE_TEST_POSTGRES_URL to a *_test database.
"""
import os
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from uuid import uuid4

import asyncpg
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.bootstrap import WorkerHandlers
from src.config.settings import Settings
from src.infra.ai.retry_policy import INTERRUPTED_HANDOFF_LIMIT_EXCEEDED_CODE
from src.infra.db.models import Base, VideoModel
from src.infra.queue.consumer import InterruptedHandoffPending, PipelineWorkerConsumer
from src.infra.queue.pgmq_client import PGMQBrokerClient
from src.infra.queue.quarantine_recovery import list_quarantined_sql, requeue_quarantined_sql
from src.infra.queue.worker_session import WorkerSession
from src.schemas.messages import MessageType
from tests.db_safety import NonEmptyTestDatabaseError, ensure_database_is_empty

POSTGRES_URL = os.getenv("PIPELINE_TEST_POSTGRES_URL")
pytestmark = pytest.mark.skipif(not POSTGRES_URL, reason="PIPELINE_TEST_POSTGRES_URL is required")
QUEUES = ("DELETE_REQUEST", "PROJECT_DELETE_REQUEST", "PREPROCESS_REQUEST")
HANDOFF_LIMIT = 2


@pytest_asyncio.fixture
async def postgres():
    url = make_url(POSTGRES_URL)
    if not url.database or not url.database.endswith("_test"):
        pytest.fail("Use a disposable *_test database")
    dsn = POSTGRES_URL.replace("+asyncpg", "")
    db = await asyncpg.connect(dsn)
    try:
        await ensure_database_is_empty(db)
        for queue in QUEUES:
            if await db.fetchval("SELECT to_regclass($1) IS NOT NULL", f"pgmq.q_{queue.lower()}"):
                raise NonEmptyTestDatabaseError(f"The {queue} queue already exists")
    except NonEmptyTestDatabaseError as exc:
        await db.close()
        pytest.fail(str(exc))
    engine = create_async_engine(POSTGRES_URL, pool_size=4, max_overflow=0)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        for queue in QUEUES:
            await db.execute("SELECT pgmq.create($1)", queue)
        async with AsyncExitStack() as stack:
            async def worker():
                session = await WorkerSession.open(
                    dsn, dict.fromkeys(QUEUES, 1), db_budget=12, pool_size=1,
                )
                stack.push_async_callback(session.close)
                return session, PGMQBrokerClient(session)

            yield db, async_sessionmaker(engine, expire_on_commit=False), worker
    finally:
        for queue in QUEUES:
            await db.execute("SELECT pgmq.drop_queue($1)", queue)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.drop_all)
        await engine.dispose()
        await db.close()


def _delete_payload(queue: str) -> dict:
    payload = {
        "message_type": queue, "payload_version": "v2", "trace_id": str(uuid4()),
        "attempt": 1, "issued_at": "2026-12-16T09:00:00Z",
    }
    if queue == "DELETE_REQUEST":
        payload["video_ids"] = [str(uuid4())]
    else:
        payload["project_id"] = str(uuid4())
    return payload


def _preprocess_payload(video_ids: list) -> dict:
    return {
        "message_type": "PREPROCESS_REQUEST", "payload_version": "v2", "trace_id": str(uuid4()),
        "attempt": 1, "video_ids": [str(key) for key in video_ids],
        "issued_at": "2026-12-16T09:00:00Z",
    }


async def _crash_deliveries(worker, queue: str, times: int) -> None:
    """Claim the head message and kill the owner session `times` times (abnormal handoff)."""
    for _ in range(times):
        owner, client = await worker()
        assert await client.consume(queue)
        await owner.close()


def _settings() -> Settings:
    return Settings(
        BROKER_TYPE="inmemory", DATABASE_URL="sqlite", GCP_PROJECT_ID="gcp",
        GCS_VIDEO_BUCKET_NAME="bucket", EMBEDDING_API_URL="https://embedding.local/embed",
    )


def _consumer(handlers: WorkerHandlers, seen: list[str]) -> PipelineWorkerConsumer:
    def record(envelope) -> None:
        seen.append(envelope.message_type.value)

    return PipelineWorkerConsumer(
        {MessageType(queue): record for queue in QUEUES},
        max_interrupted_handoffs=HANDOFF_LIMIT,
        envelope_failure_handler=handlers._fail_interrupted_envelope,
    )


@pytest.mark.parametrize("queue", ["DELETE_REQUEST", "PROJECT_DELETE_REQUEST"])
async def test_repeated_handoffs_quarantine_delete_keep_receipt_and_allow_requeue(postgres, queue):
    db, factory, worker = postgres
    handlers = WorkerHandlers(_settings(), factory, None, None)
    seen: list[str] = []
    consumer = _consumer(handlers, seen)
    owner, client = await worker()
    await client.enqueue(queue, _delete_payload(queue))
    await client.enqueue(queue, _delete_payload(queue))
    await owner.close()
    [poison_id, normal_id] = [row["msg_id"] for row in await db.fetch(
        f"SELECT msg_id FROM pgmq.q_{queue.lower()} ORDER BY msg_id")]
    await _crash_deliveries(worker, queue, HANDOFF_LIMIT + 1)

    _, client = await worker()
    assert await consumer.run_once(client, queue) is True
    assert seen == []
    assert await db.fetchval(
        f"SELECT count(*) FROM pgmq.a_{queue.lower()} WHERE msg_id = $1", poison_id) == 1
    assert await db.fetchval(
        "SELECT handoff_count FROM pipeline_message_handoff WHERE queue_name = $1 AND message_id = $2",
        queue, poison_id) == HANDOFF_LIMIT + 1

    assert await consumer.run_once(client, queue) is True
    assert seen == [queue]
    assert await db.fetchval(f"SELECT count(*) FROM pgmq.q_{queue.lower()}") == 0
    assert await db.fetchval(
        "SELECT count(*) FROM pipeline_message_handoff WHERE message_id = $1", normal_id) == 0

    listed = await db.fetch(list_quarantined_sql(MessageType(queue)), queue)
    assert [row["message_id"] for row in listed] == [poison_id]

    requeue = requeue_quarantined_sql(MessageType(queue))
    assert await db.fetchval(requeue, queue, normal_id) is None
    new_id = await db.fetchval(requeue, queue, poison_id)
    assert new_id is not None and new_id != poison_id
    assert await db.fetchval(requeue, queue, poison_id) is None
    assert await db.fetch(list_quarantined_sql(MessageType(queue)), queue) == []

    [requeued] = await client.consume(queue)
    assert requeued.receipt_handle == str(new_id) and requeued.handoff_count == 0
    await client.ack(queue, requeued.receipt_handle)
    assert await db.fetchval(f"SELECT count(*) FROM pgmq.q_{queue.lower()}") == 0


async def test_requeued_poison_delete_is_quarantined_again_after_new_abnormal_handoffs(postgres):
    db, factory, worker = postgres
    queue = "DELETE_REQUEST"
    consumer = _consumer(WorkerHandlers(_settings(), factory, None, None), [])
    owner, client = await worker()
    await client.enqueue(queue, _delete_payload(queue))
    await owner.close()
    await _crash_deliveries(worker, queue, HANDOFF_LIMIT + 1)
    _, client = await worker()
    await consumer.run_once(client, queue)
    first = await db.fetchval("SELECT message_id FROM pipeline_message_handoff")
    new_id = await db.fetchval(requeue_quarantined_sql(MessageType(queue)), queue, first)

    await _crash_deliveries(worker, queue, HANDOFF_LIMIT + 1)
    _, client = await worker()
    await consumer.run_once(client, queue)

    rows = await db.fetch(list_quarantined_sql(MessageType(queue)), queue)
    assert [row["message_id"] for row in rows] == [new_id]


async def _seed_videos(factory, claims: dict[str, datetime | None]) -> dict[str, object]:
    ids = {name: uuid4() for name in claims}
    async with factory.begin() as session:
        session.add_all([
            VideoModel(
                id=ids[name], user_id=uuid4(), title=name, category="IT", input_type="LOCAL_FILE",
                status="UPLOADED" if name == "uploaded" else "PROCESSING",
                processing_claimed_at=claimed_at,
            )
            for name, claimed_at in claims.items()
        ])
    return ids


async def test_fresh_processing_is_retried_then_failed_once_claim_goes_stale(postgres):
    db, factory, worker = postgres
    queue = "PREPROCESS_REQUEST"
    handlers = WorkerHandlers(_settings(), factory, None, None)
    consumer = _consumer(handlers, [])
    ids = await _seed_videos(factory, {"fresh": datetime.now(UTC), "uploaded": None})
    owner, client = await worker()
    await client.enqueue(queue, _preprocess_payload([ids["fresh"], ids["uploaded"]]))
    await owner.close()
    await _crash_deliveries(worker, queue, HANDOFF_LIMIT + 1)

    _, client = await worker()
    with pytest.raises(InterruptedHandoffPending):
        await consumer.run_once(client, queue)
    assert await db.fetchval("SELECT count(*) FROM pgmq.q_preprocess_request") == 1
    assert await db.fetchval("SELECT count(*) FROM pgmq.a_preprocess_request") == 0
    async with factory() as session:
        statuses = dict((await session.execute(select(VideoModel.title, VideoModel.status))).all())
    assert statuses == {"fresh": "PROCESSING", "uploaded": "FAILED"}

    await db.execute(
        "UPDATE video SET processing_claimed_at = now() - interval '1 day' WHERE title = 'fresh'")
    await db.execute("UPDATE pgmq.q_preprocess_request SET vt = now() - interval '1 second'")
    assert await consumer.run_once(client, queue) is True
    assert await db.fetchval("SELECT count(*) FROM pgmq.q_preprocess_request") == 0
    assert await db.fetchval("SELECT count(*) FROM pgmq.a_preprocess_request") == 1
    async with factory() as session:
        rows = (await session.execute(
            select(VideoModel.status, VideoModel.failure_code, VideoModel.failed_stage))).all()
    assert {tuple(row) for row in rows} == {
        ("FAILED", INTERRUPTED_HANDOFF_LIMIT_EXCEEDED_CODE, "DOWNLOAD")}


async def test_failure_hook_error_keeps_preprocess_message_queued(postgres):
    db, factory, worker = postgres
    queue = "PREPROCESS_REQUEST"
    handlers = WorkerHandlers(_settings(), factory, None, None)
    consumer = _consumer(handlers, [])
    ids = await _seed_videos(factory, {"uploaded": None})
    owner, client = await worker()
    await client.enqueue(queue, _preprocess_payload([ids["uploaded"]]))
    await owner.close()
    await _crash_deliveries(worker, queue, HANDOFF_LIMIT + 1)
    await db.execute("ALTER TABLE video RENAME TO video_unavailable")
    try:
        _, client = await worker()
        with pytest.raises(Exception):
            await consumer.run_once(client, queue)
    finally:
        await db.execute("ALTER TABLE video_unavailable RENAME TO video")
    assert await db.fetchval("SELECT count(*) FROM pgmq.q_preprocess_request") == 1
    assert await db.fetchval("SELECT count(*) FROM pgmq.a_preprocess_request") == 0
