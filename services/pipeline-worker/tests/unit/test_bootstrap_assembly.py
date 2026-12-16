"""Smoke test: verify bootstrap module can be imported and DSN conversion works.

Does NOT call create_production_bootstrap (requires real GCP credentials).
Tests the parts that are unit-testable without external services.
"""

import asyncio
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from src.bootstrap import (
    ProductionContext,
    QUEUE_NAMES,
    WorkerHandlers,
    _serve,
    _to_asyncpg_dsn,
    consumer_loop_specs,
    global_limits,
)
from src.config.settings import Settings
from src.infra.ai.retry_policy import INTERRUPTED_HANDOFF_LIMIT_EXCEEDED_CODE
from src.infra.queue.consumer import PipelineWorkerConsumer
from src.infra.queue.inmemory_broker import InMemoryBrokerClient
from src.schemas.messages import MessageEnvelope, MessageType


def test_to_asyncpg_dsn_converts_sqlalchemy_format() -> None:
    assert _to_asyncpg_dsn("postgresql+asyncpg://user:pass@host:5432/db") == "postgresql://user:pass@host:5432/db"


def test_to_asyncpg_dsn_preserves_plain_dsn() -> None:
    assert _to_asyncpg_dsn("postgresql://user:pass@host:5432/db") == "postgresql://user:pass@host:5432/db"


def test_to_asyncpg_dsn_handles_sqlite_passthrough() -> None:
    """Non-PostgreSQL DSNs pass through unchanged (e.g. test SQLite)."""
    assert _to_asyncpg_dsn("sqlite+aiosqlite:///:memory:") == "sqlite+aiosqlite:///:memory:"


def test_queue_names_match_message_types() -> None:
    from src.schemas.messages import MessageType

    expected = {mt.value for mt in MessageType}
    assert set(QUEUE_NAMES) == expected


def test_consumer_reads_only_queues_with_registered_handlers() -> None:
    settings = Settings.model_construct(worker_queues=["TRANSCRIBE_PART"], worker_local_concurrency=2)
    assert consumer_loop_specs(settings) == (("TRANSCRIBE_PART", 2),)
    assert set(dict(global_limits(settings))) == set(QUEUE_NAMES)
    assert dict(global_limits(settings))["TRANSCRIBE_PART"] == 8


def test_consumer_loops_use_independent_stage_concurrency() -> None:
    settings = Settings(
        BROKER_TYPE="inmemory",
        DATABASE_URL="sqlite",
        GCP_PROJECT_ID="gcp",
        GCS_VIDEO_BUCKET_NAME="bucket",
        EMBEDDING_API_URL="https://embedding.local/embed",
    )

    assert dict(consumer_loop_specs(settings)) == {
        "PREPROCESS_REQUEST": 4,
        "NORMALIZE_VIDEO": 1,
        "TRANSCRIBE_PART": 8,
        "ASSEMBLE_CHUNKS": 4,
        "ENRICH_CHUNK": 4,
        "EMBED_BATCH": 1,
        "DELETE_REQUEST": 1,
        "PROJECT_DELETE_REQUEST": 1,
    }


@pytest.mark.asyncio
async def test_production_context_cleanup_closes_all_resources() -> None:
    class StubEngine:
        def __init__(self) -> None:
            self.closed = False

        async def dispose(self) -> None:
            self.closed = True

    class StubCloser:
        def __init__(self) -> None:
            self.closed = False

        async def aclose(self) -> None:
            self.closed = True

    engine = StubEngine()
    vision = StubCloser()
    embedding = StubCloser()

    ctx = ProductionContext(
        engine=engine,
        closers=(vision, embedding),
    )

    await ctx.cleanup()

    assert engine.closed is True
    assert vision.closed is True
    assert embedding.closed is True


class _FakeOwnerSession:
    def __init__(self) -> None:
        self.lost = asyncio.Event()
        self.released_calls = 0

    async def release_owned(self) -> int:
        self.released_calls += 1
        return 1


class TestGracefulVsAbnormalShutdown:
    @pytest.mark.asyncio
    async def test_serve_releases_owned_deliveries_only_on_graceful_signal_shutdown(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        settings = Settings(
            BROKER_TYPE="inmemory",
            DATABASE_URL="sqlite",
            GCP_PROJECT_ID="gcp",
            GCS_VIDEO_BUCKET_NAME="bucket",
            EMBEDDING_API_URL="https://embedding.local/embed",
            WORKER_QUEUES=["PREPROCESS_REQUEST"],
            POLL_INTERVAL_SEC=0.01,
        )
        owner = _FakeOwnerSession()
        broker = InMemoryBrokerClient()
        consumer = PipelineWorkerConsumer({MessageType.PREPROCESS_REQUEST: lambda _: None})

        def trigger_graceful(stop_event: asyncio.Event, graceful: asyncio.Event | None = None):
            assert graceful is not None
            graceful.set()
            stop_event.set()
            return []

        monkeypatch.setattr("src.bootstrap._install_shutdown_signals", trigger_graceful)

        await _serve(settings, consumer, broker, owner, None)
        assert owner.released_calls == 1

    @pytest.mark.asyncio
    async def test_serve_does_not_release_owned_deliveries_when_session_is_lost(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        settings = Settings(
            BROKER_TYPE="inmemory",
            DATABASE_URL="sqlite",
            GCP_PROJECT_ID="gcp",
            GCS_VIDEO_BUCKET_NAME="bucket",
            EMBEDDING_API_URL="https://embedding.local/embed",
            WORKER_QUEUES=["PREPROCESS_REQUEST"],
            POLL_INTERVAL_SEC=0.01,
        )
        owner = _FakeOwnerSession()
        owner.lost.set()
        broker = InMemoryBrokerClient()
        consumer = PipelineWorkerConsumer({MessageType.PREPROCESS_REQUEST: lambda _: None})
        monkeypatch.setattr("src.bootstrap._install_shutdown_signals", lambda *_args: [])

        with pytest.raises(ConnectionError, match="session lost"):
            await _serve(settings, consumer, broker, owner, None)
        assert owner.released_calls == 0

    @pytest.mark.asyncio
    async def test_interrupted_preprocess_envelope_marks_only_pending_or_uploaded_videos_failed(
        self,
    ) -> None:
        uploaded_id = uuid4()
        processing_id = uuid4()
        trace_id = uuid4()

        class _StubVideos:
            def __init__(self) -> None:
                self.failed_calls: list[tuple[object, ...]] = []
                self._statuses = {
                    uploaded_id: "UPLOADED",
                    processing_id: "PROCESSING",
                }

            async def get_video(self, video_id):
                status = self._statuses.get(video_id)
                if status is None:
                    return None
                return type("_Video", (), {"id": video_id, "status": status})()

            async def set_failed(
                self,
                video_id,
                *,
                failed_stage: str,
                failure_code: str,
                failure_trace_id,
                expected_status: str,
            ) -> bool:
                self.failed_calls.append(
                    (video_id, failed_stage, failure_code, failure_trace_id, expected_status)
                )
                return True

        settings = Settings(
            BROKER_TYPE="inmemory",
            DATABASE_URL="sqlite",
            GCP_PROJECT_ID="gcp",
            GCS_VIDEO_BUCKET_NAME="bucket",
            EMBEDDING_API_URL="https://embedding.local/embed",
        )
        handlers = WorkerHandlers(settings, None, None, None)
        stub_videos = _StubVideos()
        handlers.__dict__["videos"] = stub_videos
        envelope = MessageEnvelope(
            message_type=MessageType.PREPROCESS_REQUEST,
            payload_version="v2",
            trace_id=trace_id,
            attempt=1,
            video_ids=[uploaded_id, processing_id],
            issued_at=datetime.now(UTC),
        )

        await handlers._fail_interrupted_envelope(
            envelope,
            INTERRUPTED_HANDOFF_LIMIT_EXCEEDED_CODE,
        )

        assert stub_videos.failed_calls == [
            (
                uploaded_id,
                "DOWNLOAD",
                INTERRUPTED_HANDOFF_LIMIT_EXCEEDED_CODE,
                trace_id,
                "UPLOADED",
            )
        ]
