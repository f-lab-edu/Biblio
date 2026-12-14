from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from src.infra.db.models import (
    PipelineAudioPartModel,
    PipelineFrameCandidateModel,
    PipelineRunModel,
    VideoModel,
)
from src.infra.db.normalization_repository import NormalizationRepository
from src.schemas.messages import NormalizeVideoMessage
from src.services.normalization_service import FrameCandidate, NormalizationPart


class _RecordingPublisher:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.messages: list[tuple[str, dict[str, object]]] = []

    async def send(self, session, queue_name, payload) -> int:
        del session
        self.messages.append((queue_name, payload))
        if self.fail:
            raise RuntimeError("pgmq send failed")
        return len(self.messages)


async def _seed_running_normalization(session_factory):
    video_id = uuid4()
    run_id = uuid4()
    async with session_factory() as session:
        async with session.begin():
            session.add(
                VideoModel(
                    id=video_id,
                    user_id=uuid4(),
                    title="normalization repository test",
                    category="test",
                    input_type="FILE",
                    storage_path="videos/source.mp4",
                    status="PROCESSING",
                )
            )
            session.add(
                PipelineRunModel(
                    id=run_id,
                    video_id=video_id,
                    pipeline_version="pipeline-v1",
                    normalization_status="RUNNING",
                    normalization_started_at=datetime.now(UTC),
                )
            )
    return video_id, run_id


def _repository(session_factory, publisher) -> NormalizationRepository:
    return NormalizationRepository(
        session_factory=session_factory,
        publisher=publisher,
    )


def _part() -> NormalizationPart:
    return NormalizationPart(
        part_index=0,
        start_ms=0,
        end_ms=60_000,
        storage_path="artifacts/video/run/audio-parts/part-000.flac",
    )


@pytest.mark.asyncio
async def test_normalization_failure_checks_receipt_without_touching_other_videos(session_factory):
    video_id, run_id = await _seed_running_normalization(session_factory)
    _, next_run_id = await _seed_running_normalization(session_factory)
    async with session_factory.begin() as session:
        run = await session.get(PipelineRunModel, run_id)
        run.normalization_message_id = 42
        next_run = await session.get(PipelineRunModel, next_run_id)
        next_run.normalization_status = "READY"
    publisher = _RecordingPublisher()
    repository = _repository(session_factory, publisher)
    message = NormalizeVideoMessage(
        message_type="NORMALIZE_VIDEO",
        video_id=video_id,
        pipeline_run_id=run_id,
        trace_id=uuid4(),
        pipeline_version="pipeline-v1",
        payload_version="v1",
        attempt=1,
        issued_at=datetime.now(UTC),
    )
    assert not await repository.fail(message, message_id=41, failure_code="STALE")
    assert await repository.fail(message, message_id=42, failure_code="TIMEOUT")
    assert not publisher.messages
    async with session_factory() as session:
        run = await session.get(PipelineRunModel, run_id)
        video = await session.get(VideoModel, video_id)
        assert run.normalization_status == run.status == video.status == "FAILED"
        assert video.failure_code == "TIMEOUT"
        assert video.failure_trace_id == message.trace_id


@pytest.mark.asyncio
async def test_part_insert_and_stt_publish_commit_together(session_factory) -> None:
    video_id, run_id = await _seed_running_normalization(session_factory)
    publisher = _RecordingPublisher()
    repository = _repository(session_factory, publisher)

    saved = await repository.complete_part_and_dispatch(
        video_id=video_id,
        pipeline_run_id=run_id,
        part=_part(),
        stt_model_version="chirp-v3",
        trace_id=uuid4(),
    )

    async with session_factory() as session:
        model = await session.scalar(select(PipelineAudioPartModel))
    assert saved is True
    assert model is not None
    assert model.status == "DISPATCHED"
    assert model.message_id == 1
    assert len(publisher.messages) == 1


@pytest.mark.asyncio
async def test_source_generation_is_bound_once(session_factory) -> None:
    video_id, run_id = await _seed_running_normalization(session_factory)
    repository = _repository(session_factory, _RecordingPublisher())

    assert await repository.bind_source_identity(
        video_id=video_id,
        pipeline_run_id=run_id,
        storage_path="videos/source.mp4",
        generation="123",
    )
    assert await repository.bind_source_identity(
        video_id=video_id,
        pipeline_run_id=run_id,
        storage_path="videos/source.mp4",
        generation="123",
    )
    with pytest.raises(RuntimeError, match="source generation changed"):
        await repository.bind_source_identity(
            video_id=video_id,
            pipeline_run_id=run_id,
            storage_path="videos/source.mp4",
            generation="456",
        )


@pytest.mark.asyncio
async def test_publish_failure_rolls_back_new_part(session_factory) -> None:
    video_id, run_id = await _seed_running_normalization(session_factory)
    repository = _repository(
        session_factory,
        _RecordingPublisher(fail=True),
    )

    with pytest.raises(RuntimeError, match="pgmq send failed"):
        await repository.complete_part_and_dispatch(
            video_id=video_id,
            pipeline_run_id=run_id,
            part=_part(),
            stt_model_version="chirp-v3",
            trace_id=uuid4(),
        )

    async with session_factory() as session:
        part_count = await session.scalar(
            select(func.count()).select_from(PipelineAudioPartModel)
        )
    assert part_count == 0


@pytest.mark.asyncio
async def test_completion_requires_exact_artifact_counts(session_factory) -> None:
    video_id, run_id = await _seed_running_normalization(session_factory)
    publisher = _RecordingPublisher()
    repository = _repository(session_factory, publisher)
    await repository.complete_part_and_dispatch(
        video_id=video_id,
        pipeline_run_id=run_id,
        part=_part(),
        stt_model_version="chirp-v3",
        trace_id=uuid4(),
    )

    with pytest.raises(
        RuntimeError,
        match="Cannot complete normalization with missing frame candidates",
    ):
        await repository.complete_normalization(
            video_id=video_id,
            pipeline_run_id=run_id,
            total_part_count=1,
            total_frame_count=1,
        )

    frames = [FrameCandidate(0, 30_000, "artifacts/video/run/frame-candidates/frame-00000.jpg")]
    with pytest.raises(
        RuntimeError,
        match="Cannot complete normalization with missing parts",
    ):
        await repository.complete_normalization(
            video_id=video_id,
            pipeline_run_id=run_id,
            total_part_count=2,
            total_frame_count=1,
            frames=frames,
        )
    async with session_factory() as session:
        assert not await session.scalar(select(PipelineFrameCandidateModel))

    completed = await repository.complete_normalization(
        video_id=video_id,
        pipeline_run_id=run_id,
        total_part_count=1,
        total_frame_count=1,
        frames=frames,
    )
    async with session_factory() as session:
        run = await session.get(PipelineRunModel, run_id)
    assert completed is True
    assert run is not None
    assert run.normalization_status == "COMPLETED"
    assert run.total_part_count == 1


@pytest.mark.asyncio
async def test_frame_candidate_rejects_changed_index_identity(session_factory) -> None:
    video_id, run_id = await _seed_running_normalization(session_factory)
    repository = _repository(session_factory, _RecordingPublisher())
    async with session_factory.begin() as session:
        session.add(PipelineFrameCandidateModel(
            frame_candidate_id=uuid4(), pipeline_run_id=run_id, frame_index=0,
            timestamp_ms=30_000, frame_gcs_path="artifacts/video/run/frame-candidates/frame-00000.jpg",
        ))

    with pytest.raises(
        RuntimeError,
        match="Frame candidate identity changed during retry",
    ):
        await repository.complete_normalization(
            total_part_count=1, total_frame_count=1,
            video_id=video_id,
            pipeline_run_id=run_id,
            frames=[FrameCandidate(0, 45_000, "artifacts/video/run/frame-candidates/frame-00000-v2.jpg")],
        )


@pytest.mark.asyncio
async def test_normalization_and_next_dispatch_rollback_together(session_factory):
    video_id, run_id = await _seed_running_normalization(session_factory)
    _, next_id = await _seed_running_normalization(session_factory)
    async with session_factory.begin() as session:
        following = await session.get(PipelineRunModel, next_id)
        following.normalization_status = "READY"
    publisher = _RecordingPublisher()
    repository = _repository(session_factory, publisher)
    trace_id = uuid4()
    await repository.complete_part_and_dispatch(
        video_id=video_id, pipeline_run_id=run_id, part=_part(),
        stt_model_version="chirp_3", trace_id=trace_id,
    )
    params = dict(
        video_id=video_id, pipeline_run_id=run_id,
        total_part_count=1, total_frame_count=1, trace_id=trace_id,
        frames=[FrameCandidate(0, 30_000, "frame.jpg")],
    )
    async with session_factory.begin() as session:
        part = await session.scalar(select(PipelineAudioPartModel).where(
            PipelineAudioPartModel.pipeline_run_id == run_id
        ))
        part.status = "COMPLETED"
        part.result_ref = "part-0.json"
    publisher.fail = True
    with pytest.raises(RuntimeError, match="pgmq send failed"):
        await repository.complete_normalization(**params)
    async with session_factory() as session:
        run = await session.get(PipelineRunModel, run_id)
        following = await session.get(PipelineRunModel, next_id)
        assert run.normalization_status == "RUNNING"
        assert following.normalization_status == "READY"
        assert not await session.scalar(select(PipelineFrameCandidateModel))
    publisher.fail = False
    assert await repository.complete_normalization(**params)
    queue, payload = publisher.messages[-1]
    assert queue == "ASSEMBLE_CHUNKS"
    assert payload["pipeline_run_id"] == str(run_id)
    assert payload["trace_id"] == str(trace_id)
