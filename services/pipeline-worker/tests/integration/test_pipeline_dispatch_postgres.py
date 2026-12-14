"""Use only a disposable, empty PostgreSQL database with PGMQ installed."""
import asyncio
import os
from contextlib import AsyncExitStack
from uuid import uuid4

import asyncpg
import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.bootstrap import build_worker_engine
from src.infra.db.models import Base, PipelineRunModel, VideoModel
from src.infra.db.pipeline_work_repository import PipelineWorkRepository
from src.infra.queue.pgmq_client import PGMQBrokerClient
from src.infra.queue.transactional_pgmq import TransactionalPGMQPublisher
from src.infra.queue.worker_session import WorkerCapacityError, WorkerSession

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
    if await db.fetchval("""SELECT to_regclass('video') IS NOT NULL
            OR to_regclass('pipeline_consumer_slot') IS NOT NULL
            OR to_regclass('pgmq.q_normalize_video') IS NOT NULL"""):
        await db.close()
        pytest.fail("Test database must be empty")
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
    assert handoff == original
    await waiting.ack(QUEUE, handoff.receipt_handle)
    assert await db.fetchval("SELECT count(*) FROM pgmq.a_normalize_video") == 1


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
    recovered = {}
    async with asyncio.timeout(3):
        while len(recovered) < len(held):
            results = await asyncio.gather(first.consume(QUEUE), second.consume(QUEUE))
            for client, deliveries in zip((first, second), results, strict=True):
                for message in deliveries:
                    assert message in held and message.receipt_handle not in recovered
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
        assert recovered == interrupted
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
    assert next_delivery == first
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
            assert delivery == original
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
