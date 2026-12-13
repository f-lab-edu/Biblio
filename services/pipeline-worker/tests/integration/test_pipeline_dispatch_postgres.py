import asyncio
import json
import os
from datetime import UTC, datetime
from uuid import UUID

import asyncpg
import pytest
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.infra.db.models import (
    Base,
    PipelineAudioPartModel,
    PipelineChunkWorkModel,
    PipelineEmbeddingBatchModel,
    PipelineRunModel,
    VideoModel,
)
from src.infra.db.pipeline_dispatch_unit_of_work import (
    SqlAlchemyPipelineDispatchTransaction,
    SqlAlchemyPipelineDispatchUnitOfWork,
)
from src.infra.db.transcription_repository import (
    DeferredTranscriptAssemblyBoundary,
    TranscriptionRepository,
)
from src.infra.queue.consumer import PipelineWorkerConsumer
from src.infra.queue.pgmq_client import PGMQBrokerClient
from src.infra.queue.transactional_pgmq import TransactionalPGMQPublisher
from src.schemas.messages import MessageType, TranscribePartMessage
from src.services.pipeline_work_scheduler import PipelineWorkScheduler
from src.services.transcription_artifact import TranscriptionArtifact


POSTGRES_URL = os.getenv("PIPELINE_TEST_POSTGRES_URL")
pytestmark = pytest.mark.skipif(
    POSTGRES_URL is None,
    reason="PIPELINE_TEST_POSTGRES_URL is required",
)

VIDEO_ID = UUID("00000000-0000-0000-0000-000000000011")
RUN_ID = UUID("10000000-0000-0000-0000-000000000011")
PART_ONE_ID = UUID("20000000-0000-0000-0000-000000000011")
PART_TWO_ID = UUID("20000000-0000-0000-0000-000000000012")
TRACE_ID = UUID("30000000-0000-0000-0000-000000000011")


class _SlowPublisher:
    def __init__(self) -> None:
        self.message_count = 0

    async def send(self, session, queue_name, payload) -> int:
        del session, queue_name, payload
        self.message_count += 1
        await asyncio.sleep(0.1)
        return self.message_count


class _RecordingPublisher:
    def __init__(self) -> None:
        self.message_count = 0

    async def send(self, session, queue_name, payload) -> int:
        del session, queue_name, payload
        self.message_count += 1
        return self.message_count


async def _wait_for_lock_waiter(session, lock_type):
    waiting = text("""
        SELECT EXISTS (
            SELECT FROM pg_locks
            WHERE locktype = :lock_type AND NOT granted
              AND pg_backend_pid() = ANY(pg_blocking_pids(pid))
        )
    """)
    async with asyncio.timeout(5):
        while not await session.scalar(waiting, {"lock_type": lock_type}):
            await asyncio.sleep(0.005)


async def _finish_first_part(repository):
    message = TranscribePartMessage(
        message_type="TRANSCRIBE_PART",
        payload_version="v1",
        trace_id=TRACE_ID,
        attempt=1,
        pipeline_run_id=RUN_ID,
        video_id=VIDEO_ID,
        audio_part_id=PART_ONE_ID,
        part_index=0,
        stt_model_version="chirp_2",
        issued_at=datetime.now(UTC),
    )
    return await repository.complete(
        message,
        message_id=10,
        result_ref="part-000.json",
        artifact=TranscriptionArtifact(
            pipeline_run_id=RUN_ID,
            audio_part_id=PART_ONE_ID,
            part_index=0,
            start_ms=0,
            end_ms=1000,
            stt_model_version="chirp_2",
            segments=(),
            words=(),
        ),
    )


async def _seed_refill(factory, publisher):
    await _seed_transcription_work(factory, part_ids=(PART_ONE_ID, PART_TWO_ID))
    async with factory.begin() as session:
        first = await session.get(PipelineAudioPartModel, PART_ONE_ID)
        first.status = "RUNNING"
        first.message_id = 10
    scheduler = PipelineWorkScheduler(
        SqlAlchemyPipelineDispatchUnitOfWork(factory, publisher)
    )
    repository = TranscriptionRepository(
        session_factory=factory,
        publisher=publisher,
        scheduler=scheduler,
        stt_capacity=2,
        assembly_boundary=DeferredTranscriptAssemblyBoundary(),
    )
    return scheduler, repository


async def _race_completion_and_dispatch(factory, publisher):
    scheduler, repository = await _seed_refill(factory, publisher)
    async with asyncio.TaskGroup() as group:
        async with factory.begin() as session:
            transaction = SqlAlchemyPipelineDispatchTransaction(
                session=session, publisher=publisher,
            )
            await transaction.acquire_stage_lock("TRANSCRIBE_PART")
            completion = group.create_task(_finish_first_part(repository))
            await _wait_for_lock_waiter(session, "advisory")
            dispatched = await scheduler.dispatch_in_transaction(
                transaction, "TRANSCRIBE_PART", 2, trace_id=TRACE_ID,
            )
    assert completion.result().accepted
    assert dispatched == 1


@pytest.mark.asyncio
async def test_transcription_completion_and_dispatch_do_not_deadlock() -> None:
    assert POSTGRES_URL is not None
    assert make_url(POSTGRES_URL).database == "biblio_pipeline_test"
    engine = create_async_engine(POSTGRES_URL)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        publisher = _RecordingPublisher()
        await _race_completion_and_dispatch(factory, publisher)
        async with factory() as session:
            parts = (await session.scalars(
                select(PipelineAudioPartModel).order_by(PipelineAudioPartModel.part_index)
            )).all()
        assert [part.status for part in parts] == ["COMPLETED", "DISPATCHED"]
        assert parts[0].result_ref == "part-000.json"
        assert parts[1].message_id == publisher.message_count == 1
    finally:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.drop_all)
        await engine.dispose()


@pytest.mark.asyncio
async def test_recovered_embedding_batch_locks_video_before_run() -> None:
    assert POSTGRES_URL is not None
    assert make_url(POSTGRES_URL).database == "biblio_pipeline_test"
    engine = create_async_engine(POSTGRES_URL)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        await _seed_transcription_work(factory, part_ids=())
        await _seed_ready_embedding_batch(factory)
        publisher = _RecordingPublisher()
        scheduler = PipelineWorkScheduler(
            SqlAlchemyPipelineDispatchUnitOfWork(factory, publisher)
        )
        async with asyncio.TaskGroup() as group:
            async with factory.begin() as session:
                await session.get(VideoModel, VIDEO_ID, with_for_update=True)
                dispatch = group.create_task(
                    scheduler.dispatch_ready_work("EMBED_BATCH", 1, trace_id=TRACE_ID)
                )
                await _wait_for_lock_waiter(session, "transactionid")
                await session.get(PipelineRunModel, RUN_ID, with_for_update=True)
        assert dispatch.result() == publisher.message_count == 1
    finally:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.drop_all)
        await engine.dispose()


async def _seed_ready_embedding_batch(factory):
    batch_id = UUID("50000000-0000-0000-0000-000000000001")
    work_id = UUID("60000000-0000-0000-0000-000000000001")
    async with factory.begin() as session:
        session.add(PipelineEmbeddingBatchModel(
            batch_id=batch_id,
            chunk_work_ids=[str(work_id)],
            status="READY",
            embedding_model_version="v1",
            index_name="test-index",
        ))
        await session.flush()
        session.add(PipelineChunkWorkModel(
            chunk_work_id=work_id,
            pipeline_run_id=RUN_ID,
            chunk_index=0,
            text="text",
            start_ms=0,
            end_ms=1000,
            chunking_version="v1",
            stt_model_version="chirp_3",
            enrichment_status="COMPLETED",
            embedding_status="READY",
            embedding_batch_id=batch_id,
            embedding_model_version="v1",
            index_name="test-index",
        ))


@pytest.mark.asyncio
async def test_busy_video_remains_ready_until_the_next_dispatch() -> None:
    assert POSTGRES_URL is not None
    assert make_url(POSTGRES_URL).database == "biblio_pipeline_test"
    engine = create_async_engine(POSTGRES_URL)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        await _seed_transcription_work(factory, part_ids=(PART_ONE_ID,))
        publisher = _RecordingPublisher()
        scheduler = PipelineWorkScheduler(
            SqlAlchemyPipelineDispatchUnitOfWork(factory, publisher)
        )
        async with factory.begin() as session:
            await session.get(VideoModel, VIDEO_ID, with_for_update=True)
            async with asyncio.timeout(3):
                assert await scheduler.dispatch_ready_work(
                    "TRANSCRIBE_PART", 1, trace_id=TRACE_ID,
                ) == 0
            part = await session.get(PipelineAudioPartModel, PART_ONE_ID)
            assert part.status == "READY" and part.message_id is None
        assert await scheduler.dispatch_ready_work(
            "TRANSCRIBE_PART", 1, trace_id=TRACE_ID,
        ) == 1
        assert publisher.message_count == 1
    finally:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.drop_all)
        await engine.dispose()


@pytest.mark.asyncio
async def test_advisory_lock_keeps_concurrent_dispatch_within_capacity() -> None:
    assert POSTGRES_URL is not None
    assert make_url(POSTGRES_URL).database == "biblio_pipeline_test"
    engine = create_async_engine(POSTGRES_URL)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        session_factory = async_sessionmaker(engine, expire_on_commit=False)
        async with session_factory() as session:
            async with session.begin():
                session.add(
                    VideoModel(
                        id=VIDEO_ID,
                        user_id=UUID("40000000-0000-0000-0000-000000000011"),
                        title="postgres concurrency",
                        category="test",
                        input_type="FILE",
                        status="PROCESSING",
                    )
                )
                await session.flush()
                session.add(
                    PipelineRunModel(
                        id=RUN_ID,
                        video_id=VIDEO_ID,
                        pipeline_version="pipeline-v1",
                        normalization_status="COMPLETED",
                        normalization_completed=True,
                    )
                )
                await session.flush()
                session.add_all(
                    [
                        _part(PART_ONE_ID, part_index=0),
                        _part(PART_TWO_ID, part_index=1),
                    ]
                )

        publisher = _SlowPublisher()
        scheduler = PipelineWorkScheduler(
            SqlAlchemyPipelineDispatchUnitOfWork(session_factory, publisher)
        )

        results = await asyncio.gather(
            scheduler.dispatch_ready_work(
                "TRANSCRIBE_PART",
                capacity=1,
                trace_id=TRACE_ID,
            ),
            scheduler.dispatch_ready_work(
                "TRANSCRIBE_PART",
                capacity=1,
                trace_id=TRACE_ID,
            ),
        )

        async with session_factory() as session:
            statuses = list(
                await session.scalars(
                    select(PipelineAudioPartModel.status).order_by(
                        PipelineAudioPartModel.part_index
                    )
                )
            )

        assert sum(results) == 1
        assert publisher.message_count == 1
        assert statuses == ["DISPATCHED", "READY"]
    finally:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.drop_all)
        await engine.dispose()


@pytest.mark.asyncio
async def test_deletion_commit_prevents_waiting_dispatch_from_publishing() -> None:
    assert POSTGRES_URL is not None
    assert make_url(POSTGRES_URL).database == "biblio_pipeline_test"
    engine = create_async_engine(POSTGRES_URL)
    deletion_locked = asyncio.Event()
    allow_deletion_commit = asyncio.Event()
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        session_factory = async_sessionmaker(engine, expire_on_commit=False)
        await _seed_transcription_work(session_factory, part_ids=(PART_ONE_ID,))
        deletion_task = asyncio.create_task(
            _mark_video_deleting(
                session_factory,
                deletion_locked=deletion_locked,
                allow_commit=allow_deletion_commit,
            )
        )
        await deletion_locked.wait()

        publisher = _RecordingPublisher()
        scheduler = PipelineWorkScheduler(
            SqlAlchemyPipelineDispatchUnitOfWork(session_factory, publisher)
        )
        dispatch_task = asyncio.create_task(
            scheduler.dispatch_ready_work(
                "TRANSCRIBE_PART",
                capacity=1,
                trace_id=TRACE_ID,
            )
        )
        await asyncio.sleep(0.05)
        allow_deletion_commit.set()

        await deletion_task
        dispatched_count = await dispatch_task

        async with session_factory() as session:
            part_status = await session.scalar(
                select(PipelineAudioPartModel.status).where(
                    PipelineAudioPartModel.audio_part_id == PART_ONE_ID
                )
            )

        assert dispatched_count == 0
        assert publisher.message_count == 0
        assert part_status == "READY"
    finally:
        allow_deletion_commit.set()
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.drop_all)
        await engine.dispose()


def _part(part_id: UUID, *, part_index: int) -> PipelineAudioPartModel:
    return PipelineAudioPartModel(
        audio_part_id=part_id,
        pipeline_run_id=RUN_ID,
        part_index=part_index,
        start_ms=part_index * 1_000,
        end_ms=(part_index + 1) * 1_000,
        audio_gcs_path=f"audio/{part_id}.flac",
        stt_model_version="chirp_2",
        status="READY",
        ready_at=datetime(2026, 8, 21, tzinfo=UTC),
    )


async def _seed_transcription_work(
    session_factory,
    *,
    part_ids: tuple[UUID, ...],
) -> None:
    async with session_factory() as session:
        async with session.begin():
            session.add(
                VideoModel(
                    id=VIDEO_ID,
                    user_id=UUID("40000000-0000-0000-0000-000000000011"),
                    title="postgres deletion race",
                    category="test",
                    input_type="FILE",
                    status="PROCESSING",
                )
            )
            await session.flush()
            session.add(
                PipelineRunModel(
                    id=RUN_ID,
                    video_id=VIDEO_ID,
                    pipeline_version="pipeline-v1",
                    normalization_status="COMPLETED",
                    normalization_completed=True,
                )
            )
            await session.flush()
            session.add_all(
                [_part(part_id, part_index=index) for index, part_id in enumerate(part_ids)]
            )


async def _mark_video_deleting(
    session_factory,
    *,
    deletion_locked: asyncio.Event,
    allow_commit: asyncio.Event,
) -> None:
    async with session_factory() as session:
        async with session.begin():
            video = await session.get(VideoModel, VIDEO_ID, with_for_update=True)
            assert video is not None
            video.status = "DELETING"
            await session.flush()
            deletion_locked.set()
            await allow_commit.wait()


@pytest.mark.asyncio
async def test_pgmq_send_rolls_back_with_database_transaction() -> None:
    assert POSTGRES_URL is not None
    assert make_url(POSTGRES_URL).database == "biblio_pipeline_test"
    engine = create_async_engine(POSTGRES_URL)
    queue_name = "pipeline_dispatch_tx_test"
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with session_factory() as session:
            async with session.begin():
                await session.execute(
                    text("SELECT pgmq.drop_queue(:queue_name)"),
                    {"queue_name": queue_name},
                )
                await session.execute(
                    text("SELECT pgmq.create(:queue_name)"),
                    {"queue_name": queue_name},
                )

        publisher = TransactionalPGMQPublisher()
        with pytest.raises(RuntimeError, match="force rollback"):
            async with session_factory() as session:
                async with session.begin():
                    await publisher.send(
                        session,
                        queue_name,
                        {"message_type": "NORMALIZE_VIDEO"},
                    )
                    raise RuntimeError("force rollback")

        async with session_factory() as session:
            queue_length = await session.scalar(
                text("SELECT queue_length FROM pgmq.metrics(:queue_name)"),
                {"queue_name": queue_name},
            )
        assert queue_length == 0
    finally:
        async with session_factory() as session:
            async with session.begin():
                await session.execute(
                    text("SELECT pgmq.drop_queue(:queue_name)"),
                    {"queue_name": queue_name},
                )
        await engine.dispose()


@pytest.mark.asyncio
async def test_unacked_pgmq_message_is_redelivered_with_same_id() -> None:
    assert POSTGRES_URL is not None
    assert make_url(POSTGRES_URL).database == "biblio_pipeline_test"
    engine = create_async_engine(POSTGRES_URL)
    queue_name = "pipeline_redelivery_test"
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with session_factory() as session:
            async with session.begin():
                await session.execute(
                    text("SELECT pgmq.drop_queue(:queue_name)"),
                    {"queue_name": queue_name},
                )
                await session.execute(
                    text("SELECT pgmq.create(:queue_name)"),
                    {"queue_name": queue_name},
                )
                message_id = await TransactionalPGMQPublisher().send(
                    session,
                    queue_name,
                    {"message_type": "NORMALIZE_VIDEO"},
                )

        first_delivery = await _read_pgmq_message(session_factory, queue_name)
        second_delivery = await _read_pgmq_message(session_factory, queue_name)

        assert first_delivery is not None
        assert second_delivery is not None
        assert first_delivery.msg_id == message_id
        assert second_delivery.msg_id == message_id
        assert second_delivery.read_ct == first_delivery.read_ct + 1
    finally:
        async with session_factory() as session:
            async with session.begin():
                await session.execute(
                    text("SELECT pgmq.drop_queue(:queue_name)"),
                    {"queue_name": queue_name},
                )
        await engine.dispose()


async def _read_pgmq_message(session_factory, queue_name: str):
    async with session_factory() as session:
        async with session.begin():
            result = await session.execute(
                text("SELECT * FROM pgmq.read(:queue_name, 0, 1)"),
                {"queue_name": queue_name},
            )
            return result.first()


class _RollbackAfterPublish:
    queue = "pipeline_atomic_transcription_test"

    async def send(self, session, queue_name, payload) -> int:
        assert queue_name == "TRANSCRIBE_PART"
        await TransactionalPGMQPublisher().send(session, self.queue, payload)
        raise RuntimeError("rollback after send")


@pytest.mark.asyncio
async def test_failed_refill_rolls_back_both_completion_and_real_message() -> None:
    assert POSTGRES_URL is not None
    assert make_url(POSTGRES_URL).database == "biblio_pipeline_test"
    engine = create_async_engine(POSTGRES_URL)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    publisher = _RollbackAfterPublish()
    params = {"queue": publisher.queue}
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
            await connection.execute(text("SELECT pgmq.create(:queue)"), params)
        _, repository = await _seed_refill(factory, publisher)
        with pytest.raises(RuntimeError, match="rollback after send"):
            await _finish_first_part(repository)
        async with factory() as session:
            first = await session.get(PipelineAudioPartModel, PART_ONE_ID)
            second = await session.get(PipelineAudioPartModel, PART_TWO_ID)
            assert first.status == "RUNNING" and first.result_ref is None
            assert second.status == "READY" and second.message_id is None
            length = await session.scalar(
                text("SELECT queue_length FROM pgmq.metrics(:queue)"), params
            )
            assert length == 0
    finally:
        async with engine.begin() as connection:
            await connection.execute(text("SELECT pgmq.drop_queue(:queue)"), params)
            await connection.run_sync(Base.metadata.drop_all)
        await engine.dispose()


@pytest.mark.asyncio
async def test_transient_failure_shortens_vt_without_replacing_message() -> None:
    assert POSTGRES_URL is not None
    assert make_url(POSTGRES_URL).database == "biblio_pipeline_test"
    queue = "pipeline_retry_vt_test"
    attempts = []
    envelope = dict(
        message_type="NORMALIZE_VIDEO",
        payload_version="v1",
        trace_id=str(TRACE_ID),
        video_id=str(VIDEO_ID),
        pipeline_run_id=str(RUN_ID),
        issued_at=datetime.now(UTC).isoformat(),
        pipeline_version="v1",
        attempt=1,
    )

    def fail_twice(context):
        attempts.append((context.message_id, context.read_count))
        if context.read_count <= 2:
            raise TimeoutError("media command timed out")

    consumer = PipelineWorkerConsumer({MessageType.NORMALIZE_VIDEO: fail_twice})
    dsn = POSTGRES_URL.replace("postgresql+asyncpg://", "postgresql://", 1)
    async with asyncpg.create_pool(dsn, min_size=1, max_size=2) as pool:
        broker = PGMQBrokerClient(pool, {queue: 7200})
        await pool.execute("SELECT pgmq.create($1)", queue)
        try:
            msg_id = await pool.fetchval(
                "SELECT pgmq.send($1, $2::jsonb)", queue, json.dumps(envelope)
            )
            for delay in (1, 2):
                with pytest.raises(TimeoutError, match="media command timed out"):
                    await consumer.run_once(broker, queue)
                remaining = await pool.fetchval(
                    "SELECT extract(epoch FROM vt - clock_timestamp()) "
                    "FROM pgmq.q_pipeline_retry_vt_test WHERE msg_id = $1", msg_id
                )
                assert float(remaining) == pytest.approx(delay, abs=0.3)
                assert not await consumer.run_once(broker, queue)
                await asyncio.sleep(delay)
            assert await consumer.run_once(broker, queue)
            assert attempts == [(msg_id, 1), (msg_id, 2), (msg_id, 3)]
            assert await pool.fetchval("SELECT queue_length FROM pgmq.metrics($1)", queue) == 0
        finally:
            await pool.execute("SELECT pgmq.drop_queue($1)", queue)
