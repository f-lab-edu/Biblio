from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.infra.db.models import PipelineAudioPartModel, PipelineRunModel, VideoModel
from src.infra.db.pipeline_dispatch_unit_of_work import (
    SqlAlchemyPipelineDispatchUnitOfWork,
    TransactionBoundPublisher,
)
from src.infra.db.pipeline_work_repository import PipelineWorkRepository
from src.schemas.messages import TranscribePartMessage
from src.services.pipeline_work_scheduler import PipelineWorkScheduler
from src.services.transcription_artifact import TranscriptionArtifact


@dataclass(frozen=True, slots=True)
class TranscriptionInput:
    audio_gcs_path: str
    start_ms: int
    end_ms: int


@dataclass(frozen=True, slots=True)
class TranscriptionCommitDecision:
    accepted: bool
    reason: str


class TranscriptAssemblyBoundary(Protocol):
    async def advance(
        self,
        *,
        pipeline_run_id: UUID,
        trace_id: UUID,
    ) -> object: ...


class DeferredTranscriptAssemblyBoundary:
    async def advance(
        self,
        *,
        pipeline_run_id: UUID,
        trace_id: UUID,
    ) -> None:
        del pipeline_run_id, trace_id


class TranscriptionRepository:
    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        publisher: TransactionBoundPublisher,
        scheduler: PipelineWorkScheduler,
        stt_capacity: int,
        assembly_boundary: TranscriptAssemblyBoundary,
    ) -> None:
        self._session_factory = session_factory
        self._dispatch = SqlAlchemyPipelineDispatchUnitOfWork(
            session_factory, publisher,
        )
        self._scheduler = scheduler
        self._stt_capacity = stt_capacity
        self._assembly_boundary = assembly_boundary

    async def load_input(
        self,
        message: TranscribePartMessage,
        *,
        message_id: int,
    ) -> TranscriptionInput | None:
        async with self._session_factory() as session:
            video_status = await session.scalar(
                select(VideoModel.status).where(VideoModel.id == message.video_id)
            )
            run = await session.get(PipelineRunModel, message.pipeline_run_id)
            part = await session.get(PipelineAudioPartModel, message.audio_part_id)
            if (
                video_status in {None, "DELETING"}
                or run is None
                or not run.is_active
                or run.video_id != message.video_id
                or part is None
                or part.pipeline_run_id != message.pipeline_run_id
                or part.part_index != message.part_index
                or part.stt_model_version != message.stt_model_version
                or part.message_id != message_id
                or part.status != "RUNNING"
            ):
                return None
            return TranscriptionInput(
                audio_gcs_path=part.audio_gcs_path,
                start_ms=part.start_ms,
                end_ms=part.end_ms,
            )

    async def complete(
        self,
        message: TranscribePartMessage,
        *,
        message_id: int,
        result_ref: str,
        artifact: TranscriptionArtifact,
    ) -> TranscriptionCommitDecision:
        async with self._dispatch.begin("TRANSCRIBE_PART") as transaction:
            session = transaction.session
            _, _, part, reason = await self._lock_work(session, message, message_id)
            if reason not in {None, "already_completed"}:
                if (
                    reason == "video_deleting"
                    and part is not None
                    and part.pipeline_run_id == message.pipeline_run_id
                ):
                    part.status = "CANCELLED"
                    part.cancelled_at = func.now()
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
                await self._scheduler.dispatch_in_transaction(
                    transaction,
                    "TRANSCRIBE_PART",
                    self._stt_capacity,
                    trace_id=message.trace_id,
                )
        await self._assembly_boundary.advance(
            pipeline_run_id=message.pipeline_run_id,
            trace_id=message.trace_id,
        )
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
        return video, run, part, reason

    async def fail(
        self,
        message: TranscribePartMessage,
        *,
        message_id: int,
        failure_code: str,
    ) -> bool:
        async with self._dispatch.begin("NORMALIZE_VIDEO", "TRANSCRIBE_PART") as transaction:
            session = transaction.session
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
            await self._scheduler.dispatch_in_transaction(
                transaction,
                "TRANSCRIBE_PART",
                self._stt_capacity,
                trace_id=message.trace_id,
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
        if video_status == "DELETING":
            return "video_deleting"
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
        return None
