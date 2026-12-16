from datetime import UTC, datetime
from uuid import UUID

import pytest

from src.infra.db.models import (
    PipelineAudioPartModel,
    PipelineChunkWorkModel,
    PipelineEmbeddingBatchModel,
    PipelineRunModel,
    VideoModel,
)
from src.infra.db.pipeline_work_repository import PipelineWorkRepository
from src.infra.db.stage_message_guard import SqlAlchemyStageMessageClaimer
from src.infra.queue.consumer import PipelineWorkerConsumer, StageHandlerResult
from src.infra.queue.inmemory_broker import InMemoryBrokerClient
from src.schemas.messages import (
    EmbedBatchMessage,
    EnrichChunkMessage,
    MessageType,
    NormalizeVideoMessage,
    TranscribePartMessage,
)


VIDEO_ID = UUID("00000000-0000-0000-0000-000000000001")
VIDEO_B = UUID("00000000-0000-0000-0000-000000000002")
RUN_ID = UUID("10000000-0000-0000-0000-000000000001")
RUN_B = UUID("10000000-0000-0000-0000-000000000002")
PART_ID = UUID("20000000-0000-0000-0000-000000000001")
BATCH_ID = UUID("50000000-0000-0000-0000-000000000001")
CHUNK_ID = UUID("60000000-0000-0000-0000-000000000001")
CHUNK_B = UUID("60000000-0000-0000-0000-000000000002")
TRACE_ID = UUID("30000000-0000-0000-0000-000000000001")


def _video(*, status: str = "PROCESSING") -> VideoModel:
    return VideoModel(
        id=VIDEO_ID,
        user_id=UUID("40000000-0000-0000-0000-000000000001"),
        title="guard test",
        category="test",
        input_type="FILE",
        status=status,
    )


def _run(
    *,
    status: str = "DISPATCHED",
    message_id: int = 10,
    is_active: bool = True,
) -> PipelineRunModel:
    return PipelineRunModel(
        id=RUN_ID,
        video_id=VIDEO_ID,
        pipeline_version="pipeline-v1",
        is_active=is_active,
        status="RUNNING" if is_active else "SUPERSEDED",
        normalization_status=status,
        normalization_message_id=message_id,
    )


def _normalize_message() -> NormalizeVideoMessage:
    return NormalizeVideoMessage(
        message_type=MessageType.NORMALIZE_VIDEO,
        payload_version="v1",
        trace_id=TRACE_ID,
        attempt=1,
        pipeline_run_id=RUN_ID,
        video_id=VIDEO_ID,
        pipeline_version="pipeline-v1",
        issued_at=datetime(2026, 8, 21, tzinfo=UTC),
    )


def _transcribe_message() -> TranscribePartMessage:
    return TranscribePartMessage(
        message_type=MessageType.TRANSCRIBE_PART,
        payload_version="v1",
        trace_id=TRACE_ID,
        attempt=1,
        pipeline_run_id=RUN_ID,
        video_id=VIDEO_ID,
        audio_part_id=PART_ID,
        part_index=0,
        stt_model_version="chirp_2",
        issued_at=datetime(2026, 8, 21, tzinfo=UTC),
    )


def _embed_message() -> EmbedBatchMessage:
    return EmbedBatchMessage(
        message_type=MessageType.EMBED_BATCH,
        payload_version="v1",
        trace_id=TRACE_ID,
        attempt=1,
        batch_id=BATCH_ID,
        embedding_model_version="v001",
        index_name="video-chunks",
        issued_at=datetime(2026, 8, 21, tzinfo=UTC),
    )


class TestNormalizeMessageInspection:
    @pytest.mark.asyncio
    async def test_accepts_current_dispatched_message(self, session_factory) -> None:
        async with session_factory() as session:
            async with session.begin():
                session.add_all([_video(), _run()])

        decision = await SqlAlchemyStageMessageClaimer(
            session_factory
        ).claim_for_execution(_normalize_message(), message_id=10)

        assert decision.should_execute is True
        assert decision.reason == "executable"
        async with session_factory() as session:
            run = await session.get(PipelineRunModel, RUN_ID)
        assert run is not None
        assert run.normalization_status == "RUNNING"
        assert run.normalization_started_at is not None

    @pytest.mark.asyncio
    async def test_rejects_message_when_db_has_newer_message_id(
        self,
        session_factory,
    ) -> None:
        async with session_factory() as session:
            async with session.begin():
                session.add_all([_video(), _run(message_id=11)])

        decision = await SqlAlchemyStageMessageClaimer(
            session_factory
        ).claim_for_execution(_normalize_message(), message_id=10)

        assert decision.should_execute is False
        assert decision.reason == "stale_message_id"

    @pytest.mark.asyncio
    async def test_rejects_completed_message_redelivery(self, session_factory) -> None:
        async with session_factory() as session:
            async with session.begin():
                session.add_all([_video(), _run(status="COMPLETED")])

        decision = await SqlAlchemyStageMessageClaimer(
            session_factory
        ).claim_for_execution(_normalize_message(), message_id=10)

        assert decision.should_execute is False
        assert decision.reason == "terminal_or_not_dispatched"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", ["DISPATCHED", "RUNNING"])
    async def test_cancels_current_work_when_video_is_deleting(
        self,
        session_factory,
        status,
    ) -> None:
        async with session_factory() as session:
            async with session.begin():
                session.add_all([_video(status="DELETING"), _run(status=status)])

        decision = await SqlAlchemyStageMessageClaimer(
            session_factory
        ).claim_for_execution(_normalize_message(), message_id=10)

        async with session_factory() as session:
            run = await session.get(PipelineRunModel, RUN_ID)
        assert decision.should_execute is False
        assert decision.reason == "video_deleting"
        assert run is not None
        assert run.normalization_status == "CANCELLED"


class TestDeletionDuringDelivery:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("delivery_id", [1, 2])
    async def test_skipped_handler_releases_only_the_current_delivery(self, session_factory, delivery_id):
        async with session_factory.begin() as session:
            session.add_all([_video(), _run(message_id=1)])

        async def discard_output(_context):
            async with session_factory.begin() as session:
                video = await session.get(VideoModel, VIDEO_ID)
                video.status = "DELETING"
                run = await session.get(PipelineRunModel, RUN_ID)
                assert run.normalization_status == "RUNNING"
                run.normalization_message_id = delivery_id
            return StageHandlerResult("SKIPPED", reason="stale_after_claim")

        broker = InMemoryBrokerClient()
        await broker.enqueue("NORMALIZE_VIDEO", _normalize_message().model_dump(mode="json"))
        consumer = PipelineWorkerConsumer(
            {MessageType.NORMALIZE_VIDEO: discard_output},
            stage_message_claimer=SqlAlchemyStageMessageClaimer(session_factory),
        )
        assert await consumer.run_once(broker, "NORMALIZE_VIDEO")
        assert broker.acked_receipts == ["NORMALIZE_VIDEO:1"]
        work = PipelineWorkRepository(session_factory)
        assert await work.count_running_work(VIDEO_ID) == int(delivery_id != 1)

    @pytest.mark.asyncio
    async def test_deleting_video_releases_interrupted_part_and_chunk(self, session_factory):
        async with session_factory.begin() as session:
            session.add_all([_video(status="DELETING"), _run(status="COMPLETED")])
            await session.flush()
            session.add(PipelineAudioPartModel(
                audio_part_id=PART_ID, pipeline_run_id=RUN_ID, part_index=0, start_ms=0, end_ms=1000,
                audio_gcs_path="audio/part.flac", stt_model_version="chirp_2", status="RUNNING", message_id=20,
            ))
            session.add(PipelineChunkWorkModel(
                chunk_work_id=CHUNK_ID, pipeline_run_id=RUN_ID, chunk_index=0, text="chunk", start_ms=0, end_ms=1000,
                chunking_version="v1", stt_model_version="chirp_2", embedding_model_version="v001",
                index_name="video-chunks", enrichment_status="RUNNING", enrichment_message_id=30,
                embedding_status="WAITING_ENRICHMENT",
            ))
        chunk = EnrichChunkMessage(
            message_type=MessageType.ENRICH_CHUNK, payload_version="v1", trace_id=TRACE_ID,
            attempt=1, pipeline_run_id=RUN_ID, video_id=VIDEO_ID, chunk_work_id=CHUNK_ID, chunk_index=0,
            chunking_version="v1", stt_model_version="chirp_2", issued_at=datetime.now(UTC),
        )
        work = PipelineWorkRepository(session_factory)
        assert await work.count_running_work(VIDEO_ID) == 2
        claimer = SqlAlchemyStageMessageClaimer(session_factory)
        for message, receipt in [(_transcribe_message(), 20), (chunk, 30)]:
            decision = await claimer.claim_for_execution(message, receipt)
            assert not decision.should_execute and decision.reason == "video_deleting"
        assert await work.count_running_work(VIDEO_ID) == 0


class TestTranscriptionMessageInspection:
    @pytest.mark.asyncio
    async def test_accepts_current_running_redelivery(self, session_factory) -> None:
        async with session_factory() as session:
            async with session.begin():
                session.add_all(
                    [
                        _video(),
                        _run(status="COMPLETED"),
                        PipelineAudioPartModel(
                            audio_part_id=PART_ID,
                            pipeline_run_id=RUN_ID,
                            part_index=0,
                            start_ms=0,
                            end_ms=1_000,
                            audio_gcs_path="audio/part.flac",
                            stt_model_version="chirp_2",
                            status="RUNNING",
                            message_id=20,
                        ),
                    ]
                )

        decision = await SqlAlchemyStageMessageClaimer(
            session_factory
        ).claim_for_execution(_transcribe_message(), message_id=20)

        assert decision.should_execute is True
        assert decision.reason == "executable"


class TestEmbeddingBatchClaim:
    @pytest.mark.asyncio
    async def test_marks_batch_and_chunks_running(self, session_factory) -> None:
        async with session_factory() as session:
            async with session.begin():
                session.add(_video())
                await session.flush()
                session.add(_run(status="COMPLETED"))
                await session.flush()
                session.add(
                    PipelineEmbeddingBatchModel(
                        batch_id=BATCH_ID,
                        chunk_work_ids=[str(CHUNK_ID)],
                        embedding_model_version="v001",
                        index_name="video-chunks",
                        status="DISPATCHED",
                        message_id=30,
                    )
                )
                await session.flush()
                session.add(
                    PipelineChunkWorkModel(
                        chunk_work_id=CHUNK_ID,
                        pipeline_run_id=RUN_ID,
                        chunk_index=0,
                        text="enriched chunk",
                        start_ms=0,
                        end_ms=1_000,
                        chunking_version="v1",
                        stt_model_version="chirp_2",
                        embedding_model_version="v001",
                        index_name="video-chunks",
                        enrichment_status="COMPLETED",
                        embedding_status="DISPATCHED",
                        embedding_batch_id=BATCH_ID,
                    )
                )

        decision = await SqlAlchemyStageMessageClaimer(
            session_factory
        ).claim_for_execution(_embed_message(), message_id=30)

        async with session_factory() as session:
            batch = await session.get(PipelineEmbeddingBatchModel, BATCH_ID)
            chunk = await session.get(PipelineChunkWorkModel, CHUNK_ID)

        assert decision.should_execute is True
        assert batch is not None
        assert batch.status == "RUNNING"
        assert batch.started_at is not None
        assert chunk is not None
        assert chunk.embedding_status == "RUNNING"
        assert chunk.embedding_started_at is not None

    @pytest.mark.asyncio
    async def test_mixed_batch_cancels_only_deleting_video_work(
        self,
        session_factory,
    ) -> None:
        video_b = _video(status="DELETING")
        video_b.id = VIDEO_B
        run_b = _run(status="COMPLETED")
        run_b.id = RUN_B
        run_b.video_id = VIDEO_B
        async with session_factory() as session:
            async with session.begin():
                session.add_all([_video(), video_b])
                await session.flush()
                session.add_all([_run(status="COMPLETED"), run_b])
                await session.flush()
                session.add(
                    PipelineEmbeddingBatchModel(
                        batch_id=BATCH_ID,
                        chunk_work_ids=[str(CHUNK_ID), str(CHUNK_B)],
                        embedding_model_version="v001",
                        index_name="video-chunks",
                        status="DISPATCHED",
                        message_id=30,
                    )
                )
                await session.flush()
                session.add_all(
                    [
                        PipelineChunkWorkModel(
                            chunk_work_id=chunk_id,
                            pipeline_run_id=run_id,
                            chunk_index=0,
                            text="enriched chunk",
                            start_ms=0,
                            end_ms=1_000,
                            chunking_version="v1",
                            stt_model_version="chirp_2",
                            embedding_model_version="v001",
                            index_name="video-chunks",
                            enrichment_status="COMPLETED",
                            embedding_status="DISPATCHED",
                            embedding_batch_id=BATCH_ID,
                        )
                        for chunk_id, run_id in (
                            (CHUNK_ID, RUN_ID),
                            (CHUNK_B, RUN_B),
                        )
                    ]
                )

        decision = await SqlAlchemyStageMessageClaimer(
            session_factory
        ).claim_for_execution(_embed_message(), message_id=30)

        async with session_factory() as session:
            batch = await session.get(PipelineEmbeddingBatchModel, BATCH_ID)
            active_chunk = await session.get(PipelineChunkWorkModel, CHUNK_ID)
            deleted_chunk = await session.get(PipelineChunkWorkModel, CHUNK_B)

        assert decision.should_execute is True
        assert batch is not None and batch.status == "RUNNING"
        assert active_chunk is not None
        assert active_chunk.embedding_status == "RUNNING"
        assert deleted_chunk is not None
        assert deleted_chunk.embedding_status == "CANCELLED"


class _FixedBroker:
    def __init__(self, messages) -> None:
        self._messages = list(messages)
        self.acked: list[tuple[str, str]] = []

    async def enqueue(self, queue_name: str, payload: dict) -> None:
        del queue_name, payload

    async def consume(self, queue_name: str, *, limit: int = 1):
        del queue_name, limit
        if not self._messages:
            return []
        return [self._messages.pop(0)]

    async def retry(self, queue_name: str, message, delay_sec: int) -> None:
        del queue_name, message, delay_sec

    async def ack(self, queue_name: str, receipt_handle: str) -> None:
        self.acked.append((queue_name, receipt_handle))


class TestInterruptedHandoffStageFailure:
    @pytest.mark.asyncio
    async def test_normalize_and_assembly_handoff_limit_marks_stage_and_video_failed(
        self,
        session_factory,
    ) -> None:
        from src.infra.ai.retry_policy import INTERRUPTED_HANDOFF_LIMIT_EXCEEDED_CODE
        from src.infra.db.normalization_repository import NormalizationRepository
        from src.infra.db.transcript_assembly import TranscriptAssemblyCoordinator
        from src.infra.queue.broker import BrokerMessage
        from src.schemas.messages import AssembleChunksMessage
        from src.services.stage_delivery import execute_stage

        async with session_factory.begin() as session:
            session.add_all([_video(), _run(status="RUNNING", message_id=10)])

        executed = 0
        norm_repo = NormalizationRepository(
            session_factory=session_factory,
            publisher=InMemoryBrokerClient(),
        )

        async def norm_handler(context):
            async def run():
                nonlocal executed
                executed += 1
                return StageHandlerResult("SUCCEEDED")

            return await execute_stage(
                context,
                max_delivery_attempts=3,
                max_interrupted_handoffs=2,
                execute=run,
                fail=norm_repo.fail,
            )

        broker = _FixedBroker(
            [
                BrokerMessage(
                    receipt_handle="10",
                    payload=_normalize_message().model_dump(mode="json"),
                    enqueued_at=datetime(2026, 8, 21, tzinfo=UTC),
                    read_ct=1,
                    handoff_count=3,
                )
            ]
        )
        consumer = PipelineWorkerConsumer(
            {MessageType.NORMALIZE_VIDEO: norm_handler},
            stage_message_claimer=SqlAlchemyStageMessageClaimer(session_factory),
        )

        assert await consumer.run_once(broker, "NORMALIZE_VIDEO") is True
        assert executed == 0
        assert broker.acked == [("NORMALIZE_VIDEO", "10")]
        async with session_factory() as session:
            video = await session.get(VideoModel, VIDEO_ID)
            run = await session.get(PipelineRunModel, RUN_ID)
        assert video is not None and run is not None
        assert video.status == "FAILED"
        assert video.failed_stage == "NORMALIZE_VIDEO"
        assert video.failure_code == INTERRUPTED_HANDOFF_LIMIT_EXCEEDED_CODE
        assert run.status == "FAILED"
        assert run.is_active is False
        assert run.normalization_status == "FAILED"

        video_b = _video()
        video_b.id = VIDEO_B
        run_b = _run(status="COMPLETED", message_id=11)
        run_b.id = RUN_B
        run_b.video_id = VIDEO_B
        run_b.normalization_completed = True
        async with session_factory.begin() as session:
            session.add_all([video_b, run_b])

        assembly_coord = TranscriptAssemblyCoordinator(
            session_factory=session_factory,
            storage=None,
            service=None,
            target_provider=None,
            fallback_embedding_model_version="v001",
            publisher=InMemoryBrokerClient(),
        )
        assemble_msg = AssembleChunksMessage(
            message_type=MessageType.ASSEMBLE_CHUNKS,
            payload_version="v1",
            trace_id=TRACE_ID,
            attempt=1,
            pipeline_run_id=RUN_B,
            video_id=VIDEO_B,
            issued_at=datetime(2026, 8, 21, tzinfo=UTC),
        )

        async def assemble_handler(context):
            async def run():
                nonlocal executed
                executed += 1
                return StageHandlerResult("SUCCEEDED")

            return await execute_stage(
                context,
                max_delivery_attempts=3,
                max_interrupted_handoffs=2,
                execute=run,
                fail=assembly_coord.fail,
            )

        assemble_broker = _FixedBroker(
            [
                BrokerMessage(
                    receipt_handle="12",
                    payload=assemble_msg.model_dump(mode="json"),
                    enqueued_at=datetime(2026, 8, 21, tzinfo=UTC),
                    read_ct=1,
                    handoff_count=3,
                )
            ]
        )
        assemble_consumer = PipelineWorkerConsumer(
            {MessageType.ASSEMBLE_CHUNKS: assemble_handler},
            stage_message_claimer=SqlAlchemyStageMessageClaimer(session_factory),
        )

        assert await assemble_consumer.run_once(assemble_broker, "ASSEMBLE_CHUNKS") is True
        assert executed == 0
        assert assemble_broker.acked == [("ASSEMBLE_CHUNKS", "12")]
        async with session_factory() as session:
            video = await session.get(VideoModel, VIDEO_B)
            run = await session.get(PipelineRunModel, RUN_B)
        assert video is not None and run is not None
        assert video.status == "FAILED"
        assert video.failed_stage == "ASSEMBLE_CHUNKS"
        assert video.failure_code == INTERRUPTED_HANDOFF_LIMIT_EXCEEDED_CODE
        assert run.status == "FAILED"
        assert run.is_active is False
