from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.infra.db.models import (
    ChunkModel,
    PipelineAudioPartModel,
    PipelineChunkWorkModel,
    PipelineEmbeddingBatchModel,
    PipelineRunModel,
    VectorIndexEntryModel,
    VideoModel,
)
from src.infra.db.pipeline_work_repository import PipelineWorkRepository
from src.schemas.messages import EmbedBatchMessage
from src.services.embedding_service import (
    EmbeddingBatchInput,
    EmbeddingChunkInput,
    EmbeddingCommitDecision,
)


@dataclass(frozen=True, slots=True)
class _ChunkState:
    work: PipelineChunkWorkModel
    run: PipelineRunModel
    video: VideoModel
    chunk: ChunkModel


async def lock_batch_videos(session: AsyncSession, batch_id: UUID) -> dict[UUID, str]:
    rows = await session.execute(
        select(VideoModel.id, VideoModel.status)
        .join(PipelineRunModel, PipelineRunModel.video_id == VideoModel.id)
        .join(
            PipelineChunkWorkModel,
            PipelineChunkWorkModel.pipeline_run_id == PipelineRunModel.id,
        )
        .where(PipelineChunkWorkModel.embedding_batch_id == batch_id)
        .order_by(VideoModel.id)
        .with_for_update(of=VideoModel)
    )
    return dict(rows.all())


class SqlAlchemyEmbeddingRepository:
    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        self._session_factory = session_factory

    async def load_input(
        self,
        message: EmbedBatchMessage,
        *,
        message_id: int,
    ) -> EmbeddingBatchInput | None:
        async with self._session_factory() as session:
            async with session.begin():
                await lock_batch_videos(session, message.batch_id)
                batch = await session.get(
                    PipelineEmbeddingBatchModel,
                    message.batch_id,
                    with_for_update=True,
                )
                if not self._batch_matches(message, message_id, batch):
                    return None
                assert batch is not None
                chunks = await self._load_executable_chunks(session, message, batch)
                if not chunks:
                    batch.status = "CANCELLED"
                    batch.cancelled_at = func.now()
                    return None
                return EmbeddingBatchInput(
                    batch_id=batch.batch_id,
                    model_version=batch.embedding_model_version,
                    index_name=batch.index_name,
                    chunks=chunks,
                )

    async def complete(
        self,
        message: EmbedBatchMessage,
        *,
        message_id: int,
        input_record: EmbeddingBatchInput,
        vectors: list[list[float]],
    ) -> EmbeddingCommitDecision:
        async with self._session_factory.begin() as session:
            await self._lock_videos(session, input_record)
            batch = await session.get(
                PipelineEmbeddingBatchModel,
                message.batch_id,
                with_for_update=True,
            )
            if not self._batch_matches(message, message_id, batch):
                return EmbeddingCommitDecision(False, "stale_batch", 0, 0, ())
            assert batch is not None
            stored_count, touched_runs = await self._store_batch_results(
                session,
                message,
                input_record,
                vectors,
            )
            self._finish_batch(batch, stored_count=stored_count)
            await session.flush()
            completed_videos = await self._mark_completed_videos(
                session,
                touched_runs,
            )
        discarded_count = len(input_record.chunks) - stored_count
        return EmbeddingCommitDecision(
            True,
            "completed",
            stored_count,
            discarded_count,
            tuple(completed_videos),
        )

    async def fail(
        self,
        message: EmbedBatchMessage,
        *,
        message_id: int,
        failure_code: str,
    ) -> bool:
        async with self._session_factory.begin() as session:
            await lock_batch_videos(session, message.batch_id)
            batch = await session.get(
                PipelineEmbeddingBatchModel,
                message.batch_id,
                with_for_update=True,
            )
            if not self._batch_matches(message, message_id, batch):
                return False
            assert batch is not None
            failed_at = await session.scalar(select(func.now()))
            batch.status = "FAILED"
            batch.failure_code = failure_code
            batch.failed_at = failed_at
            await self._mark_batch_work_failed(
                session,
                message,
                batch,
                failure_code=failure_code,
                failed_at=failed_at,
            )
            await session.flush()
        return True

    async def _store_batch_results(
        self,
        session: AsyncSession,
        message: EmbedBatchMessage,
        input_record: EmbeddingBatchInput,
        vectors: list[list[float]],
    ) -> tuple[int, dict[UUID, tuple[PipelineRunModel, VideoModel]]]:
        stored_count = 0
        touched_runs: dict[UUID, tuple[PipelineRunModel, VideoModel]] = {}
        states = await self._batch_states(session, message.batch_id)
        indexed = await self._lock_index_entries(session, input_record)
        for chunk_input, vector in zip(input_record.chunks, vectors, strict=True):
            state = states.get(chunk_input.chunk_work_id)
            if not self._can_store_result(message, input_record, chunk_input, state):
                self._cancel_running_work(state)
                continue
            assert state is not None
            self._store_vector(
                session,
                state,
                existing=indexed.get(state.chunk.id),
                index_name=input_record.index_name,
                model_version=input_record.model_version,
                vector=vector,
            )
            state.work.embedding_status = "COMPLETED"
            state.work.embedding_failure_code = None
            state.work.embedding_completed_at = func.now()
            touched_runs[state.run.id] = (state.run, state.video)
            stored_count += 1
        return stored_count, touched_runs

    @staticmethod
    def _finish_batch(
        batch: PipelineEmbeddingBatchModel,
        *,
        stored_count: int,
    ) -> None:
        finished_at = func.now()
        if stored_count:
            batch.status = "COMPLETED"
            batch.completed_at = finished_at
            return
        batch.status = "CANCELLED"
        batch.cancelled_at = finished_at

    async def _mark_completed_videos(
        self,
        session: AsyncSession,
        touched_runs: dict[UUID, tuple[PipelineRunModel, VideoModel]],
    ) -> list[tuple[UUID, UUID]]:
        completed: list[tuple[UUID, UUID]] = []
        for run, video in touched_runs.values():
            if not await self._is_video_complete(session, run, video):
                continue
            run.status = "COMPLETED"
            run.is_active = False
            video.status = "READY"
            video.failed_stage = None
            video.failure_code = None
            video.failure_trace_id = None
            video.processing_claimed_at = None
            completed.append((video.id, run.id))
        return completed

    async def _mark_batch_work_failed(
        self,
        session: AsyncSession,
        message: EmbedBatchMessage,
        batch: PipelineEmbeddingBatchModel,
        *,
        failure_code: str,
        failed_at: datetime,
    ) -> None:
        failed_runs: dict[UUID, _ChunkState] = {}
        states = await self._batch_states(session, batch.batch_id)
        for chunk_work_id in self._chunk_work_ids(batch):
            state = states.get(chunk_work_id)
            if state is None or state.work.embedding_status != "RUNNING":
                continue
            state.work.embedding_status = "FAILED"
            state.work.embedding_failure_code = failure_code
            state.work.embedding_failed_at = failed_at
            if state.video.status == "DELETING" or not state.run.is_active:
                continue
            failed_runs[state.run.id] = state
        for state in failed_runs.values():
            await PipelineWorkRepository.fail_run(
                session, state.video, state.run,
                stage="EMBED_BATCH", failure_code=failure_code, trace_id=message.trace_id,
            )

    async def _load_executable_chunks(
        self,
        session: AsyncSession,
        message: EmbedBatchMessage,
        batch: PipelineEmbeddingBatchModel,
    ) -> tuple[EmbeddingChunkInput, ...]:
        chunks: list[EmbeddingChunkInput] = []
        states = await self._batch_states(session, batch.batch_id)
        for chunk_work_id in self._chunk_work_ids(batch):
            state = states.get(chunk_work_id)
            if state is None:
                raise RuntimeError(f"Embedding chunk state missing: {chunk_work_id}")
            if not self._state_is_executable(message, state):
                self._cancel_running_work(state)
                continue
            chunks.append(
                EmbeddingChunkInput(
                    chunk_work_id=state.work.chunk_work_id,
                    chunk_id=state.chunk.id,
                    pipeline_run_id=state.run.id,
                    video_id=state.video.id,
                    enriched_text=state.chunk.enriched_text,
                )
            )
        return tuple(chunks)

    @staticmethod
    async def _batch_states(session: AsyncSession, batch_id: UUID) -> dict[UUID, _ChunkState]:
        # The caller already locked the participating videos in UUID order.
        rows = await session.execute(
            select(PipelineChunkWorkModel, PipelineRunModel, VideoModel, ChunkModel)
            .select_from(PipelineChunkWorkModel)
            .join(PipelineRunModel, PipelineRunModel.id == PipelineChunkWorkModel.pipeline_run_id)
            .join(VideoModel, VideoModel.id == PipelineRunModel.video_id)
            .join(ChunkModel, ChunkModel.id == PipelineChunkWorkModel.chunk_id)
            .where(PipelineChunkWorkModel.embedding_batch_id == batch_id)
            .order_by(PipelineChunkWorkModel.chunk_work_id)
            .with_for_update(of=(PipelineRunModel, PipelineChunkWorkModel))
        )
        return {work.chunk_work_id: _ChunkState(work, run, video, chunk) for work, run, video, chunk in rows}

    @staticmethod
    def _batch_matches(
        message: EmbedBatchMessage,
        message_id: int,
        batch: PipelineEmbeddingBatchModel | None,
    ) -> bool:
        return bool(
            batch is not None
            and batch.message_id == message_id
            and batch.status == "RUNNING"
            and batch.embedding_model_version == message.embedding_model_version
            and batch.index_name == message.index_name
        )

    @staticmethod
    def _state_is_executable(
        message: EmbedBatchMessage,
        state: _ChunkState,
    ) -> bool:
        return (
            state.video.status != "DELETING"
            and state.run.is_active
            and state.work.pipeline_run_id == state.run.id
            and state.work.embedding_batch_id == message.batch_id
            and state.work.embedding_status == "RUNNING"
            and state.work.embedding_model_version == message.embedding_model_version
            and state.work.index_name == message.index_name
            and state.work.chunk_id == state.chunk.id
        )

    @staticmethod
    def _can_store_result(
        message: EmbedBatchMessage,
        input_record: EmbeddingBatchInput,
        chunk_input: EmbeddingChunkInput,
        state: _ChunkState | None,
    ) -> bool:
        return bool(
            state is not None
            and SqlAlchemyEmbeddingRepository._state_is_executable(message, state)
            and state.work.chunk_id == chunk_input.chunk_id
            and state.work.pipeline_run_id == chunk_input.pipeline_run_id
            and state.video.id == chunk_input.video_id
            and input_record.model_version == state.work.embedding_model_version
            and input_record.index_name == state.work.index_name
        )

    @staticmethod
    def _cancel_running_work(state: _ChunkState | None) -> None:
        if state is None or state.work.embedding_status != "RUNNING":
            return
        if state.video.status == "DELETING" or not state.run.is_active:
            state.work.embedding_status = "CANCELLED"
            state.work.embedding_cancelled_at = func.now()

    @staticmethod
    async def _lock_index_entries(
        session: AsyncSession, input_record: EmbeddingBatchInput,
    ) -> dict[UUID, tuple[UUID, UUID, UUID | None, str]]:
        entry = VectorIndexEntryModel
        rows = await session.execute(
            select(entry.chunk_id, entry.video_id, entry.user_id, entry.project_id, entry.embedding_model_version)
            .where(entry.index_name == input_record.index_name,
                   entry.chunk_id.in_([chunk.chunk_id for chunk in input_record.chunks]))
            .order_by(entry.chunk_id)
            .with_for_update()
        )
        return {row.chunk_id: (row.video_id, row.user_id, row.project_id, row.embedding_model_version) for row in rows}

    @staticmethod
    def _store_vector(
        session: AsyncSession,
        state: _ChunkState,
        *,
        existing: tuple[UUID, UUID, UUID | None, str] | None,
        index_name: str,
        model_version: str,
        vector: list[float],
    ) -> None:
        if existing is None:
            session.add(
                VectorIndexEntryModel(
                    index_name=index_name,
                    chunk_id=state.chunk.id,
                    user_id=state.video.user_id,
                    project_id=state.video.project_id,
                    video_id=state.video.id,
                    embedding_vector=vector,
                    embedding_model_version=model_version,
                )
            )
            return
        video = state.video
        if existing[:3] != (video.id, video.user_id, video.project_id):
            raise RuntimeError("Existing vector belongs to another video or project")
        if existing[3] != model_version:
            raise RuntimeError(
                "Existing vector model version does not match embedding batch"
            )

    @staticmethod
    async def _is_video_complete(
        session: AsyncSession,
        run: PipelineRunModel,
        video: VideoModel,
    ) -> bool:
        if not SqlAlchemyEmbeddingRepository._run_state_is_complete(run, video):
            return False
        part = PipelineAudioPartModel
        work = PipelineChunkWorkModel
        vector = VectorIndexEntryModel
        parts_complete = (
            select(and_(
                func.count() == run.total_part_count,
                func.count().filter(part.status == "COMPLETED") == run.total_part_count,
            ))
            .select_from(part)
            .where(part.pipeline_run_id == run.id)
            .scalar_subquery()
        )
        vectors_complete = (
            select(and_(
                func.count() == run.next_chunk_index,
                func.count(vector.chunk_id).filter(
                    work.enrichment_status == "COMPLETED", work.embedding_status == "COMPLETED",
                ) == run.next_chunk_index,
            ))
            .select_from(work)
            .outerjoin(vector, and_(
                vector.video_id == video.id,
                vector.chunk_id == work.chunk_id,
                vector.index_name == work.index_name,
                vector.embedding_model_version == work.embedding_model_version,
            ))
            .where(work.pipeline_run_id == run.id)
            .scalar_subquery()
        )
        return bool(await session.scalar(select(and_(parts_complete, vectors_complete))))

    @staticmethod
    def _run_state_is_complete(
        run: PipelineRunModel,
        video: VideoModel,
    ) -> bool:
        if (
            video.status in {"DELETING", "FAILED"}
            or not run.is_active
            or run.status != "RUNNING"
            or run.failure_code is not None
            or not run.normalization_completed
            or run.normalization_status != "COMPLETED"
            or not run.transcript_completed
            or not run.assembly_completed
            or not run.total_part_count
            or not run.next_chunk_index
            or run.next_part_index != run.total_part_count
            or bool(run.pending_words)
            or bool(run.chunk_buffer)
        ):
            return False
        return True

    @staticmethod
    async def _lock_videos(
        session: AsyncSession,
        input_record: EmbeddingBatchInput,
    ) -> None:
        video_ids = sorted({chunk.video_id for chunk in input_record.chunks})
        if video_ids:
            await session.execute(
                select(VideoModel.id)
                .where(VideoModel.id.in_(video_ids))
                .order_by(VideoModel.id)
                .with_for_update()
            )

    @staticmethod
    def _chunk_work_ids(batch: PipelineEmbeddingBatchModel) -> list[UUID]:
        return [UUID(value) for value in batch.chunk_work_ids]
