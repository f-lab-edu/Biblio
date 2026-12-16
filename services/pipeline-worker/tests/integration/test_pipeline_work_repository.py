from uuid import uuid4

import pytest
from sqlalchemy import select

from src.infra.db.stage_publisher import StagePublisher
from src.infra.queue.inmemory_broker import InMemoryBrokerClient
from src.infra.db.models import (
    PipelineAudioPartModel,
    PipelineChunkWorkModel,
    PipelineEmbeddingBatchModel,
    PipelineRunModel,
    VideoModel,
)
from src.infra.db.pipeline_work_repository import (
    PipelineVideoDeletingError,
    PipelineVideoNotFoundError,
    PipelineVideoNotDeletingError,
    PipelineWorkRepository,
)


async def _create_video(session_factory, *, status: str = "PROCESSING"):
    video_id = uuid4()
    async with session_factory() as session:
        async with session.begin():
            session.add(
                VideoModel(
                    id=video_id,
                    user_id=uuid4(),
                    title="pipeline work test",
                    category="test",
                    input_type="FILE",
                    status=status,
                )
            )
    return video_id


def _make_audio_part(
    run_id,
    *,
    part_index: int = 0,
    status: str,
) -> PipelineAudioPartModel:
    return PipelineAudioPartModel(
        audio_part_id=uuid4(),
        pipeline_run_id=run_id,
        part_index=part_index,
        start_ms=part_index * 1_000,
        end_ms=(part_index + 1) * 1_000,
        audio_gcs_path="audio/test.flac",
        stt_model_version="chirp_2",
        status=status,
    )


def _make_chunk_work(
    run_id,
    *,
    chunk_index: int,
    enrichment_status: str,
    embedding_status: str,
    embedding_batch_id=None,
) -> PipelineChunkWorkModel:
    return PipelineChunkWorkModel(
        chunk_work_id=uuid4(),
        pipeline_run_id=run_id,
        chunk_index=chunk_index,
        text=f"chunk {chunk_index}",
        start_ms=chunk_index * 1_000,
        end_ms=(chunk_index + 1) * 1_000,
        chunking_version="v1",
        stt_model_version="chirp_2",
        embedding_model_version="v001",
        index_name="video-chunks",
        enrichment_status=enrichment_status,
        embedding_status=embedding_status,
        embedding_batch_id=embedding_batch_id,
    )


class TestTerminalFailure:
    @pytest.mark.asyncio
    async def test_releases_sibling_work_and_preserves_finished_results(self, session_factory):
        repository = PipelineWorkRepository(session_factory, InMemoryBrokerClient())
        video_id = await _create_video(session_factory)
        run = await repository.create_pipeline_run(video_id, "v1")
        async with session_factory.begin() as session:
            model = await session.get(PipelineRunModel, run.id)
            model.normalization_status = "RUNNING"
            for i, status in enumerate(("FAILED", "RUNNING", "DISPATCHED", "READY", "COMPLETED")):
                session.add(_make_audio_part(run.id, part_index=i, status=status))
            session.add(_make_chunk_work(
                run.id, chunk_index=0, enrichment_status="RUNNING",
                embedding_status="WAITING_ENRICHMENT",
            ))
            video = await session.get(VideoModel, video_id)
            await repository.fail_run(
                session, video, model, stage="TRANSCRIBE_PART",
                failure_code="INVALID_REQUEST", trace_id=uuid4(),
            )
        async with session_factory() as session:
            model = await session.get(PipelineRunModel, run.id)
            assert model.normalization_status == "CANCELLED"
            parts = await session.scalars(
                select(PipelineAudioPartModel.status).order_by(PipelineAudioPartModel.part_index)
            )
            assert list(parts) == ["FAILED", "CANCELLED", "CANCELLED", "CANCELLED", "COMPLETED"]
            work = await session.scalar(select(PipelineChunkWorkModel))
            assert work.enrichment_status == work.embedding_status == "CANCELLED"
        assert not await repository.is_deletion_waiting(video_id)


class TestCreatePipelineRun:
    @pytest.mark.asyncio
    async def test_creates_first_active_run(self, session_factory):
        video_id = await _create_video(session_factory)
        repository = PipelineWorkRepository(session_factory, InMemoryBrokerClient())

        created = await repository.create_pipeline_run(video_id, "pipeline-v1")

        assert created.video_id == video_id
        assert created.pipeline_version == "pipeline-v1"
        assert created.status == "RUNNING"
        assert created.is_active is True
        assert created.normalization_status == "DISPATCHED"
        assert created.normalization_timestamps.ready_at is not None
        assert created.created_at is not None

    @pytest.mark.asyncio
    async def test_supersedes_active_run_before_creating_new_run(self, session_factory):
        video_id = await _create_video(session_factory)
        repository = PipelineWorkRepository(session_factory, InMemoryBrokerClient())
        previous = await repository.create_pipeline_run(video_id, "pipeline-v1")

        current = await repository.create_pipeline_run(video_id, "pipeline-v2")

        async with session_factory() as session:
            models = list(
                await session.scalars(
                    select(PipelineRunModel).where(
                        PipelineRunModel.video_id == video_id
                    )
                )
            )
        by_id = {model.id: model for model in models}
        assert by_id[previous.id].status == "SUPERSEDED"
        assert by_id[previous.id].is_active is False
        assert by_id[current.id].status == "RUNNING"
        assert by_id[current.id].is_active is True

    @pytest.mark.asyncio
    async def test_rejects_missing_video_without_creating_run(self, session_factory):
        repository = PipelineWorkRepository(session_factory, InMemoryBrokerClient())

        with pytest.raises(PipelineVideoNotFoundError):
            await repository.create_pipeline_run(uuid4(), "pipeline-v1")

        async with session_factory() as session:
            assert await session.scalar(select(PipelineRunModel.id)) is None

    @pytest.mark.asyncio
    async def test_rejects_deleting_video_without_creating_run(self, session_factory):
        video_id = await _create_video(session_factory, status="DELETING")
        repository = PipelineWorkRepository(session_factory, InMemoryBrokerClient())

        with pytest.raises(PipelineVideoDeletingError):
            await repository.create_pipeline_run(video_id, "pipeline-v1")

        async with session_factory() as session:
            assert await session.scalar(select(PipelineRunModel.id)) is None


class TestGetActivePipelineRun:
    @pytest.mark.asyncio
    async def test_returns_current_run_after_replacement(self, session_factory):
        video_id = await _create_video(session_factory)
        repository = PipelineWorkRepository(session_factory, InMemoryBrokerClient())
        await repository.create_pipeline_run(video_id, "pipeline-v1")
        current = await repository.create_pipeline_run(video_id, "pipeline-v2")

        found = await repository.get_active_pipeline_run(video_id)

        assert found is not None
        assert found.id == current.id

    @pytest.mark.asyncio
    async def test_returns_none_when_video_has_no_run(self, session_factory):
        video_id = await _create_video(session_factory)
        repository = PipelineWorkRepository(session_factory, InMemoryBrokerClient())

        assert await repository.get_active_pipeline_run(video_id) is None


class TestStartPipelineRun:
    @pytest.mark.asyncio
    async def test_reuses_active_run_when_preprocess_is_redelivered(
        self,
        session_factory,
    ):
        video_id = await _create_video(session_factory, status="UPLOADED")
        broker = InMemoryBrokerClient()
        repository = PipelineWorkRepository(session_factory, broker)

        first = await repository.start_pipeline_run(video_id, "work-unit-v1", trace_id=uuid4())
        duplicate = await repository.start_pipeline_run(video_id, "work-unit-v1", trace_id=uuid4())

        assert first is not None
        assert duplicate is not None
        assert duplicate.id == first.id
        assert broker.pending_count("NORMALIZE_VIDEO") == 1
        async with session_factory() as session:
            video = await session.get(VideoModel, video_id)
            assert video.status == "PROCESSING"
            assert len(list(await session.scalars(select(PipelineRunModel)))) == 1

    @pytest.mark.asyncio
    async def test_does_not_restart_completed_or_failed_video(self, session_factory):
        repository = PipelineWorkRepository(session_factory, InMemoryBrokerClient())
        ready_video_id = await _create_video(session_factory, status="READY")
        failed_video_id = await _create_video(session_factory, status="FAILED")

        assert await repository.start_pipeline_run(ready_video_id, "work-unit-v1", trace_id=uuid4()) is None
        assert await repository.start_pipeline_run(failed_video_id, "work-unit-v1", trace_id=uuid4()) is None


class TestDeletionWorkState:
    @pytest.mark.asyncio
    async def test_counts_running_work_by_execution_unit(self, session_factory):
        video_id = await _create_video(session_factory)
        repository = PipelineWorkRepository(session_factory, InMemoryBrokerClient())
        run = await repository.create_pipeline_run(video_id, "pipeline-v1")
        batch_id = uuid4()

        async with session_factory() as session:
            async with session.begin():
                model = await session.get(PipelineRunModel, run.id)
                model.normalization_status = "RUNNING"
                session.add(
                    PipelineEmbeddingBatchModel(
                        batch_id=batch_id,
                        chunk_work_ids=[],
                        embedding_model_version="v001",
                        index_name="video-chunks",
                        status="RUNNING",
                    )
                )
                session.add(_make_audio_part(run.id, status="RUNNING"))
                session.add_all(
                    [
                        _make_chunk_work(
                            run.id,
                            chunk_index=0,
                            enrichment_status="RUNNING",
                            embedding_status="RUNNING",
                            embedding_batch_id=batch_id,
                        ),
                        _make_chunk_work(
                            run.id,
                            chunk_index=1,
                            enrichment_status="READY",
                            embedding_status="RUNNING",
                            embedding_batch_id=batch_id,
                        ),
                    ]
                )

        assert await repository.count_running_work(video_id) == 4
        assert await repository.is_deletion_waiting(video_id) is True

    @pytest.mark.asyncio
    async def test_reports_no_deletion_wait_for_ready_work(self, session_factory):
        video_id = await _create_video(session_factory)
        repository = PipelineWorkRepository(session_factory, InMemoryBrokerClient())
        await repository.create_pipeline_run(video_id, "pipeline-v1")

        assert await repository.count_running_work(video_id) == 0
        assert await repository.is_deletion_waiting(video_id) is False

    @pytest.mark.asyncio
    async def test_cancels_only_ready_and_dispatched_work(self, session_factory):
        video_id = await _create_video(session_factory)
        repository = PipelineWorkRepository(session_factory, InMemoryBrokerClient())
        run = await repository.create_pipeline_run(video_id, "pipeline-v1")

        async with session_factory() as session:
            async with session.begin():
                video = await session.get(VideoModel, video_id)
                video.status = "DELETING"
                session.add_all(
                    [
                        _make_audio_part(run.id, part_index=0, status="READY"),
                        _make_audio_part(
                            run.id,
                            part_index=1,
                            status="DISPATCHED",
                        ),
                        _make_audio_part(run.id, part_index=2, status="RUNNING"),
                        _make_audio_part(
                            run.id,
                            part_index=3,
                            status="COMPLETED",
                        ),
                        _make_chunk_work(
                            run.id,
                            chunk_index=0,
                            enrichment_status="READY",
                            embedding_status="READY",
                        ),
                        _make_chunk_work(
                            run.id,
                            chunk_index=1,
                            enrichment_status="DISPATCHED",
                            embedding_status="DISPATCHED",
                        ),
                        _make_chunk_work(
                            run.id,
                            chunk_index=2,
                            enrichment_status="RUNNING",
                            embedding_status="RUNNING",
                        ),
                        _make_chunk_work(
                            run.id,
                            chunk_index=3,
                            enrichment_status="COMPLETED",
                            embedding_status="COMPLETED",
                        ),
                    ]
                )

        cancelled = await repository.cancel_pending_work_for_deleting_video(video_id)

        async with session_factory() as session:
            run_model = await session.get(PipelineRunModel, run.id)
            audio_statuses = set(
                await session.scalars(select(PipelineAudioPartModel.status))
            )
            chunk_models = list(
                await session.scalars(
                    select(PipelineChunkWorkModel).order_by(
                        PipelineChunkWorkModel.chunk_index
                    )
                )
            )

        assert cancelled == 7
        assert run_model.status == "RUNNING"
        assert run_model.is_active is True
        assert run_model.normalization_status == "CANCELLED"
        assert audio_statuses == {"CANCELLED", "RUNNING", "COMPLETED"}
        assert [
            (model.enrichment_status, model.embedding_status)
            for model in chunk_models
        ] == [
            ("CANCELLED", "CANCELLED"),
            ("CANCELLED", "CANCELLED"),
            ("RUNNING", "RUNNING"),
            ("COMPLETED", "COMPLETED"),
        ]

    @pytest.mark.asyncio
    async def test_rejects_cancellation_when_video_is_not_deleting(
        self,
        session_factory,
    ):
        video_id = await _create_video(session_factory)
        repository = PipelineWorkRepository(session_factory, InMemoryBrokerClient())
        await repository.create_pipeline_run(video_id, "pipeline-v1")

        with pytest.raises(PipelineVideoNotDeletingError):
            await repository.cancel_pending_work_for_deleting_video(video_id)


@pytest.mark.asyncio
async def test_batches_are_bounded_by_run_target_and_final_tail(session_factory):
    broker = InMemoryBrokerClient()
    stages = StagePublisher(broker, batch_size=2)
    repository = PipelineWorkRepository(session_factory, broker)
    first, other = [
        await repository.create_pipeline_run(await _create_video(session_factory), "v1")
        for _ in range(2)
    ]
    async with session_factory.begin() as session:
        chunks = [
            _make_chunk_work(
                first.id if i < 5 else other.id, chunk_index=i,
                enrichment_status="COMPLETED", embedding_status="READY",
            ) for i in range(6)
        ]
        chunks[2].enrichment_status = "RUNNING"
        chunks[2].embedding_status = "WAITING_ENRICHMENT"
        chunks[3].embedding_model_version = "v002"
        chunks[4].index_name = "other-index"
        session.add_all(chunks)
        await session.flush()
        await stages.embed(session, chunks[0], uuid4())
        assert chunks[0].embedding_batch_id == chunks[1].embedding_batch_id
        assert chunks[0].embedding_batch_id is not None
        assert all(c.embedding_batch_id is None for c in chunks[2:])
        chunks[2].enrichment_status = "COMPLETED"
        chunks[2].embedding_status = "READY"
        await session.flush()
        for chunk in chunks:
            await stages.embed(session, chunk, uuid4())
        assert len({c.embedding_batch_id for c in chunks}) == 5
        assert all(c.embedding_status == "DISPATCHED" for c in chunks)
    assert broker.pending_count("EMBED_BATCH") == 5
