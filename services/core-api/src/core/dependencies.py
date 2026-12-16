import asyncio
import math
from dataclasses import dataclass, field
from threading import RLock
from typing import Annotated, Any

import asyncpg
from fastapi import Depends, Request
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.common.metrics import LoggingMetricsRecorder, MetricsRecorder
from src.core.config import Settings, get_settings
from src.infra.gcs_client import GCSStorageClient
from src.infra.feedback_delivery import HttpFeedbackEventDeliveryClient
from src.infra.feedback_delivery.http import fetch_google_id_token
from src.infra.inmemory_broker import InMemoryBrokerClient
from src.infra.pgmq_client import PGMQBrokerClient
from src.middlewares.error_handler import ServiceUnavailableError
from src.services.external_video_ingest import (
    ExternalVideoIngestBatcher,
    ExternalVideoIngestWriter,
    build_ingest_batch_policy,
)
from src.services.feedback_service import FeedbackService
from src.services.video_service import VideoService


@dataclass(slots=True)
class DependencyContainer:
    settings: Settings
    initialization_lock: RLock = field(default_factory=RLock, init=False, repr=False)
    storage_lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)
    db_session_factory: Any | None = None
    owns_session_factory: bool = field(default=False, init=False)
    storage_client: Any | None = None
    broker_client: Any | None = None
    feedback_delivery_client: Any | None = None
    metrics_recorder: Any | None = None
    feedback_service: Any | None = None
    external_video_ingest: ExternalVideoIngestBatcher | None = None

    async def close(self) -> None:
        try:
            if self.external_video_ingest is not None:
                await self.external_video_ingest.close()
                self.external_video_ingest = None
        finally:
            if self.owns_session_factory:
                await self.db_session_factory.kw["bind"].dispose()
                self.db_session_factory = None
                self.broker_client = None
                self.feedback_service = None
                self.owns_session_factory = False


def build_dependency_container(settings: Settings | None = None) -> DependencyContainer:
    return DependencyContainer(settings=settings or get_settings())


API_POOL_SIZE = 8
API_CONNECTION_BUDGET = 32
API_IDLE_SESSION_TIMEOUT_SEC = 30.0


def _resolve_idle_session_timeout_ms(settings: Settings) -> int:
    configured = getattr(settings, "db_idle_session_timeout_sec", None)
    timeout_sec = API_IDLE_SESSION_TIMEOUT_SEC if configured is None else configured
    if (
        isinstance(timeout_sec, bool)
        or not isinstance(timeout_sec, (int, float))
        or not math.isfinite(timeout_sec)
        or timeout_sec <= 0
    ):
        raise ValueError("API idle session timeout must be a positive finite number")
    return max(1, round(timeout_sec * 1000))


def _build_db_connect_args(settings: Settings) -> dict[str, Any]:
    return {
        "server_settings": {
            "application_name": "biblio-api",
            "idle_session_timeout": str(_resolve_idle_session_timeout_ms(settings)),
        }
    }


async def _reserve_connection(connection) -> None:
    slot = await connection.fetchval("""
        SELECT slot FROM generate_series(1, least($1::integer, current_setting('max_connections')::int / 3)) slot
        WHERE pg_try_advisory_lock(hashtext('biblio_api_connection'), slot)
        LIMIT 1
    """, API_CONNECTION_BUDGET)
    if slot is None:
        await connection.close()
        raise ServiceUnavailableError("API database connection budget exhausted. Retry later.")


def _build_db_session_factory(settings: Settings) -> async_sessionmaker[AsyncSession]:
    engine = create_async_engine(
        settings.database_url,
        future=True,
        pool_pre_ping=True,
        pool_use_lifo=True,
        connect_args=_build_db_connect_args(settings),
        pool_size=API_POOL_SIZE,
        max_overflow=0,
    )

    @event.listens_for(engine.sync_engine, "do_connect")
    def connect_with_budget(dialect, _record, args, params):
        try:
            return dialect.connect(*args, **params)
        except asyncpg.TooManyConnectionsError as error:
            raise ServiceUnavailableError("PostgreSQL connection limit reached. Retry later.") from error

    @event.listens_for(engine.sync_engine, "connect")
    def reserve_connection(dbapi_connection, _record) -> None:
        dbapi_connection.run_async(_reserve_connection)

    return async_sessionmaker(engine, expire_on_commit=False)


def _build_storage_client(settings: Settings) -> GCSStorageClient:
    return GCSStorageClient(
        bucket_name=settings.gcs_video_bucket_name,
        project_id=settings.gcp_project_id,
    )


def _build_broker_client(container: DependencyContainer) -> Any:
    if container.settings.broker_type == "inmemory":
        return InMemoryBrokerClient()
    return PGMQBrokerClient(session_factory=get_db_session_factory(container))


def _build_feedback_delivery_client(settings: Settings) -> HttpFeedbackEventDeliveryClient:
    return HttpFeedbackEventDeliveryClient(
        endpoint_url=settings.fip_feedback_delivery_url,
        timeout_seconds=settings.feedback_delivery_timeout_seconds,
        id_token_provider=(
            fetch_google_id_token if settings.fip_delivery_use_iam_auth else None
        ),
    )


def _build_external_video_ingest(container: DependencyContainer) -> ExternalVideoIngestBatcher:
    writer = ExternalVideoIngestWriter(
        db_session_factory=get_db_session_factory(container),
        broker_client=get_broker_client(container),
    )
    return ExternalVideoIngestBatcher(
        flush_batch=writer.write,
        policy=build_ingest_batch_policy(container.settings),
    )


def _build_metrics_recorder() -> MetricsRecorder:
    return LoggingMetricsRecorder()


def _build_feedback_service(container: DependencyContainer) -> FeedbackService:
    get_db_session_factory(container)
    if container.feedback_delivery_client is None:
        container.feedback_delivery_client = _build_feedback_delivery_client(
            container.settings,
        )
    if container.metrics_recorder is None:
        container.metrics_recorder = _build_metrics_recorder()

    return FeedbackService(
        db_session_factory=container.db_session_factory,
        delivery_client=container.feedback_delivery_client,
        delivery_max_attempts=container.settings.feedback_delivery_max_attempts,
        delivery_retry_delay_seconds=container.settings.feedback_delivery_retry_delay_seconds,
        metrics_recorder=container.metrics_recorder,
    )


async def get_container(request: Request) -> DependencyContainer:
    """FastAPI async dependency for event-loop-local state."""
    return request.app.state.container


async def get_settings_dependency(
    container: Annotated[DependencyContainer, Depends(get_container)],
) -> Settings:
    """FastAPI async dependency for the same per-request container."""
    return container.settings


def get_db_session_factory(
    container: Annotated[DependencyContainer, Depends(get_container)],
) -> Any | None:
    with container.initialization_lock:
        if container.db_session_factory is None:
            container.db_session_factory = _build_db_session_factory(container.settings)
            container.owns_session_factory = True
        return container.db_session_factory


async def get_storage_client(
    container: Annotated[DependencyContainer, Depends(get_container)],
) -> Any:
    if container.storage_client is None:
        async with container.storage_lock:
            if container.storage_client is None:
                container.storage_client = await asyncio.to_thread(_build_storage_client, container.settings)
    return container.storage_client


def get_broker_client(
    container: Annotated[DependencyContainer, Depends(get_container)],
) -> Any | None:
    with container.initialization_lock:
        if container.broker_client is None:
            container.broker_client = _build_broker_client(container)
        return container.broker_client


def get_feedback_delivery_client(
    container: Annotated[DependencyContainer, Depends(get_container)],
) -> Any | None:
    if container.feedback_delivery_client is None:
        container.feedback_delivery_client = _build_feedback_delivery_client(
            container.settings,
        )
    return container.feedback_delivery_client


def get_metrics_recorder(
    container: Annotated[DependencyContainer, Depends(get_container)],
) -> Any | None:
    if container.metrics_recorder is None:
        container.metrics_recorder = _build_metrics_recorder()
    return container.metrics_recorder


def get_feedback_service(
    container: Annotated[DependencyContainer, Depends(get_container)],
) -> FeedbackService:
    if container.feedback_service is None:
        container.feedback_service = _build_feedback_service(container)
    return container.feedback_service


def _get_external_video_ingest(container: DependencyContainer) -> ExternalVideoIngestBatcher | None:
    # 일괄 수집을 끄면 None을 돌려주고, VideoService가 요청마다 한 건짜리 트랜잭션으로 처리한다.
    if not container.settings.external_ingest_batch_enabled:
        return None
    with container.initialization_lock:
        if container.external_video_ingest is None:
            container.external_video_ingest = _build_external_video_ingest(container)
        return container.external_video_ingest


async def video_creation_service(container: DependencyContainer, *, local_file: bool) -> VideoService:
    return VideoService(
        db_session_factory=get_db_session_factory(container),
        storage_client=await get_storage_client(container) if local_file else None,
        broker_client=get_broker_client(container),
        external_video_ingest=None if local_file else _get_external_video_ingest(container),
    )
