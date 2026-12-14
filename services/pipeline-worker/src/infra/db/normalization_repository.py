from collections.abc import Sequence
from uuid import UUID, uuid4

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.infra.db.models import (
    PipelineAudioPartModel,
    PipelineFrameCandidateModel,
    PipelineRunModel,
    VideoModel,
)
from src.infra.db.stage_publisher import StagePublisher, TransactionBoundPublisher
from src.infra.db.pipeline_work_repository import PipelineWorkRepository
from src.schemas.messages import NormalizeVideoMessage
from src.services.normalization_service import (
    FrameCandidate,
    NormalizationPart,
    NormalizationResumeState,
    PersistedNormalizationPart,
)
from src.services.pipeline_errors import InvalidStageInput

#  normalization 결과를 DB에 기록
class NormalizationRepository:
    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        publisher: TransactionBoundPublisher,
    ) -> None:
        self._session_factory = session_factory
        self._stages = StagePublisher(publisher)

    async def get_resume_state(
        self,
        *,
        video_id: UUID,
        pipeline_run_id: UUID,
    ) -> NormalizationResumeState | None:
        async with self._session_factory() as session:
            source = (await session.execute(
                select(VideoModel.storage_path, PipelineRunModel.source_storage_path, PipelineRunModel.source_generation)
                .join(PipelineRunModel, PipelineRunModel.video_id == VideoModel.id)
                .where(
                    VideoModel.id == video_id, VideoModel.status != "DELETING",
                    PipelineRunModel.id == pipeline_run_id, PipelineRunModel.is_active.is_(True),
                    PipelineRunModel.normalization_status == "RUNNING",
                )
            )).one_or_none()
            if source is None:
                return None
            if source.storage_path is None:
                raise InvalidStageInput("Active normalization has no source storage path")
            if source.source_storage_path is not None and source.source_storage_path != source.storage_path:
                raise InvalidStageInput("Normalization source storage path changed during retry")
            parts = await session.scalars(
                select(PipelineAudioPartModel).where(PipelineAudioPartModel.pipeline_run_id == pipeline_run_id)
            )
            frames = await session.scalars(
                select(PipelineFrameCandidateModel).where(PipelineFrameCandidateModel.pipeline_run_id == pipeline_run_id)
            )
            return NormalizationResumeState(
                source_path=source.storage_path,
                source_generation=source.source_generation,
                parts=tuple(
                    PersistedNormalizationPart(
                        part_index=row.part_index, start_ms=row.start_ms, end_ms=row.end_ms,
                        storage_path=row.audio_gcs_path, stt_model_version=row.stt_model_version, status=row.status,
                    )
                    for row in parts
                ),
                frames=tuple(FrameCandidate(row.frame_index, row.timestamp_ms, row.frame_gcs_path) for row in frames),
            )

    async def bind_source_identity(
        self,
        *,
        video_id: UUID,
        pipeline_run_id: UUID,
        storage_path: str,
        generation: str,
    ) -> bool:
        async with self._session_factory() as session:
            async with session.begin():
                run = await self._lock_active_run(
                    session,
                    video_id=video_id,
                    pipeline_run_id=pipeline_run_id,
                )
                if run is None:
                    return False
                if run.source_storage_path is None:
                    run.source_storage_path = storage_path
                elif run.source_storage_path != storage_path:
                    raise InvalidStageInput(
                        "Normalization source storage path changed during retry"
                    )
                if run.source_generation is None:
                    run.source_generation = generation
                elif run.source_generation != generation:
                    raise InvalidStageInput(
                        "Normalization source generation changed during retry"
                    )
                return True

    async def should_discard_artifacts(
        self,
        *,
        video_id: UUID,
        pipeline_run_id: UUID,
    ) -> bool:
        async with self._session_factory() as session:
            runnable = select(PipelineRunModel.id).join(
                VideoModel, VideoModel.id == PipelineRunModel.video_id
            ).where(
                PipelineRunModel.id == pipeline_run_id,
                VideoModel.id == video_id,
                VideoModel.status != "DELETING",
                PipelineRunModel.is_active.is_(True),
                PipelineRunModel.normalization_status.in_(("RUNNING", "COMPLETED")),
            )
            return not await session.scalar(select(runnable.exists()))

    async def complete_part_and_dispatch(
        self,
        *,
        video_id: UUID,
        pipeline_run_id: UUID,
        part: NormalizationPart,
        stt_model_version: str,
        trace_id: UUID,
    ) -> bool:
        async with self._session_factory.begin() as session:
            run = await self._lock_active_run(
                session,
                video_id=video_id,
                pipeline_run_id=pipeline_run_id,
            )
            if run is None:
                return False

            existing = await session.scalar(
                select(PipelineAudioPartModel).where(
                    PipelineAudioPartModel.pipeline_run_id == pipeline_run_id,
                    PipelineAudioPartModel.part_index == part.part_index,
                ).with_for_update()
            )
            if existing is None:
                if run.normalization_status == "COMPLETED":
                    return False
                existing = PipelineAudioPartModel(
                    audio_part_id=uuid4(), pipeline_run_id=pipeline_run_id, part_index=part.part_index,
                    start_ms=part.start_ms, end_ms=part.end_ms, audio_gcs_path=part.storage_path,
                    stt_model_version=stt_model_version, status="READY", attempt_count=0, ready_at=func.now(),
                )
                session.add(existing)
            else:
                self._check_audio_identity(existing, part, stt_model_version)
                if existing.status in {"FAILED", "CANCELLED"}:
                    return False
            await self._stages.transcribe(session, video_id, existing, trace_id)
        return True

    @staticmethod
    def _check_audio_identity(
        existing: PipelineAudioPartModel, part: NormalizationPart, stt_model_version: str,
    ) -> None:
        if (
            existing.start_ms != part.start_ms or existing.end_ms != part.end_ms
            or existing.audio_gcs_path != part.storage_path or existing.stt_model_version != stt_model_version
        ):
            raise InvalidStageInput("Audio part identity changed during retry")

    # 후보 JPEG 업로드가 끝난 뒤 metadata를 저장
    @staticmethod
    async def _save_frame_candidates(
        session: AsyncSession, pipeline_run_id: UUID, frames: Sequence[FrameCandidate],
    ) -> None:
        if not frames:
            return
        existing = await session.scalars(
            select(PipelineFrameCandidateModel)
            .where(PipelineFrameCandidateModel.pipeline_run_id == pipeline_run_id)
        )
        by_index = {
            row.frame_index: FrameCandidate(row.frame_index, row.timestamp_ms, row.frame_gcs_path)
            for row in existing
        }
        timestamps = {frame.timestamp_ms for frame in by_index.values()}
        for frame in frames:
            if by_index.get(frame.frame_index) == frame:
                continue
            if frame.frame_index in by_index or frame.timestamp_ms in timestamps:
                raise InvalidStageInput("Frame candidate identity changed during retry")
            by_index[frame.frame_index] = frame
            timestamps.add(frame.timestamp_ms)
            session.add(PipelineFrameCandidateModel(
                frame_candidate_id=uuid4(), pipeline_run_id=pipeline_run_id,
                frame_index=frame.frame_index, timestamp_ms=frame.timestamp_ms,
                frame_gcs_path=frame.storage_path,
            ))
        await session.flush()

    async def fail(
        self,
        message: NormalizeVideoMessage,
        *,
        message_id: int,
        failure_code: str,
    ) -> bool:
        async with self._session_factory.begin() as session:
            run = await self._lock_active_run(
                session, video_id=message.video_id, pipeline_run_id=message.pipeline_run_id,
            )
            if (
                run is None or run.normalization_status != "RUNNING"
                or run.normalization_message_id != message_id
                or run.pipeline_version != message.pipeline_version
            ):
                return False
            video = await session.get(VideoModel, message.video_id)
            assert video is not None
            run.normalization_status = "FAILED"
            run.normalization_failed_at = func.now()
            await PipelineWorkRepository.fail_run(
                session, video, run,
                stage="NORMALIZE_VIDEO", failure_code=failure_code, trace_id=message.trace_id,
            )
        return True

    async def complete_normalization(
        self,
        *,
        video_id: UUID,
        pipeline_run_id: UUID,
        total_part_count: int,
        total_frame_count: int,
        trace_id: UUID | None = None,
        frames: Sequence[FrameCandidate] = (),
    ) -> bool:
        async with self._session_factory.begin() as session:
            run = await self._lock_active_run(
                session,
                video_id=video_id,
                pipeline_run_id=pipeline_run_id,
            )
            if run is None:
                return False
            if run.normalization_completed:
                return True
            await self._save_frame_candidates(session, pipeline_run_id, frames)
            await self._validate_artifact_counts(
                session, pipeline_run_id, total_part_count, total_frame_count,
            )
            run.total_part_count = total_part_count
            run.normalization_status = "COMPLETED"
            run.normalization_completed = True
            run.normalization_completed_at = func.now()
            await session.flush()
            await self._stages.assemble_if_complete(session, run, trace_id or uuid4())
        return True

    @staticmethod
    async def _validate_artifact_counts(
        session: AsyncSession,
        pipeline_run_id: UUID,
        total_part_count: int,
        total_frame_count: int,
    ) -> None:
        # db에 저장된 part 개수 확인
        def count_for_run(model):
            return select(func.count()).select_from(model).where(
                model.pipeline_run_id == pipeline_run_id
            ).scalar_subquery()

        part_count, frame_count = (await session.execute(
            select(count_for_run(PipelineAudioPartModel), count_for_run(PipelineFrameCandidateModel))
        )).one()
        if part_count != total_part_count:
            raise RuntimeError("Cannot complete normalization with missing parts")
        if int(frame_count or 0) != total_frame_count:
            raise RuntimeError(
                "Cannot complete normalization with missing frame candidates"
            )

    # 결과를 저장하기 직전에 영상과 run을 다시 확인
    @staticmethod
    async def _lock_active_run(
        session: AsyncSession,
        *,
        video_id: UUID,
        pipeline_run_id: UUID,
    ) -> PipelineRunModel | None:
        video_status = await session.scalar(
            select(VideoModel.status)
            .where(VideoModel.id == video_id)
            .with_for_update()
        )
        if video_status is None or video_status == "DELETING":
            return None
        run = await session.get(
            PipelineRunModel,
            pipeline_run_id,
            with_for_update=True,
        )
        if (
            run is None
            or not run.is_active
            or run.video_id != video_id
            or run.normalization_status not in {"RUNNING", "COMPLETED"}
        ):
            return None
        return run
