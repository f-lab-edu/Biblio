"""Publish only work made runnable by the current video transaction."""
from datetime import UTC, datetime
from typing import Protocol
from uuid import UUID, uuid4

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.infra.db.models import (
    PipelineAudioPartModel,
    PipelineChunkWorkModel,
    PipelineEmbeddingBatchModel,
    PipelineRunModel,
)
from src.schemas.messages import (
    AssembleChunksMessage,
    EmbedBatchMessage,
    EnrichChunkMessage,
    MessageType,
    NormalizeVideoMessage,
    TranscribePartMessage,
)


class TransactionBoundPublisher(Protocol):
    async def send(
        self, session: AsyncSession, queue_name: str, payload: dict[str, object],
    ) -> int: ...

    async def send_batch(
        self, session: AsyncSession, queue_name: str, payloads: list[dict[str, object]],
    ) -> list[int]: ...


class StagePublisher:
    """The caller holds the video and run locks until both changes commit."""

    def __init__(self, publisher: TransactionBoundPublisher, batch_size: int = 16):
        self._publisher = publisher
        self._batch_size = batch_size

    @staticmethod
    def _fields(stage: MessageType, trace_id: UUID, attempt: int = 1) -> dict:
        return dict(message_type=stage, payload_version="v1", trace_id=trace_id,
                    attempt=attempt, issued_at=datetime.now(UTC))

    async def _send(self, session: AsyncSession, message) -> int:
        return await self._publisher.send(
            session, message.message_type.value, message.model_dump(mode="json"),
        )

    async def normalize(self, session: AsyncSession, run: PipelineRunModel, trace_id: UUID) -> None:
        if run.normalization_status != "READY":
            return
        run.normalization_attempt_count += 1
        message = NormalizeVideoMessage(
            **self._fields(MessageType.NORMALIZE_VIDEO, trace_id, run.normalization_attempt_count),
            pipeline_run_id=run.id, video_id=run.video_id, pipeline_version=run.pipeline_version,
        )
        run.normalization_message_id = await self._send(session, message)
        run.normalization_status = "DISPATCHED"
        run.normalization_dispatched_at = func.now()

    async def transcribe(
        self, session: AsyncSession, video_id: UUID, part: PipelineAudioPartModel, trace_id: UUID,
    ) -> None:
        if part.status != "READY":
            return
        part.attempt_count += 1
        message = TranscribePartMessage(
            **self._fields(MessageType.TRANSCRIBE_PART, trace_id, part.attempt_count),
            pipeline_run_id=part.pipeline_run_id, video_id=video_id,
            audio_part_id=part.audio_part_id, part_index=part.part_index,
            stt_model_version=part.stt_model_version,
        )
        part.message_id = await self._send(session, message)
        part.status = "DISPATCHED"
        part.dispatched_at = func.now()

    async def assemble_if_complete(
        self, session: AsyncSession, run: PipelineRunModel, trace_id: UUID,
    ) -> None:
        if not run.normalization_completed or run.assembly_completed:
            return
        completed = await session.scalar(
            select(func.count()).select_from(PipelineAudioPartModel).where(
                PipelineAudioPartModel.pipeline_run_id == run.id,
                PipelineAudioPartModel.status == "COMPLETED",
            )
        )
        if completed == run.total_part_count:
            await self._send(session, AssembleChunksMessage(
                **self._fields(MessageType.ASSEMBLE_CHUNKS, trace_id),
                pipeline_run_id=run.id, video_id=run.video_id,
            ))

    async def enrich(
        self, session: AsyncSession, run: PipelineRunModel, trace_id: UUID,
    ) -> None:
        pending = list(await session.scalars(
            select(PipelineChunkWorkModel).where(
                PipelineChunkWorkModel.pipeline_run_id == run.id,
                PipelineChunkWorkModel.enrichment_status == "READY",
            ).order_by(PipelineChunkWorkModel.chunk_index)
        ))
        if not pending:
            return
        payloads = []
        for work in pending:
            work.enrichment_attempt_count += 1
            message = EnrichChunkMessage(
                **self._fields(MessageType.ENRICH_CHUNK, trace_id, work.enrichment_attempt_count),
                pipeline_run_id=run.id, video_id=run.video_id,
                chunk_work_id=work.chunk_work_id, chunk_index=work.chunk_index,
                chunking_version=work.chunking_version, stt_model_version=work.stt_model_version,
            )
            payloads.append(message.model_dump(mode="json"))
        receipts = await self._publisher.send_batch(session, MessageType.ENRICH_CHUNK.value, payloads)
        for work, receipt in zip(pending, receipts, strict=True):
            work.enrichment_message_id = receipt
            work.enrichment_status = "DISPATCHED"
            work.enrichment_dispatched_at = func.now()

    async def embed(
        self, session: AsyncSession, work: PipelineChunkWorkModel, trace_id: UUID,
    ) -> None:
        model = PipelineChunkWorkModel
        target = (
            model.pipeline_run_id == work.pipeline_run_id,
            model.embedding_model_version == work.embedding_model_version,
            model.index_name == work.index_name,
        )
        pending = list(await session.scalars(
            select(model).where(*target, model.embedding_status == "READY",
                                model.embedding_batch_id.is_(None)).order_by(model.chunk_index)
        ))
        more = await session.scalar(
            select(model.chunk_work_id).where(*target, model.enrichment_status != "COMPLETED").limit(1)
        )
        for start in range(0, len(pending), self._batch_size):
            members = pending[start:start + self._batch_size]
            if len(members) < self._batch_size and more is not None:
                break
            await self._batch(session, members, trace_id)

    async def _batch(
        self, session: AsyncSession, members: list[PipelineChunkWorkModel], trace_id: UUID,
    ) -> None:
        first = members[0]
        message = EmbedBatchMessage(
            **self._fields(MessageType.EMBED_BATCH, trace_id),
            batch_id=uuid4(), embedding_model_version=first.embedding_model_version,
            index_name=first.index_name,
        )
        receipt = await self._send(session, message)
        batch = PipelineEmbeddingBatchModel(
            batch_id=message.batch_id, chunk_work_ids=[str(item.chunk_work_id) for item in members],
            embedding_model_version=message.embedding_model_version, index_name=message.index_name,
            status="DISPATCHED", attempt_count=1, message_id=receipt,
            ready_at=func.now(), dispatched_at=func.now(),
        )
        session.add(batch)
        await session.flush()
        for item in members:
            item.embedding_batch_id = batch.batch_id
            item.embedding_status = "DISPATCHED"
            item.embedding_attempt_count += 1
            item.embedding_dispatched_at = func.now()
