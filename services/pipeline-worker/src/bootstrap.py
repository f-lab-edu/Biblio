"""Production dependency assembly for the pipeline worker.

Builds all real adapters, repositories, use cases, and the consumer,
then runs the selected queues until shutdown or loss of the owning session.
"""

import asyncio
import signal
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import cached_property
from typing import Any

from sqlalchemy import event
from sqlalchemy.exc import DisconnectionError
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from src.config.settings import Settings
from src.infra.ai.embedding_client import EmbeddingClient
from src.infra.ai.gemini_vision_adapter import GeminiVisionAdapter
from src.infra.ai.google_stt_adapter import GoogleSTTAdapter
from src.infra.ai.stt_batch_callable import build_stt_callable
from src.infra.db.artifact_repository import ArtifactRepository
from src.infra.db.embedding_repository import SqlAlchemyEmbeddingRepository
from src.infra.db.enrichment_repository import SqlAlchemyEnrichmentRepository
from src.infra.db.normalization_repository import NormalizationRepository
from src.infra.db.pipeline_work_repository import PipelineWorkRepository
from src.infra.db.release_repository import ReleaseContextRepository
from src.infra.db.stage_message_guard import SqlAlchemyStageMessageClaimer
from src.infra.db.stage_publisher import TransactionBoundPublisher
from src.infra.db.transcript_assembly import TranscriptAssemblyCoordinator
from src.infra.db.transcription_repository import TranscriptionRepository
from src.infra.db.video_repository import VideoRepository
from src.infra.media.ffmpeg_client import FFmpegClient
from src.infra.media.youtube_downloader import YtDlpYoutubeDownloader
from src.infra.queue.broker import BrokerClient
from src.infra.queue.consumer import (
    MessageHandler,
    PipelineWorkerConsumer,
    StageDispatchContext,
    StageHandlerResult,
)
from src.infra.queue.inmemory_broker import InMemoryBrokerClient
from src.infra.queue.pgmq_client import PGMQBrokerClient
from src.infra.queue.transactional_pgmq import TransactionalPGMQPublisher
from src.infra.queue.worker_session import WorkerSession
from src.infra.storage.gcs_client import GCSStorageClient
from src.schemas.messages import (
    STAGE_MESSAGE_MODELS,
    AssembleChunksMessage,
    MessageEnvelope,
    MessageType,
    NormalizeVideoMessage,
)
from src.services.chunking_service import ChunkingService
from src.services.embedding_service import EmbeddingBatchService
from src.services.enrichment_service import EnrichmentService
from src.services.normalization_service import NormalizationService
from src.services.stage_delivery import execute_stage
from src.services.transcript_merge_service import TranscriptMergeService
from src.services.transcript_assembly_service import TranscriptAssemblyService
from src.services.transcription_service import TranscriptionService
from src.telemetry.performance_sampler import performance_sampler_coroutines
from src.usecases.delete_project import DeleteProjectUseCase
from src.usecases.delete_video import DeleteVideoUseCase
from src.usecases.start_pipeline import StartPipelineUseCase
from src.utils.logging import get_logger
from src.utils.workdir import WorkdirManager

QUEUE_NAMES = [mt.value for mt in MessageType]
STAGE_QUEUE_NAMES = [stage.value for stage in STAGE_MESSAGE_MODELS]


def global_limits(settings: Settings) -> tuple[tuple[str, int], ...]:
    return (
        (MessageType.PREPROCESS_REQUEST.value, settings.preprocess_concurrency),
        (MessageType.NORMALIZE_VIDEO.value, settings.normalization_concurrency),
        (MessageType.TRANSCRIBE_PART.value, settings.stt_part_concurrency),
        (MessageType.ASSEMBLE_CHUNKS.value, settings.assembly_concurrency),
        (MessageType.ENRICH_CHUNK.value, settings.enrichment_concurrency),
        (MessageType.EMBED_BATCH.value, settings.embedding_concurrency),
        (MessageType.DELETE_REQUEST.value, 1),
        (MessageType.PROJECT_DELETE_REQUEST.value, 1),
    )


def consumer_loop_specs(settings: Settings) -> tuple[tuple[str, int], ...]:
    return tuple(
        (queue, min(limit, settings.worker_local_concurrency))
        for queue, limit in global_limits(settings)
        if settings.worker_queues is None or queue in settings.worker_queues
    )


@dataclass(slots=True)
class ProductionContext:
    engine: AsyncEngine
    closers: tuple[Any, ...] = ()

    async def cleanup(self) -> None:
        await self.engine.dispose()
        for closer in self.closers:
            aclose = getattr(closer, "aclose", None)
            if aclose is not None:
                await aclose()


def _to_asyncpg_dsn(database_url: str) -> str:
    """Convert SQLAlchemy async DSN to plain asyncpg DSN."""
    if database_url.startswith("postgresql+asyncpg://"):
        return database_url.replace("postgresql+asyncpg://", "postgresql://", 1)
    return database_url


class WorkerHandlers:
    """Construct resources only for the queues served by this replica."""

    def __init__(
        self, settings: Settings, sessions: async_sessionmaker, publisher: TransactionBoundPublisher,
        context: ProductionContext,
    ) -> None:
        self.settings = settings
        self.sessions = sessions
        self.publisher = publisher
        self.context = context

    def build(self, specs: tuple[tuple[str, int], ...]) -> PipelineWorkerConsumer:
        factories = {
            MessageType.NORMALIZE_VIDEO: self._normalization,
            MessageType.TRANSCRIBE_PART: self._transcription,
            MessageType.ASSEMBLE_CHUNKS: self._assembly,
            MessageType.ENRICH_CHUNK: self._enrichment,
            MessageType.EMBED_BATCH: self._embedding,
            MessageType.PREPROCESS_REQUEST: self._preprocess,
            MessageType.DELETE_REQUEST: self._delete,
            MessageType.PROJECT_DELETE_REQUEST: self._delete_project,
        }
        return PipelineWorkerConsumer(
            {MessageType(name): factories[MessageType(name)]() for name, _ in specs},
            stage_message_claimer=SqlAlchemyStageMessageClaimer(self.sessions),
            max_interrupted_handoffs=self.settings.stage_max_interrupted_handoffs,
            envelope_failure_handler=self._fail_interrupted_envelope,
        )

    @cached_property
    def storage(self) -> GCSStorageClient:
        from google.cloud import storage as gcs_storage

        gcs_client = gcs_storage.Client(project=self.settings.gcp_project_id)
        return GCSStorageClient(
            bucket_factory=lambda: gcs_client.bucket(self.settings.gcs_video_bucket_name),
            bucket_name=self.settings.gcs_video_bucket_name,
        )

    @cached_property
    def videos(self) -> VideoRepository:
        return VideoRepository(self.sessions, self.settings.stale_processing_reclaim_sec)

    @cached_property
    def work(self) -> PipelineWorkRepository:
        return PipelineWorkRepository(self.sessions, self.publisher)

    @cached_property
    def delete_video(self) -> DeleteVideoUseCase:
        return DeleteVideoUseCase(
            video_repository=self.videos,
            artifact_repository=ArtifactRepository(self.sessions),
            storage_client=self.storage,
            pipeline_work_repository=self.work,
        )

    async def _fail_interrupted_envelope(
        self,
        envelope: MessageEnvelope,
        failure_code: str,
    ) -> bool:
        """Return False while any video still has a fresh processing claim."""
        if not envelope.is_preprocess or not envelope.video_ids:
            return True
        resolved = True
        for video_id in envelope.video_ids:
            video = await self.videos.get_video(video_id)
            if self._has_fresh_processing_claim(video):
                resolved = False
            elif self._is_failable_after_interruption(video):
                await self.videos.set_failed(
                    video_id,
                    failed_stage="DOWNLOAD",
                    failure_code=failure_code,
                    failure_trace_id=envelope.trace_id,
                    expected_status=video.status,
                )
        return resolved

    def _has_fresh_processing_claim(self, video: Any) -> bool:
        return (
            video is not None
            and video.status == "PROCESSING"
            and not self._is_failable_after_interruption(video)
        )

    def _is_failable_after_interruption(self, video: Any) -> bool:
        if video is None:
            return False
        if video.status in {"PENDING", "UPLOADED"}:
            return True
        if video.status != "PROCESSING":
            return False
        claimed_at = getattr(video, "processing_claimed_at", None)
        stale_cutoff = datetime.now(UTC) - timedelta(
            seconds=self.settings.stale_processing_reclaim_sec
        )
        return claimed_at is None or claimed_at < stale_cutoff

    def _delete(self) -> MessageHandler:
        return lambda envelope: self.delete_video.execute(
            video_ids=[str(key) for key in envelope.video_ids], trace_id=str(envelope.trace_id),
        )

    def _delete_project(self) -> MessageHandler:
        delete = DeleteProjectUseCase(
            video_repository=self.videos, delete_video_use_case=self.delete_video,
            session_factory=self.sessions,
        )
        return lambda envelope: delete.execute(
            project_id=str(envelope.project_id), trace_id=str(envelope.trace_id),
        )

    def _preprocess(self) -> MessageHandler:
        youtube_downloader = YtDlpYoutubeDownloader(
            max_duration_sec=self.settings.youtube_max_duration_sec,
            max_filesize_bytes=self.settings.youtube_max_filesize_bytes,
            max_height=self.settings.youtube_max_height,
            timeout_sec=self.settings.download_timeout_sec,
            proxy_url=self.settings.youtube_proxy_url,
        )
        start = StartPipelineUseCase(
            video_repository=self.videos, work_repository=self.work, storage=self.storage,
            youtube_downloader=youtube_downloader, workdirs=WorkdirManager(),
            delete_video=self.delete_video, pipeline_version=self.settings.pipeline_version,
        )

        async def preprocess(envelope: MessageEnvelope) -> None:
            for video_id in envelope.video_ids or ():
                await start.execute(video_id=str(video_id), trace_id=str(envelope.trace_id))

        return preprocess

    def _normalization(self) -> MessageHandler:
        normalization_repository = NormalizationRepository(
            session_factory=self.sessions,
            publisher=self.publisher,
        )
        normalization_service = NormalizationService(
            media=FFmpegClient(),
            storage=self.storage,
            repository=normalization_repository,
            workdirs=WorkdirManager(),
            part_duration_ms=self.settings.audio_part_duration_sec * 1000,
            overlap_ms=self.settings.audio_part_overlap_sec * 1000,
            frame_interval_ms=self.settings.frame_candidate_interval_sec * 1000,
            frame_max_width=self.settings.frame_candidate_max_width,
            frame_extraction_concurrency=self.settings.frame_extraction_concurrency,
            stt_model_version=self.settings.stt_model_version or "chirp_2",
            signed_url_ttl_sec=self.settings.normalization_signed_url_ttl_sec,
        )

        async def normalize_video(context: StageDispatchContext) -> StageHandlerResult:
            message = context.message
            if not isinstance(message, NormalizeVideoMessage):
                raise TypeError("NORMALIZE_VIDEO handler received a different message type")
            return await execute_stage(
                context,
                max_delivery_attempts=self.settings.stage_max_delivery_attempts,
                max_interrupted_handoffs=self.settings.stage_max_interrupted_handoffs,
                execute=lambda: normalization_service.execute(message),
                fail=normalization_repository.fail,
            )

        return normalize_video

    def _transcription(self) -> MessageHandler:
        stt_callable = build_stt_callable(
            project_id=self.settings.gcp_project_id,
            location=self.settings.stt_location,
            recognizer=self.settings.stt_recognizer,
            model=self.settings.stt_model_version or "chirp_2",
            submit_timeout_sec=self.settings.stt_submit_timeout_sec,
            operation_timeout_sec=self.settings.stt_operation_timeout_sec,
        )
        stt_adapter = GoogleSTTAdapter(
            client=stt_callable,
            max_retries=self.settings.max_retries,
        )
        transcription_repository = TranscriptionRepository(
            session_factory=self.sessions,
            publisher=self.publisher,
        )
        transcription_service = TranscriptionService(
            repository=transcription_repository,
            storage=self.storage,
            stt=stt_adapter,
            max_delivery_attempts=self.settings.stage_max_delivery_attempts,
            max_interrupted_handoffs=self.settings.stage_max_interrupted_handoffs,
            part_duration_ms=self.settings.audio_part_duration_sec * 1000,
            overlap_ms=self.settings.audio_part_overlap_sec * 1000,
        )
        return transcription_service.execute

    def _assembly(self) -> MessageHandler:
        chunking_service = ChunkingService(
            max_tokens=self.settings.chunk_max_tokens,
            overlap_sentences=self.settings.chunk_overlap_sentences,
        )
        assembly_boundary = TranscriptAssemblyCoordinator(
            session_factory=self.sessions,
            storage=self.storage,
            publisher=self.publisher,
            service=TranscriptAssemblyService(
                merge_service=TranscriptMergeService(),
                chunking_service=chunking_service,
            ),
            target_provider=ReleaseContextRepository(self.sessions),
            fallback_embedding_model_version=self.settings.embedding_model_version,
            max_attempts=self.settings.stage_max_delivery_attempts,
        )

        async def assemble_chunks(context: StageDispatchContext) -> StageHandlerResult:
            message = context.message
            if not isinstance(message, AssembleChunksMessage):
                raise TypeError("ASSEMBLE_CHUNKS handler received a different message type")

            async def run_assembly() -> StageHandlerResult:
                decision = await assembly_boundary.advance(
                    pipeline_run_id=message.pipeline_run_id,
                    trace_id=message.trace_id,
                )
                if decision.reason == "failed":
                    return StageHandlerResult("FAILED", reason=decision.reason)
                return StageHandlerResult(
                    "SUCCEEDED" if decision.advanced else "SKIPPED",
                    reason=decision.reason,
                )

            return await execute_stage(
                context,
                max_delivery_attempts=self.settings.stage_max_delivery_attempts,
                max_interrupted_handoffs=self.settings.stage_max_interrupted_handoffs,
                execute=run_assembly,
                fail=assembly_boundary.fail,
            )

        return assemble_chunks

    def _enrichment(self) -> MessageHandler:
        vision_adapter = GeminiVisionAdapter(
            project_id=self.settings.gcp_project_id,
            location=self.settings.vision_location,
            model=self.settings.vision_model,
            timeout_sec=self.settings.vision_timeout_sec,
            max_output_tokens=self.settings.vision_max_output_tokens,
        )
        self.context.closers += (vision_adapter,)
        enrichment_repository = SqlAlchemyEnrichmentRepository(
            session_factory=self.sessions,
            publisher=self.publisher,
            embedding_batch_size=self.settings.embedding_batch_size,
        )
        enrichment_service = EnrichmentService(
            repository=enrichment_repository,
            storage=self.storage,
            vision=vision_adapter,
            vision_max_retries=self.settings.max_retries,
            max_delivery_attempts=self.settings.stage_max_delivery_attempts,
            max_interrupted_handoffs=self.settings.stage_max_interrupted_handoffs,
        )
        return enrichment_service.execute

    def _embedding(self) -> MessageHandler:
        embedding_client = EmbeddingClient(
            base_url=self.settings.embedding_api_url,
            timeout_sec=self.settings.embedding_timeout_sec,
            max_retries=self.settings.max_retries,
            model_version=self.settings.embedding_model_version,
        )
        self.context.closers += (embedding_client,)
        embedding_repository = SqlAlchemyEmbeddingRepository(session_factory=self.sessions)
        embedding_service = EmbeddingBatchService(
            repository=embedding_repository,
            embedding=embedding_client,
            max_delivery_attempts=self.settings.stage_max_delivery_attempts,
            max_interrupted_handoffs=self.settings.stage_max_interrupted_handoffs,
        )
        return embedding_service.execute


async def create_production_bootstrap(settings: Settings) -> None:
    owner = None
    if settings.broker_type == "pgmq":
        owner = await WorkerSession.open(
            _to_asyncpg_dsn(settings.worker_owner_database_url or settings.database_url),
            dict(global_limits(settings)),
            db_budget=settings.worker_db_budget,
            pool_size=settings.worker_pool_size,
            tcp_keepalives_idle_sec=settings.worker_owner_tcp_keepalives_idle_sec,
            tcp_keepalives_interval_sec=settings.worker_owner_tcp_keepalives_interval_sec,
            tcp_keepalives_count=settings.worker_owner_tcp_keepalives_count,
        )
    try:
        await _run_worker(settings, owner)
    finally:
        if owner is not None:
            await owner.close()


def build_worker_engine(url: str, pool_size: int) -> AsyncEngine:
    engine = create_async_engine(
        url, pool_size=pool_size, max_overflow=0,
        connect_args={"server_settings": {"application_name": "pipeline-orm"}},
    )

    @event.listens_for(engine.sync_engine, "checkout")
    def check_connection(connection, _record, _proxy) -> None:
        # asyncpg receives backend termination asynchronously, without a SQL ping per checkout.
        if connection.driver_connection.is_closed():
            raise DisconnectionError("Pipeline ORM connection closed")

    return engine


async def _run_worker(settings: Settings, owner: WorkerSession | None) -> None:
    engine = build_worker_engine(settings.database_url, settings.worker_pool_size)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    context = ProductionContext(engine)
    if owner is not None:
        broker = PGMQBrokerClient(owner)
        publisher = TransactionalPGMQPublisher()
    else:
        broker = InMemoryBrokerClient()
        publisher = broker
    try:
        specs = consumer_loop_specs(settings)
        consumer = WorkerHandlers(settings, sessions, publisher, context).build(specs)
        await _serve(settings, consumer, broker, owner, sessions)
    finally:
        await context.cleanup()


def _start_consumers(
    consumer: PipelineWorkerConsumer, broker: BrokerClient, consumer_specs: tuple[tuple[str, int], ...],
    poll_interval_sec: float, stop_event: asyncio.Event,
) -> list[asyncio.Task[None]]:
    return [
        asyncio.create_task(
            consumer.run_forever(
                broker,
                [queue_name],
                concurrency=concurrency,
                poll_interval_sec=poll_interval_sec,
                stop_event=stop_event,
            )
        )
        for queue_name, concurrency in consumer_specs
    ]


def _install_shutdown_signals(
    stop_event: asyncio.Event,
    graceful_shutdown: asyncio.Event | None = None,
) -> list[signal.Signals]:
    installed = []
    loop = asyncio.get_running_loop()

    def trigger_shutdown() -> None:
        if graceful_shutdown is not None:
            graceful_shutdown.set()
        stop_event.set()

    for shutdown_signal in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(shutdown_signal, trigger_shutdown)
            installed.append(shutdown_signal)
        except (NotImplementedError, RuntimeError):
            continue
    return installed


async def _release_owned_on_graceful_shutdown(
    pgmq_pool: WorkerSession | None,
    graceful_shutdown: asyncio.Event,
    log: Any,
) -> None:
    if not graceful_shutdown.is_set() or pgmq_pool is None or pgmq_pool.lost.is_set():
        return
    try:
        released = await pgmq_pool.release_owned()
        if released:
            log.info("released {} in-flight deliveries during graceful shutdown", released)
    except Exception:
        log.exception("failed to release owned deliveries during graceful shutdown")


async def _serve(
    settings: Settings, consumer: PipelineWorkerConsumer, broker: BrokerClient,
    pgmq_pool: WorkerSession | None, session_factory: async_sessionmaker,
) -> None:
    log = get_logger().bind(trace_id="-", video_id="-", user_id="-")
    consumer_specs = consumer_loop_specs(settings)
    log.info("pipeline worker ready queues={}", consumer_specs)
    sampler_coroutines = performance_sampler_coroutines(
        queue_session_factory=session_factory if pgmq_pool is not None else None,
        queue_names=[name for name, _ in consumer_specs if name in STAGE_QUEUE_NAMES],
        stage_session_factory=session_factory,
        queue_interval_seconds=settings.queue_sample_interval_sec,
        process_interval_seconds=settings.worker_process_sample_interval_sec,
    )
    stop_event = asyncio.Event()
    graceful_shutdown = asyncio.Event()
    if isinstance(broker, PGMQBrokerClient):
        broker.stop_claiming_when(stop_event)
    installed_signals = _install_shutdown_signals(stop_event, graceful_shutdown)
    consumer_tasks = _start_consumers(consumer, broker, consumer_specs, settings.poll_interval_sec, stop_event)
    background_tasks = [
        asyncio.create_task(coroutine) for coroutine in sampler_coroutines
    ]
    stopped = asyncio.create_task(stop_event.wait())
    disconnected = asyncio.create_task(pgmq_pool.lost.wait()) if pgmq_pool is not None else None
    watchers = [stopped, *([disconnected] if disconnected is not None else [])]
    try:
        await _wait_for_worker_shutdown(
            consumer_tasks, stop_event, stopped, disconnected, settings.worker_shutdown_grace_sec,
        )
        if pgmq_pool is not None and pgmq_pool.lost.is_set():
            raise ConnectionError("Pipeline worker session lost")
        await _release_owned_on_graceful_shutdown(pgmq_pool, graceful_shutdown, log)
        if pgmq_pool is not None and pgmq_pool.lost.is_set():
            raise ConnectionError("Pipeline worker session lost")
    finally:
        stop_event.set()
        tasks = [*consumer_tasks, *background_tasks, *watchers]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for shutdown_signal in installed_signals:
            asyncio.get_running_loop().remove_signal_handler(shutdown_signal)
        log.info("pipeline worker shutdown complete")


async def _wait_for_worker_shutdown(
    consumers: list[asyncio.Task[None]],
    stop_event: asyncio.Event,
    stopped: asyncio.Task[bool],
    disconnected: asyncio.Task[bool] | None,
    grace_sec: float,
) -> None:
    watched = {*consumers, stopped}
    if disconnected is not None:
        watched.add(disconnected)
    done, remaining = await asyncio.wait(watched, return_when=asyncio.FIRST_COMPLETED)
    deadline = asyncio.get_running_loop().time() + grace_sec
    while True:
        if disconnected is not None and disconnected.done():
            raise ConnectionError("Pipeline worker session lost")
        for task in done:
            task.result()
        if not stop_event.is_set():
            raise RuntimeError("Pipeline consumer exited before shutdown")
        if not any(task in remaining for task in consumers):
            return
        done, remaining = await asyncio.wait(
            remaining,
            timeout=max(0, deadline - asyncio.get_running_loop().time()),
            return_when=asyncio.FIRST_COMPLETED,
        )
        if not done:
            raise TimeoutError("Pipeline worker shutdown grace period expired")
