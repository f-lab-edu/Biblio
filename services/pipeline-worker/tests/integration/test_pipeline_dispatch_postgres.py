"""Use only a disposable, empty PostgreSQL database with PGMQ installed."""
import asyncio
import os
from contextlib import AsyncExitStack
from dataclasses import replace
from datetime import UTC, datetime
from threading import Event
from uuid import uuid4

import asyncpg
import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.bootstrap import _serve, build_worker_engine
from src.config.settings import Settings
from src.infra.ai.retry_policy import INTERRUPTED_HANDOFF_LIMIT_EXCEEDED_CODE
from src.infra.db.models import Base, PipelineAudioPartModel, PipelineRunModel, VideoModel
from src.infra.db.normalization_repository import NormalizationRepository
from src.infra.db.pipeline_work_repository import PipelineWorkRepository
from src.infra.db.stage_message_guard import SqlAlchemyStageMessageClaimer
from src.infra.db.transcription_repository import TranscriptionRepository
from src.infra.queue.consumer import PipelineWorkerConsumer, StageHandlerResult
from src.infra.queue.pgmq_client import PGMQBrokerClient
from src.infra.queue.transactional_pgmq import TransactionalPGMQPublisher
from src.infra.queue.worker_session import WorkerCapacityError, WorkerSession
from src.schemas.messages import MessageType, TranscribePartMessage
from src.services.stage_delivery import execute_stage
from src.telemetry.performance_sampler import collect_queue_sample, run_queue_sampler
from tests.db_safety import NonEmptyTestDatabaseError, ensure_database_is_empty
from tools.scale_out.safety import limited_login

POSTGRES_URL = os.getenv("PIPELINE_TEST_POSTGRES_URL")
pytestmark = pytest.mark.skipif(not POSTGRES_URL, reason="PIPELINE_TEST_POSTGRES_URL is required")
QUEUE = "NORMALIZE_VIDEO"


@pytest_asyncio.fixture
async def postgres():
    url = make_url(POSTGRES_URL)
    if not url.database or not url.database.endswith("_test"):
        pytest.fail("Use a disposable *_test database")
    dsn = POSTGRES_URL.replace("+asyncpg", "")
    db = await asyncpg.connect(dsn)
    try:
        await ensure_database_is_empty(db)
        if await db.fetchval("SELECT to_regclass('pgmq.q_normalize_video') IS NOT NULL"):
            raise NonEmptyTestDatabaseError(f"The {QUEUE} queue already exists")
    except NonEmptyTestDatabaseError as exc:
        await db.close()
        pytest.fail(str(exc))
    engine = create_async_engine(POSTGRES_URL, pool_size=4, max_overflow=0)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        await db.execute("SELECT pgmq.create($1)", QUEUE)
        async with AsyncExitStack() as stack:
            async def worker(limit=2, budget=6):
                session = await WorkerSession.open(dsn, {QUEUE: limit}, db_budget=budget, pool_size=1)
                stack.push_async_callback(session.close)
                return session, PGMQBrokerClient(session)

            yield db, async_sessionmaker(engine, expire_on_commit=False), worker
    finally:
        await db.execute("SELECT pgmq.drop_queue($1)", QUEUE)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.drop_all)
        await engine.dispose()
        await db.close()


async def seed(factory, count):
    ids = [uuid4() for _ in range(count)]
    async with factory.begin() as session:
        session.add_all([
            VideoModel(id=key, user_id=uuid4(), title="scale", category="IT",
                       input_type="LOCAL_FILE", status="UPLOADED")
            for key in ids
        ])
    return ids


async def test_parallel_ingress_publishes_all_once_before_consumers_start(postgres):
    db, factory, _ = postgres
    ids = await seed(factory, 40)
    repo = PipelineWorkRepository(factory)
    async with asyncio.timeout(20):
        await asyncio.gather(*(
            repo.start_pipeline_run(key, "v1", trace_id=uuid4()) for key in ids * 2
        ))
    rows = await db.fetch("""
        SELECT v.id FROM video v JOIN pipeline_run r ON r.video_id=v.id
        JOIN pgmq.q_normalize_video q ON q.msg_id=r.normalization_message_id
        WHERE (q.message->>'video_id')::uuid=v.id AND r.normalization_status='DISPATCHED'
    """)
    assert len(rows) == len(ids)
    assert {row["id"] for row in rows} == set(ids)
    assert await db.fetchval("SELECT count(*) FROM pgmq.q_normalize_video") == len(ids)


async def test_failure_after_send_rolls_back_video_run_and_queue(postgres):
    db, factory, _ = postgres
    [video_id] = await seed(factory, 1)

    class BrokenPublisher(TransactionalPGMQPublisher):
        async def send(self, session, queue_name, payload):
            await super().send(session, queue_name, payload)
            raise RuntimeError("after send")

    repo = PipelineWorkRepository(factory, BrokenPublisher())
    with pytest.raises(RuntimeError, match="after send"):
        await repo.start_pipeline_run(video_id, "v1", trace_id=uuid4())
    async with factory() as session:
        assert await session.scalar(select(VideoModel.status)) == "UPLOADED"
        assert await session.scalar(select(PipelineRunModel.id)) is None
    assert await db.fetchval("SELECT count(*) FROM pgmq.q_normalize_video") == 0


async def test_slot_limit_and_immediate_reclaim_preserve_receipt_and_attempt(postgres):
    db, _, worker = postgres
    owners = [await worker() for _ in range(3)]
    for i in range(6):
        await owners[0][1].enqueue(QUEUE, {"i": i})
    results = await asyncio.gather(*(client.consume(QUEUE) for _, client in owners))
    active = [i for i, result in enumerate(results) if result]
    assert len(active) == 2
    assert len({results[i][0].receipt_handle for i in active}) == 2
    waiting = owners[results.index([])][1]
    assert await waiting.consume(QUEUE) == []
    victim = active[0]
    original = results[victim][0]
    await owners[victim][0].close()
    async with asyncio.timeout(2):
        [handoff] = await waiting.consume(QUEUE)
    assert handoff == replace(original, handoff_count=1)
    await waiting.ack(QUEUE, handoff.receipt_handle)
    assert await db.fetchval("SELECT count(*) FROM pgmq.a_normalize_video") == 1
    assert await db.fetchval("SELECT count(*) FROM pipeline_message_handoff") == 0


async def test_limited_owner_claims_recovers_and_acks_a_delivery(postgres, monkeypatch):
    db, _, _ = postgres
    monkeypatch.setenv("SCALE_ROLE_LIMITS", "1")
    async with limited_login(db, "owner", [QUEUE]), AsyncExitStack() as stack:
        role, password = os.environ["SCALE_OWNER_LOGIN"].split(":", 1)
        url = make_url(POSTGRES_URL).set(drivername="postgresql", username=role, password=password)
        dsn = url.render_as_string(hide_password=False)
        assert not await db.fetchval("SELECT rolsuper FROM pg_roles WHERE rolname = $1", role)
        assert not await db.fetchval("SELECT has_table_privilege($1, 'pipeline_audio_part', 'SELECT')", role)

        first = await WorkerSession.open(dsn, {QUEUE: 1}, db_budget=6, pool_size=1)
        stack.push_async_callback(first.close)
        receipt = await db.fetchval("SELECT pgmq.send($1, $2::jsonb)", QUEUE, '{"limited": true}')
        [original] = await PGMQBrokerClient(first).consume(QUEUE)
        assert original.receipt_handle == str(receipt)
        await first.close()

        second = await WorkerSession.open(dsn, {QUEUE: 1}, db_budget=6, pool_size=1)
        stack.push_async_callback(second.close)
        client = PGMQBrokerClient(second)
        [recovered] = await client.consume(QUEUE)
        assert recovered == replace(original, handoff_count=1)
        await client.ack(QUEUE, recovered.receipt_handle)
        assert await db.fetchval("SELECT count(*) FROM pgmq.a_normalize_video WHERE msg_id = $1", receipt) == 1
        assert await db.fetchval("SELECT count(*) FROM pipeline_message_handoff") == 0


async def test_owner_backend_loss_recovers_each_inflight_slot_once(postgres):
    db, _, worker = postgres
    owner, victim = await worker(limit=4)
    _, first = await worker(limit=4)
    _, second = await worker(limit=4)
    for i in range(5):
        await victim.enqueue(QUEUE, {"i": i})
    held = [(await victim.consume(QUEUE))[0] for _ in range(4)]
    async with owner.acquire() as connection:
        pid = connection.get_server_pid()
    assert await db.fetchval("SELECT pg_terminate_backend($1)", pid)
    await asyncio.wait_for(owner.lost.wait(), 2)
    with pytest.raises(ConnectionError, match="session lost"):
        await victim.ack(QUEUE, held[0].receipt_handle)
    expected_recovered = [replace(message, handoff_count=1) for message in held]
    recovered = {}
    async with asyncio.timeout(3):
        while len(recovered) < len(held):
            results = await asyncio.gather(first.consume(QUEUE), second.consume(QUEUE))
            for client, deliveries in zip((first, second), results, strict=True):
                for message in deliveries:
                    assert message in expected_recovered and message.receipt_handle not in recovered
                    recovered[message.receipt_handle] = client
    assert not await second.consume(QUEUE)
    for receipt, client in recovered.items():
        await client.ack(QUEUE, receipt)
    [fresh] = await first.consume(QUEUE)
    assert fresh.payload == {"i": 4}
    await first.ack(QUEUE, fresh.receipt_handle)
    assert await db.fetchval("SELECT count(*) FROM pgmq.a_normalize_video") == 5


async def test_claim_uses_visibility_order_and_keeps_future_messages_pending(postgres):
    db, _, worker = postgres
    _, client = await worker(limit=1)
    for name in ("newer", "older", "delayed"):
        await client.enqueue(QUEUE, {"name": name})
    await db.execute("""
        UPDATE pgmq.q_normalize_video
        SET vt = now() + CASE message->>'name'
            WHEN 'newer' THEN interval '-1 minute'
            WHEN 'older' THEN interval '-2 minutes'
            ELSE interval '1 hour' END
    """)
    for expected in ("older", "newer"):
        [delivery] = await client.consume(QUEUE)
        assert delivery.payload["name"] == expected
        await client.ack(QUEUE, delivery.receipt_handle)
    assert not await client.consume(QUEUE)
    assert await db.fetchval("SELECT read_ct FROM pgmq.q_normalize_video") == 0


@pytest.mark.parametrize("delayed", [False, True])
async def test_idle_poll_leaves_slot_free_for_other_workers(postgres, delayed):
    db, _, worker = postgres
    owner, client = await worker(limit=1)
    if delayed:
        await client.enqueue(QUEUE, {"part": 1})
        await db.execute("UPDATE pgmq.q_normalize_video SET vt = now() + interval '1 hour'")

    async with owner.acquire() as connection:
        transaction = connection.transaction()
        await transaction.start()
    try:
        assert not await client.consume(QUEUE)
        free_slot = await db.fetchval("""
            SELECT slot FROM pipeline_consumer_slot
            WHERE queue_name = $1 AND owner IS NULL FOR UPDATE SKIP LOCKED
        """, QUEUE)
        assert free_slot == 1
    finally:
        async with owner.acquire():
            await transaction.rollback()


async def test_consumer_skips_locked_message_and_returns_for_it_after_unlock(postgres):
    db, _, worker = postgres
    _, client = await worker(limit=1)
    await client.enqueue(QUEUE, {"part": 1})
    await client.enqueue(QUEUE, {"part": 2})
    async with asyncio.timeout(5):
        async with db.transaction():
            blocked = await db.fetchval(
                "SELECT msg_id FROM pgmq.q_normalize_video ORDER BY vt, msg_id LIMIT 1 FOR UPDATE"
            )
            [other] = await client.consume(QUEUE)
            assert other.receipt_handle != str(blocked)
            await client.ack(QUEUE, other.receipt_handle)
            assert not await client.consume(QUEUE)

        [released] = await client.consume(QUEUE)
        assert released.receipt_handle == str(blocked)
        assert released.read_ct == 1
        await client.ack(QUEUE, released.receipt_handle)
    assert not await client.consume(QUEUE)
    assert await db.fetchval("SELECT count(*) FROM pgmq.a_normalize_video") == 2


@pytest.mark.parametrize("workload", [2, 40])
async def test_skipped_oldest_is_revisited_without_waiting_for_queue_to_drain(postgres, workload):
    db, _, worker = postgres
    _, client = await worker(limit=1)
    for index in range(workload):
        await client.enqueue(QUEUE, {"index": index})
    await db.execute("""
        UPDATE pgmq.q_normalize_video
        SET vt = now() - interval '1 minute' + (message->>'index')::integer * interval '1 millisecond'
    """)
    async with db.transaction():
        await db.execute("SELECT msg_id FROM pgmq.q_normalize_video ORDER BY vt LIMIT 1 FOR UPDATE")
        [second] = await client.consume(QUEUE)
        assert second.payload["index"] == 1
        await client.ack(QUEUE, second.receipt_handle)

    received = [1]
    async with asyncio.timeout(10):
        for _ in range(workload - 1):
            [delivery] = await client.consume(QUEUE)
            received.append(delivery.payload["index"])
            await client.ack(QUEUE, delivery.receipt_handle)
    assert sorted(received) == list(range(workload))
    assert received.index(0) <= 16


@pytest.mark.parametrize("elapsed,additional", [(0, False), (0.251, True)])
async def test_late_commit_is_recovered_on_window_miss_or_expiry(postgres, monkeypatch, elapsed, additional):
    db, _, worker = postgres
    _, client = await worker(limit=1)
    now = 0.0
    monkeypatch.setattr("src.infra.queue.pgmq_client.monotonic", lambda: now)
    async with db.transaction():
        await db.execute("""SELECT pgmq.send($1, '{"order": 0}'::jsonb)""", QUEUE)
        await db.execute("UPDATE pgmq.q_normalize_video SET vt=now() - interval '1 minute'")
        await client.enqueue(QUEUE, {"order": 1})
        [committed] = await client.consume(QUEUE)
        assert committed.payload["order"] == 1
        await client.ack(QUEUE, committed.receipt_handle)

    if additional:
        await client.enqueue(QUEUE, {"order": 2})
    now += elapsed
    [late] = await client.consume(QUEUE)
    assert late.payload["order"] == 0
    await client.ack(QUEUE, late.receipt_handle)
    if additional:
        [last] = await client.consume(QUEUE)
        assert last.payload["order"] == 2
        await client.ack(QUEUE, last.receipt_handle)
    assert not await client.consume(QUEUE)


async def test_locked_interrupted_delivery_does_not_block_other_slots(postgres):
    db, _, worker = postgres
    owner, victim = await worker(limit=2)
    _, survivor = await worker(limit=2)
    await victim.enqueue(QUEUE, {"part": 1})
    [interrupted] = await victim.consume(QUEUE)
    await victim.enqueue(QUEUE, {"part": 2})
    await owner.close()
    async with asyncio.timeout(3):
        async with db.transaction():
            await db.execute(
                "SELECT msg_id FROM pgmq.q_normalize_video WHERE msg_id=$1 FOR UPDATE",
                int(interrupted.receipt_handle),
            )
            [other] = await survivor.consume(QUEUE)
            assert other.payload == {"part": 2}
            await survivor.ack(QUEUE, other.receipt_handle)
            assert not await survivor.consume(QUEUE)
        [recovered] = await survivor.consume(QUEUE)
        assert recovered == replace(interrupted, handoff_count=1)
        await survivor.ack(QUEUE, recovered.receipt_handle)
    assert await db.fetchval("SELECT count(*) FROM pgmq.a_normalize_video") == 2


async def test_visible_receipt_with_existing_owner_is_never_assigned_twice(postgres):
    db, _, worker = postgres
    _, claimant = await worker()
    _, peer = await worker()
    await claimant.enqueue(QUEUE, {"part": 1})
    [first] = await claimant.consume(QUEUE)
    await db.fetchval(
        "SELECT (pgmq.set_vt($1::text, $2::bigint, 0)).msg_id", QUEUE, int(first.receipt_handle),
    )
    await peer.enqueue(QUEUE, {"part": 2})
    [other] = await peer.consume(QUEUE)
    assert other.payload == {"part": 2}
    await peer.ack(QUEUE, other.receipt_handle)
    assert not await peer.consume(QUEUE)
    await claimant.ack(QUEUE, first.receipt_handle)
    assert await db.fetchval("SELECT count(*) FROM pgmq.a_normalize_video") == 2


async def test_same_receipt_cannot_fill_multiple_slots_under_contention(postgres):
    db, _, worker = postgres
    owners = [await worker(limit=8, budget=16) for _ in range(8)]
    await owners[0][1].enqueue(QUEUE, {"part": 1})
    original = None
    async with asyncio.timeout(8):
        for attempt in range(1, 5):
            results = await asyncio.gather(*(client.consume(QUEUE) for _, client in owners))
            [index] = [i for i, deliveries in enumerate(results) if deliveries]
            [delivery] = results[index]
            original = original or delivery.receipt_handle
            assert delivery.receipt_handle == original and delivery.read_ct == attempt
            assert await db.fetchval("SELECT count(*) FROM pipeline_consumer_slot WHERE owner IS NOT NULL") == 1
            if attempt == 4:
                await owners[index][1].ack(QUEUE, original)
            else:
                await owners[index][1].retry(QUEUE, delivery, 0)
    assert await db.fetchval("SELECT count(*) FROM pgmq.a_normalize_video") == 1
    assert not await db.fetchval("SELECT count(*) FROM pipeline_consumer_slot WHERE owner IS NOT NULL")


async def test_only_retry_increments_delivery_count(postgres):
    _, _, worker = postgres
    _, client = await worker()
    await client.enqueue(QUEUE, {"test": "retry"})
    [first] = await client.consume(QUEUE)
    await client.retry(QUEUE, first, 0)
    [second] = await client.consume(QUEUE)
    assert second.receipt_handle == first.receipt_handle
    assert second.read_ct == first.read_ct + 1
    await client.ack(QUEUE, second.receipt_handle)
    assert not await client.consume(QUEUE)


async def test_inconsistent_limits_and_excess_workers_fail_closed(postgres):
    _, _, worker = postgres
    first, _ = await worker(budget=4)
    await worker(budget=4)
    with pytest.raises(WorkerCapacityError):
        await worker(budget=4)
    with pytest.raises(ValueError, match="Inconsistent"):
        await worker(limit=3)
    await first.close()
    await worker(budget=4)


async def test_reconfigure_after_crash_restores_invisible_message(postgres):
    _, _, worker = postgres
    session, client = await worker()
    await client.enqueue(QUEUE, {"test": "resize"})
    [first] = await client.consume(QUEUE)
    await session.close()
    _, replacement = await worker(limit=1)
    [next_delivery] = await replacement.consume(QUEUE)
    assert next_delivery == replace(first, handoff_count=1)
    await replacement.ack(QUEUE, next_delivery.receipt_handle)


async def test_resize_after_fleet_loss_recovers_all_slots_without_spending_retries(postgres):
    db, _, worker = postgres
    first_owner, first = await worker(limit=5)
    second_owner, second = await worker(limit=5)
    await first.enqueue(QUEUE, {"part": 0})
    [attempt] = await first.consume(QUEUE)
    await first.retry(QUEUE, attempt, 0)
    [retried] = await second.consume(QUEUE)
    assert retried.read_ct == 2
    held = [retried]
    for part in range(1, 5):
        await first.enqueue(QUEUE, {"part": part})
        [delivery] = await (first if part % 2 else second).consume(QUEUE)
        held.append(delivery)
    assert not await first.consume(QUEUE)
    await asyncio.gather(first_owner.close(), second_owner.close())

    _, replacement = await worker(limit=1)
    expected = {message.receipt_handle: message for message in held}
    async with asyncio.timeout(5):
        while expected:
            [delivery] = await replacement.consume(QUEUE)
            original = expected.pop(delivery.receipt_handle)
            assert delivery == replace(original, handoff_count=1)
            assert not await replacement.consume(QUEUE)
            await replacement.ack(QUEUE, delivery.receipt_handle)
    assert not await replacement.consume(QUEUE)
    assert await db.fetchval("SELECT count(*) FROM pgmq.a_normalize_video") == 5
    assert await db.fetchval("SELECT count(*) FROM pipeline_consumer_slot WHERE owner IS NULL") == 1


async def test_connection_storm_reserves_only_the_fleet_budget(postgres):
    db, _, worker = postgres
    attempts = asyncio.Semaphore(8)

    async def start():
        async with attempts:
            try:
                await worker(budget=8)
            except WorkerCapacityError:
                return False
            return True

    async with asyncio.timeout(30):
        admitted = await asyncio.gather(*(start() for _ in range(64)))
    assert sum(admitted) == 4
    assert await db.fetchval("""
        SELECT count(*) FROM pg_stat_activity
        WHERE datname = current_database() AND application_name = 'pipeline-owner'
    """) == 4


async def test_delayed_ack_from_another_worker_cannot_clear_active_slot(postgres):
    _, _, worker = postgres
    _, first = await worker()
    _, second = await worker()
    await first.enqueue(QUEUE, {"test": "owned"})
    [delivery] = await first.consume(QUEUE)
    with pytest.raises(RuntimeError, match="ownership"):
        await second.ack(QUEUE, delivery.receipt_handle)
    with pytest.raises(ConnectionError, match="session lost"):
        await second.consume(QUEUE)
    assert not await first.consume(QUEUE)
    await first.ack(QUEUE, delivery.receipt_handle)


async def test_transactional_batch_preserves_work_receipts_even_with_concurrent_senders(postgres):
    db, factory, _ = postgres
    publisher = TransactionalPGMQPublisher()

    async def publish_batch(offset):
        payloads = [{"work": offset + i} for i in range(32)]
        async with factory.begin() as session:
            ids = await publisher.send_batch(session, QUEUE, payloads)
        return dict(zip(ids, payloads, strict=True))

    async with factory() as session:
        await publisher.send_batch(session, QUEUE, [{"work": -1}])
        assert await session.scalar(text("SELECT count(*) FROM pgmq.q_normalize_video")) == 1
        await session.rollback()
    batches = await asyncio.gather(*(publish_batch(offset * 32) for offset in range(4)))
    expected = {key: payload["work"] for batch in batches for key, payload in batch.items()}
    actual = await db.fetch("SELECT msg_id, (message->>'work')::int FROM pgmq.q_normalize_video")
    assert len(actual) == 128
    assert dict(actual) == expected


async def test_worker_replaces_a_closed_pooled_connection(postgres):
    db, _, _ = postgres
    engine = build_worker_engine(POSTGRES_URL, pool_size=1)
    closed = asyncio.Event()
    try:
        async with engine.connect() as connection:
            raw = (await connection.get_raw_connection()).driver_connection
            pid = raw.get_server_pid()
            raw.add_termination_listener(lambda _: closed.set())
        assert await db.fetchval("SELECT pg_terminate_backend($1)", pid)
        await asyncio.wait_for(closed.wait(), 3)
        async with engine.connect() as connection:
            assert await connection.scalar(text("SELECT pg_backend_pid()")) != pid
    finally:
        await engine.dispose()


async def test_repeated_owner_loss_fails_stage_releases_slot_and_unblocks_next_video(postgres):
    db, factory, worker = postgres
    bad_video_id, good_video_id = await seed(factory, 2)
    repo = PipelineWorkRepository(factory)
    bad_run = await repo.start_pipeline_run(bad_video_id, "v1", trace_id=uuid4())
    good_run = await repo.start_pipeline_run(good_video_id, "v1", trace_id=uuid4())
    assert bad_run is not None and good_run is not None
    claimer = SqlAlchemyStageMessageClaimer(factory)
    norm_repo = NormalizationRepository(session_factory=factory, publisher=TransactionalPGMQPublisher())

    async def terminate_owner(owner: WorkerSession) -> None:
        async with owner.acquire() as connection:
            pid = connection.get_server_pid()
        assert await db.fetchval("SELECT pg_terminate_backend($1)", pid)
        await asyncio.wait_for(owner.lost.wait(), 2)

    for expected_handoff in range(3):
        owner, client = await worker(limit=1)
        [delivery] = await client.consume(QUEUE)
        assert delivery.receipt_handle == str(bad_run.normalization_message_id)
        assert delivery.read_ct == 1
        assert delivery.handoff_count == expected_handoff
        if expected_handoff == 0:
            from src.schemas.messages import parse_queue_message

            claim = await claimer.claim_for_execution(
                parse_queue_message(delivery.payload),
                int(delivery.receipt_handle),
            )
            assert claim.should_execute is True
        await terminate_owner(owner)

    executed_contexts = []
    _, survivor = await worker(limit=1)

    async def normalize_handler(context):
        async def run():
            executed_contexts.append((context.message.video_id, context.read_count, context.handoff_count))
            return StageHandlerResult("SUCCEEDED")

        return await execute_stage(
            context,
            max_delivery_attempts=3,
            max_interrupted_handoffs=2,
            execute=run,
            fail=norm_repo.fail,
        )

    consumer = PipelineWorkerConsumer(
        {MessageType.NORMALIZE_VIDEO: normalize_handler},
        stage_message_claimer=claimer,
    )

    assert await consumer.run_once(survivor, QUEUE) is True
    assert executed_contexts == []
    async with factory() as session:
        bad_video = await session.get(VideoModel, bad_video_id)
        bad_run_row = await session.get(PipelineRunModel, bad_run.id)
    assert bad_video is not None and bad_run_row is not None
    assert bad_video.status == "FAILED"
    assert bad_video.failed_stage == QUEUE
    assert bad_video.failure_code == INTERRUPTED_HANDOFF_LIMIT_EXCEEDED_CODE
    assert bad_run_row.status == "FAILED"
    assert bad_run_row.is_active is False
    assert bad_run_row.normalization_status == "FAILED"
    assert await db.fetchval("SELECT count(*) FROM pipeline_consumer_slot WHERE owner IS NOT NULL") == 0
    assert await db.fetchval("SELECT count(*) FROM pipeline_message_handoff") == 0


    assert await consumer.run_once(survivor, QUEUE) is True
    assert executed_contexts == [(good_video_id, 1, 0)]
    assert not await survivor.consume(QUEUE)
    assert await db.fetchval("SELECT count(*) FROM pgmq.q_normalize_video") == 0
    assert await db.fetchval("SELECT count(*) FROM pgmq.a_normalize_video") == 2
    assert await db.fetchval("SELECT count(*) FROM pipeline_message_handoff") == 0


async def test_queue_sampler_uses_general_db_pool_without_affecting_owner_session(postgres):
    _, factory, worker = postgres
    owner, client = await worker(limit=1)
    await client.enqueue(QUEUE, {"part": 1})
    await client.enqueue(QUEUE, {"part": 2})
    [claimed] = await client.consume(QUEUE)

    sample = await collect_queue_sample(factory, QUEUE)
    assert sample.queue_name == QUEUE
    assert sample.ready_count == 1
    assert sample.invisible_count == 1
    assert sample.oldest_message_age_seconds >= 0.0
    assert not owner.lost.is_set()

    with pytest.raises(TypeError, match="WorkerSession"):
        await collect_queue_sample(owner, QUEUE)
    assert not owner.lost.is_set()

    async def stop_after_one_cycle(_seconds: float) -> None:
        await asyncio.sleep(0)
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await run_queue_sampler(
            factory,
            "MISSING_QUEUE_TABLE",
            0.01,
            sleep=stop_after_one_cycle,
        )

    assert not owner.lost.is_set()
    await client.ack(QUEUE, claimed.receipt_handle)
    [second] = await client.consume(QUEUE)
    assert second.payload == {"part": 2}
    await client.ack(QUEUE, second.receipt_handle)
    assert not owner.lost.is_set()

async def test_graceful_release_preserves_read_ct_without_counting_abnormal_handoff(postgres):
    db, _, worker = postgres
    owner1, client1 = await worker(limit=1)
    await client1.enqueue(QUEUE, {"part": "graceful"})
    [first] = await client1.consume(QUEUE)
    assert first.read_ct == 1 and first.handoff_count == 0
    assert await owner1.release_owned() == 1
    await owner1.close()

    owner2, client2 = await worker(limit=1)
    [second] = await client2.consume(QUEUE)
    assert second == first
    assert await db.fetchval("SELECT count(*) FROM pipeline_message_handoff") == 0

    async with owner2.acquire() as connection:
        pid = connection.get_server_pid()
    assert await db.fetchval("SELECT pg_terminate_backend($1)", pid)
    await asyncio.wait_for(owner2.lost.wait(), 2)

    _, client3 = await worker(limit=1)
    [after_crash] = await client3.consume(QUEUE)
    assert after_crash == replace(first, handoff_count=1)
    await client3.ack(QUEUE, after_crash.receipt_handle)
    assert await db.fetchval("SELECT count(*) FROM pipeline_message_handoff") == 0


async def test_concurrent_reclaim_of_interrupted_delivery_increments_handoff_once(postgres):
    db, _, worker = postgres
    victim_owner, victim = await worker(limit=1, budget=12)
    peers = [await worker(limit=1, budget=12) for _ in range(4)]
    await victim.enqueue(QUEUE, {"race": True})
    [original] = await victim.consume(QUEUE)
    await victim_owner.close()

    results = await asyncio.gather(*(client.consume(QUEUE) for _, client in peers))
    winners = [(client, msgs[0]) for (_, client), msgs in zip(peers, results, strict=True) if msgs]
    assert len(winners) == 1
    winner_client, handoff = winners[0]
    assert handoff == replace(original, handoff_count=1)
    assert await db.fetchval(
        "SELECT handoff_count FROM pipeline_message_handoff WHERE queue_name = $1 AND message_id = $2",
        QUEUE,
        int(original.receipt_handle),
    ) == 1
    await winner_client.ack(QUEUE, handoff.receipt_handle)
    assert await db.fetchval("SELECT count(*) FROM pipeline_message_handoff") == 0


async def test_retry_preserves_handoff_count_without_propagating_to_other_receipts(postgres):
    db, _, worker = postgres
    victim_owner, victim = await worker(limit=1)
    _, survivor = await worker(limit=1)
    await victim.enqueue(QUEUE, {"part": 1})
    await victim.enqueue(QUEUE, {"part": 2})
    [first] = await victim.consume(QUEUE)
    await victim_owner.close()

    [reclaimed] = await survivor.consume(QUEUE)
    assert reclaimed == replace(first, handoff_count=1)
    await survivor.retry(QUEUE, reclaimed, 0)
    await db.execute(
        "UPDATE pgmq.q_normalize_video SET vt = now() - interval '1 minute' WHERE msg_id != $1",
        int(first.receipt_handle),
    )

    [second] = await survivor.consume(QUEUE)
    assert second.receipt_handle != first.receipt_handle
    assert second.read_ct == 1
    assert second.handoff_count == 0
    await survivor.ack(QUEUE, second.receipt_handle)

    [retried] = await survivor.consume(QUEUE)
    assert retried.receipt_handle == first.receipt_handle
    assert retried.read_ct == 2
    assert retried.handoff_count == 1
    await survivor.ack(QUEUE, retried.receipt_handle)
    assert await db.fetchval("SELECT count(*) FROM pipeline_message_handoff") == 0


async def test_non_object_jsonb_is_quarantined_while_valid_messages_continue_on_same_session(postgres):
    db, _, worker = postgres
    owner, client = await worker(limit=1)
    await db.execute("SELECT pgmq.send($1, '\"scalar\"'::jsonb)", QUEUE)
    await db.execute("SELECT pgmq.send($1, '[1, 2]'::jsonb)", QUEUE)
    await db.execute("SELECT pgmq.send($1, '[[\"k\", 1]]'::jsonb)", QUEUE)
    await client.enqueue(QUEUE, {"ok": 1})
    await db.execute("SELECT pgmq.send($1, '123'::jsonb)", QUEUE)
    await db.execute("SELECT pgmq.send($1, 'null'::jsonb)", QUEUE)
    await client.enqueue(QUEUE, {"ok": 2})

    received = []
    for _ in range(2):
        [valid] = await client.consume(QUEUE)
        assert not owner.lost.is_set()
        received.append(valid.payload)
        await client.ack(QUEUE, valid.receipt_handle)

    assert sorted(received, key=lambda item: item["ok"]) == [{"ok": 1}, {"ok": 2}]
    assert not await client.consume(QUEUE)
    assert not owner.lost.is_set()
    assert await db.fetchval("SELECT count(*) FROM pgmq.q_normalize_video") == 0
    assert await db.fetchval("SELECT count(*) FROM pgmq.a_normalize_video") == 7
    assert await db.fetchval("SELECT count(*) FROM pipeline_consumer_slot WHERE owner IS NOT NULL") == 0
    assert await db.fetchval("SELECT count(*) FROM pipeline_message_handoff") == 0


@pytest.mark.parametrize("lose_owner", [False, True])
async def test_signal_drains_running_delivery_before_releasing_postgres_slot(
    postgres, monkeypatch, lose_owner,
):
    db, factory, worker = postgres
    [video_id, next_video_id] = await seed(factory, 2)
    repo = PipelineWorkRepository(factory)
    for key in (video_id, next_video_id):
        await repo.start_pipeline_run(key, "v1", trace_id=uuid4())

    owner, broker = await worker(limit=1)
    _, peer = await worker(limit=1)
    loop = asyncio.get_running_loop()
    reading = asyncio.Event()
    finish = Event()
    events = []

    def capture_signals(stop_event, graceful):
        events.extend((stop_event, graceful))
        return []

    def blocking_provider():
        loop.call_soon_threadsafe(reading.set)
        assert finish.wait(8)

    async def handle(context):
        assert context.message.video_id == video_id
        await asyncio.to_thread(blocking_provider)
        return StageHandlerResult("SUCCEEDED")

    monkeypatch.setattr("src.bootstrap._install_shutdown_signals", capture_signals)
    settings = Settings.model_construct(worker_queues=[MessageType.NORMALIZE_VIDEO], normalization_concurrency=1)
    consumer = PipelineWorkerConsumer({MessageType.NORMALIZE_VIDEO: handle})
    serving = asyncio.create_task(_serve(settings, consumer, broker, owner, factory))
    try:
        async with asyncio.timeout(5):
            await reading.wait()
            for event in events:
                event.set()
            assert not await peer.consume(QUEUE)
            assert await db.fetchval("SELECT owner FROM pipeline_consumer_slot") == owner.owner
            if lose_owner:
                async with owner.acquire() as connection:
                    pid = connection.get_server_pid()
                assert await db.fetchval("SELECT pg_terminate_backend($1)", pid)
                with pytest.raises(ConnectionError, match="session lost"):
                    await serving
                [interrupted] = await peer.consume(QUEUE)
                assert interrupted.payload["video_id"] == str(video_id)
                assert interrupted.read_ct == 1 and interrupted.handoff_count == 1
                await peer.ack(QUEUE, interrupted.receipt_handle)
                return
            finish.set()
            await serving
            [next_message] = await peer.consume(QUEUE)
            assert next_message.payload["video_id"] == str(next_video_id)
            assert next_message.read_ct == 1 and next_message.handoff_count == 0
            assert await db.fetchval("SELECT count(*) FROM pgmq.a_normalize_video") == 1
            await peer.ack(QUEUE, next_message.receipt_handle)
    finally:
        finish.set()
        if not serving.done():
            serving.cancel()
            await asyncio.gather(serving, return_exceptions=True)


async def test_stt_checkpoint_survives_repository_recreation_and_rejects_stale_receipt(postgres):
    _, factory, _ = postgres
    [video_id] = await seed(factory, 1)
    run_id, part_id = uuid4(), uuid4()
    message = TranscribePartMessage(
        message_type=MessageType.TRANSCRIBE_PART, payload_version="v1", issued_at=datetime.now(UTC),
        trace_id=uuid4(), attempt=1, video_id=video_id, pipeline_run_id=run_id, audio_part_id=part_id,
        part_index=0, stt_model_version="chirp_3",
    )
    async with factory.begin() as session:
        session.add(PipelineRunModel(
            id=run_id, video_id=video_id, pipeline_version="v1", is_active=True, status="RUNNING",
        ))
        await session.flush()
        session.add(PipelineAudioPartModel(
            audio_part_id=part_id, pipeline_run_id=run_id, part_index=0, start_ms=0, end_ms=1000,
            audio_gcs_path="audio.flac", stt_model_version="chirp_3", status="RUNNING", message_id=41,
        ))

    repo = TranscriptionRepository(session_factory=factory, publisher=TransactionalPGMQPublisher())
    name = "projects/test/locations/us/operations/accepted"
    await repo.save_stt_operation(message, message_id=41, expected=None, operation_name=name)
    resumed = TranscriptionRepository(session_factory=factory, publisher=TransactionalPGMQPublisher())
    with pytest.raises(RuntimeError, match="operation changed"):
        await resumed.save_stt_operation(message, message_id=99, expected=name, operation_name=None)
    part = await resumed.load_input(message, message_id=41)
    assert part is not None and part.stt_operation_name == name
