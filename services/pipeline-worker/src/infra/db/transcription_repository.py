from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.infra.db.models import PipelineAudioPartModel, PipelineRunModel, VideoModel
from src.infra.db.pipeline_work_repository import PipelineWorkRepository
from src.infra.db.stage_publisher import StagePublisher, TransactionBoundPublisher
from src.schemas.messages import TranscribePartMessage
from src.services.transcription_artifact import TranscriptionArtifact


@dataclass(frozen=True, slots=True)
class TranscriptionInput:
    audio_gcs_path: str
    start_ms: int
    end_ms: int
    stt_operation_name: str | None = None


@dataclass(frozen=True, slots=True)
class TranscriptionCommitDecision:
    accepted: bool
    reason: str


class TranscriptionRepository:
    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        publisher: TransactionBoundPublisher,
    ) -> None:
        self._session_factory = session_factory
        self._stages = StagePublisher(publisher)

    async def load_input(
        self,
        message: TranscribePartMessage,
        *,
        message_id: int,
    ) -> TranscriptionInput | None:
        async with self._session_factory() as session:
            row = (await session.execute(
                select(
                    PipelineAudioPartModel.audio_gcs_path,
                    PipelineAudioPartModel.start_ms,
                    PipelineAudioPartModel.end_ms,
                    PipelineAudioPartModel.stt_operation_name,
                )
                .join(PipelineRunModel, PipelineRunModel.id == PipelineAudioPartModel.pipeline_run_id)
                .join(VideoModel, VideoModel.id == PipelineRunModel.video_id)
                .where(
                    VideoModel.id == message.video_id, VideoModel.status != "DELETING",
                    PipelineRunModel.id == message.pipeline_run_id, PipelineRunModel.is_active.is_(True),
                    PipelineAudioPartModel.audio_part_id == message.audio_part_id,
                    PipelineAudioPartModel.part_index == message.part_index,
                    PipelineAudioPartModel.stt_model_version == message.stt_model_version,
                    PipelineAudioPartModel.message_id == message_id,
                    PipelineAudioPartModel.status == "RUNNING",
                )
            )).one_or_none()
            if row is None:
                return None
            return TranscriptionInput(
                audio_gcs_path=row.audio_gcs_path, start_ms=row.start_ms, end_ms=row.end_ms,
                stt_operation_name=row.stt_operation_name,
            )

    async def save_stt_operation(
        self,
        message: TranscribePartMessage,
        *,
        message_id: int,
        expected: str | None,
        operation_name: str | None,
    ) -> None:
        async with self._session_factory.begin() as session:
            _, _, part, reason = await self._lock_work(session, message, message_id)
            if reason is not None or part is None or part.stt_operation_name != expected:
                raise RuntimeError("Transcription operation changed before checkpoint")
            part.stt_operation_name = operation_name

    async def complete(
        self,
        message: TranscribePartMessage,
        *,
        message_id: int,
        result_ref: str,
        artifact: TranscriptionArtifact,
    ) -> TranscriptionCommitDecision:
        async with self._session_factory.begin() as session:
            _, run, part, reason = await self._lock_work(session, message, message_id)
            if reason not in {None, "already_completed"}:
                return TranscriptionCommitDecision(False, reason)

            assert part is not None
            matches = artifact.matches(
                pipeline_run_id=message.pipeline_run_id,
                audio_part_id=part.audio_part_id,
                part_index=part.part_index,
                start_ms=part.start_ms,
                end_ms=part.end_ms,
                stt_model_version=part.stt_model_version,
            )
            if reason == "already_completed":
                if part.result_ref != result_ref or not matches:
                    return TranscriptionCommitDecision(False, "completed_result_mismatch")
            else:
                if not matches:
                    raise ValueError("Transcription artifact identity mismatch")
                part.status = "COMPLETED"
                part.result_ref = result_ref
                part.failure_code = None
                part.completed_at = func.now()
                await session.flush()
                assert run is not None
                await self._stages.assemble_if_complete(session, run, message.trace_id)
        return TranscriptionCommitDecision(True, reason or "completed")

    @classmethod
    async def _lock_work(
        cls, session: AsyncSession, message: TranscribePartMessage, message_id: int,
    ) -> tuple[VideoModel | None, PipelineRunModel | None, PipelineAudioPartModel | None, str | None]:
        video = await session.get(VideoModel, message.video_id, with_for_update=True)
        run = await session.get(PipelineRunModel, message.pipeline_run_id, with_for_update=True)
        part = await session.get(PipelineAudioPartModel, message.audio_part_id, with_for_update=True)
        reason = cls._completion_rejection_reason(
            message,
            message_id=message_id,
            video_status=video.status if video is not None else None,
            run=run,
            part=part,
        )
        if reason == "video_deleting" and part is not None:
            part.status = "CANCELLED"
            part.cancelled_at = func.now()
        return video, run, part, reason

    async def fail(
        self,
        message: TranscribePartMessage,
        *,
        message_id: int,
        failure_code: str,
    ) -> bool:
        async with self._session_factory.begin() as session:
            video, run, part, reason = await self._lock_work(session, message, message_id)
            if reason is not None:
                return False
            assert video is not None and run is not None and part is not None
            failed_at = await session.scalar(select(func.now()))
            part.status = "FAILED"
            part.failure_code = failure_code
            part.failed_at = failed_at
            await PipelineWorkRepository.fail_run(
                session, video, run,
                stage="TRANSCRIBE_PART", failure_code=failure_code, trace_id=message.trace_id,
            )
        return True

    @staticmethod
    def _completion_rejection_reason(
        message: TranscribePartMessage,
        *,
        message_id: int,
        video_status: str | None,
        run: PipelineRunModel | None,
        part: PipelineAudioPartModel | None,
    ) -> str | None:
        if video_status is None:
            return "video_not_found"
        if run is None or not run.is_active or run.video_id != message.video_id:
            return "inactive_pipeline_run"
        if (
            part is None
            or part.pipeline_run_id != message.pipeline_run_id
            or part.part_index != message.part_index
            or part.stt_model_version != message.stt_model_version
        ):
            return "work_not_found"
        if part.message_id != message_id:
            return "stale_message_id"
        if part.status == "COMPLETED" and part.result_ref is not None:
            return "already_completed"
        if part.status != "RUNNING":
            return "terminal_or_not_running"
        if video_status == "DELETING":
            return "video_deleting"
        return None
