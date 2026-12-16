# queue에서 꺼낸 메세지 사용 가능을 판정

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.infra.db.embedding_repository import lock_batch_videos
from src.infra.db.models import (
    PipelineAudioPartModel,
    PipelineChunkWorkModel,
    PipelineEmbeddingBatchModel,
    PipelineRunModel,
    VideoModel,
)
from src.schemas.messages import (
    AssembleChunksMessage,
    EmbedBatchMessage,
    EnrichChunkMessage,
    NormalizeVideoMessage,
    StageMessage,
    TranscribePartMessage,
)

# 메세지 통과기준
EXECUTABLE_STATUSES = frozenset({"DISPATCHED", "RUNNING"})


@dataclass(frozen=True, slots=True)
class StageMessageDecision:
    should_execute: bool
    reason: str
    state_changed_at: datetime | None = None


class SqlAlchemyStageMessageClaimer:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def claim_for_execution(
        self,
        message: StageMessage,
        message_id: int,
    ) -> StageMessageDecision:
        async with self._session_factory.begin() as session:
            if isinstance(message, EmbedBatchMessage):
                return await self._claim_embedding_batch(session, message, message_id)
            if isinstance(message, AssembleChunksMessage):
                run = await session.get(PipelineRunModel, message.pipeline_run_id)
                if run is None or run.video_id != message.video_id or not run.is_active:
                    return StageMessageDecision(False, "inactive_pipeline_run")
                if run.assembly_completed or not run.normalization_completed:
                    return StageMessageDecision(False, "assembly_not_pending")
                return StageMessageDecision(True, "executable")
            status = await self._lock_video_status(session, message.video_id)
            return await self._inspect_video_work(session, message, message_id, status)

    async def cancel_if_deleting(self, message: StageMessage, message_id: int) -> None:
        """Close a skipped delivery if deletion started after it was claimed."""
        if isinstance(message, (EmbedBatchMessage, AssembleChunksMessage)):
            return
        async with self._session_factory.begin() as session:
            status = await self._lock_video_status(session, message.video_id)
            if status == "DELETING":
                await self._inspect_video_work(session, message, message_id, status)

    async def _inspect_video_work(
        self,
        session: AsyncSession,
        message: NormalizeVideoMessage | TranscribePartMessage | EnrichChunkMessage,
        message_id: int,
        status: str | None,
    ) -> StageMessageDecision:
        if status is None:
            return StageMessageDecision(False, "video_not_found")
        if isinstance(message, NormalizeVideoMessage):
            return await self._claim_normalization(session, message, message_id, status)
        if isinstance(message, TranscribePartMessage):
            return await self._claim_transcription(session, message, message_id, status)
        return await self._claim_enrichment(session, message, message_id, status)

    async def _claim_normalization(
        self,
        session: AsyncSession,
        message: NormalizeVideoMessage,
        message_id: int,
        video_status: str,
    ) -> StageMessageDecision:
        run = await session.get(
            PipelineRunModel,
            message.pipeline_run_id,
            with_for_update=True,
        )
        if run is None or run.video_id != message.video_id:
            return StageMessageDecision(False, "work_not_found")
        if not run.is_active:
            return StageMessageDecision(False, "inactive_pipeline_run")
        if run.normalization_message_id != message_id:
            return StageMessageDecision(False, "stale_message_id")
        if run.normalization_status not in EXECUTABLE_STATUSES:
            return StageMessageDecision(False, "terminal_or_not_dispatched")
        if video_status == "DELETING":
            run.normalization_status = "CANCELLED"
            run.normalization_cancelled_at = func.now()
            return StageMessageDecision(False, "video_deleting")
        if run.normalization_status == "DISPATCHED":
            started_at = await session.scalar(select(func.now()))
            run.normalization_status = "RUNNING"
            run.normalization_started_at = started_at
        else:
            started_at = run.normalization_started_at
        return StageMessageDecision(True, "executable", started_at)

    async def _claim_transcription(
        self,
        session: AsyncSession,
        message: TranscribePartMessage,
        message_id: int,
        video_status: str,
    ) -> StageMessageDecision:
        run = await self._load_active_run(session, message.pipeline_run_id)
        if run is None or run.video_id != message.video_id:
            return StageMessageDecision(False, "inactive_pipeline_run")
        part = await session.get(
            PipelineAudioPartModel,
            message.audio_part_id,
            with_for_update=True,
        )
        if part is None or part.pipeline_run_id != message.pipeline_run_id:
            return StageMessageDecision(False, "work_not_found")
        if part.message_id != message_id:
            return StageMessageDecision(False, "stale_message_id")
        if part.status not in EXECUTABLE_STATUSES:
            return StageMessageDecision(False, "terminal_or_not_dispatched")
        if video_status == "DELETING":
            part.status = "CANCELLED"
            part.cancelled_at = func.now()
            return StageMessageDecision(False, "video_deleting")
        if part.status == "DISPATCHED":
            started_at = await session.scalar(select(func.now()))
            part.status = "RUNNING"
            part.started_at = started_at
        else:
            started_at = part.started_at
        return StageMessageDecision(True, "executable", started_at)

    async def _claim_enrichment(
        self,
        session: AsyncSession,
        message: EnrichChunkMessage,
        message_id: int,
        video_status: str,
    ) -> StageMessageDecision:
        run = await self._load_active_run(session, message.pipeline_run_id)
        if run is None or run.video_id != message.video_id:
            return StageMessageDecision(False, "inactive_pipeline_run")
        chunk = await session.get(
            PipelineChunkWorkModel,
            message.chunk_work_id,
            with_for_update=True,
        )
        if chunk is None or chunk.pipeline_run_id != message.pipeline_run_id:
            return StageMessageDecision(False, "work_not_found")
        if chunk.enrichment_message_id != message_id:
            return StageMessageDecision(False, "stale_message_id")
        if chunk.enrichment_status not in EXECUTABLE_STATUSES:
            return StageMessageDecision(False, "terminal_or_not_dispatched")
        if video_status == "DELETING":
            chunk.enrichment_status = "CANCELLED"
            chunk.enrichment_cancelled_at = func.now()
            return StageMessageDecision(False, "video_deleting")
        if chunk.enrichment_status == "DISPATCHED":
            started_at = await session.scalar(select(func.now()))
            chunk.enrichment_status = "RUNNING"
            chunk.enrichment_started_at = started_at
        else:
            started_at = chunk.enrichment_started_at
        return StageMessageDecision(True, "executable", started_at)

    async def _claim_embedding_batch(
        self,
        session: AsyncSession,
        message: EmbedBatchMessage,
        message_id: int,
    ) -> StageMessageDecision:
        videos = await lock_batch_videos(session, message.batch_id)
        if not videos:
            return StageMessageDecision(False, "work_not_found")
        run_rows = (await session.execute(
            select(PipelineRunModel.id, PipelineRunModel.is_active, PipelineRunModel.video_id)
            .join(PipelineChunkWorkModel, PipelineChunkWorkModel.pipeline_run_id == PipelineRunModel.id)
            .where(PipelineChunkWorkModel.embedding_batch_id == message.batch_id)
            .order_by(PipelineRunModel.id)
            .with_for_update(of=PipelineRunModel)
        )).all()
        batch = await session.get(PipelineEmbeddingBatchModel, message.batch_id, with_for_update=True)
        if batch is None:
            return StageMessageDecision(False, "work_not_found")
        if batch.message_id != message_id:
            return StageMessageDecision(False, "stale_message_id")
        if batch.status not in EXECUTABLE_STATUSES:
            return StageMessageDecision(False, "terminal_or_not_dispatched")

        executable_run_ids, excluded = self._partition_embedding_runs(videos, run_rows)
        await self._cancel_excluded_embedding_work(session, batch.batch_id, excluded)
        if not executable_run_ids:
            batch.status = "CANCELLED"
            batch.cancelled_at = func.now()
            return StageMessageDecision(False, "no_executable_batch_work")
        if batch.status == "DISPATCHED":
            started_at = await session.scalar(select(func.now()))
            batch.status = "RUNNING"
            batch.started_at = started_at
            await session.execute(
                update(PipelineChunkWorkModel)
                .where(
                    PipelineChunkWorkModel.embedding_batch_id == batch.batch_id,
                    PipelineChunkWorkModel.pipeline_run_id.in_(executable_run_ids),
                    PipelineChunkWorkModel.embedding_status == "DISPATCHED",
                )
                .values(
                    embedding_status="RUNNING",
                    embedding_started_at=started_at,
                )
            )
        else:
            started_at = batch.started_at
        return StageMessageDecision(True, "executable", started_at)

    @staticmethod
    def _partition_embedding_runs(
        video_statuses: dict[UUID, str],
        run_rows,
    ) -> tuple[set[UUID], set[UUID]]:
        executable_run_ids = {
            run_id
            for run_id, is_active, video_id in run_rows
            if is_active
            and video_statuses.get(video_id) not in {None, "DELETING"}
        }
        all_run_ids = {run_id for run_id, _, _ in run_rows}
        return executable_run_ids, all_run_ids - executable_run_ids

    @staticmethod
    async def _cancel_excluded_embedding_work(
        session: AsyncSession,
        batch_id: UUID,
        excluded_run_ids: set[UUID],
    ) -> None:
        if not excluded_run_ids:
            return
        await session.execute(
            update(PipelineChunkWorkModel)
            .where(
                PipelineChunkWorkModel.embedding_batch_id == batch_id,
                PipelineChunkWorkModel.pipeline_run_id.in_(excluded_run_ids),
                PipelineChunkWorkModel.embedding_status.in_(
                    ("READY", "DISPATCHED", "RUNNING")
                ),
            )
            .values(
                embedding_status="CANCELLED",
                embedding_cancelled_at=func.now(),
            )
        )

    @staticmethod
    async def _load_active_run(
        session: AsyncSession,
        pipeline_run_id: UUID,
    ) -> PipelineRunModel | None:
        run = await session.get(
            PipelineRunModel,
            pipeline_run_id,
            with_for_update=True,
        )
        if run is None or not run.is_active:
            return None
        return run

    @staticmethod
    async def _lock_video_status(
        session: AsyncSession,
        video_id: UUID,
    ) -> str | None:
        return await session.scalar(
            select(VideoModel.status)
            .where(VideoModel.id == video_id)
            .with_for_update()
        )
