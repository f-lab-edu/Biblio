"""Smoke test: verify bootstrap module can be imported and DSN conversion works.

Does NOT call create_production_bootstrap (requires real GCP credentials).
Tests the parts that are unit-testable without external services.
"""

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import asyncpg
import pytest

from src.bootstrap import (
    ProductionContext,
    QUEUE_NAMES,
    WorkerHandlers,
    _serve,
    _to_asyncpg_dsn,
    build_worker_engine,
    consumer_loop_specs,
    create_production_bootstrap,
    global_limits,
)
from src.config.settings import Settings
from src.infra.ai.retry_policy import INTERRUPTED_HANDOFF_LIMIT_EXCEEDED_CODE
from src.infra.queue.consumer import PipelineWorkerConsumer, StageHandlerResult
from src.infra.queue.inmemory_broker import InMemoryBrokerClient
from src.infra.queue.pgmq_client import PGMQBrokerClient
from src.infra.queue.worker_session import WorkerSession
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
    async def test_interrupted_preprocess_envelope_skips_fresh_processing_claims(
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
                self.fresh_claim = datetime.now(UTC)

            async def get_video(self, video_id):
                status = self._statuses.get(video_id)
                if status is None:
                    return None
                return type(
                    "_Video",
                    (),
                    {
                        "id": video_id,
                        "status": status,
                        "processing_claimed_at": self.fresh_claim,
                    },
                )()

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

        resolved = await handlers._fail_interrupted_envelope(
            envelope,
            INTERRUPTED_HANDOFF_LIMIT_EXCEEDED_CODE,
        )

        assert resolved is False
        assert stub_videos.failed_calls == [
            (
                uploaded_id,
                "DOWNLOAD",
                INTERRUPTED_HANDOFF_LIMIT_EXCEEDED_CODE,
                trace_id,
                "UPLOADED",
            )
        ]


    @pytest.mark.asyncio
    async def test_interrupted_preprocess_envelope_fails_stale_processing_video(self) -> None:
        video_id = uuid4()
        trace_id = uuid4()
        failed: list[tuple[object, str]] = []

        class _Videos:
            async def get_video(self, requested_id):
                return type("_Video", (), {
                    "id": requested_id,
                    "status": "PROCESSING",
                    "processing_claimed_at": datetime.now(UTC) - timedelta(days=1),
                })()

            async def set_failed(self, requested_id, *, expected_status, **_kwargs) -> bool:
                failed.append((requested_id, expected_status))
                return True

        handlers = WorkerHandlers(_sqlite_settings(), None, None, None)
        handlers.__dict__["videos"] = _Videos()
        envelope = MessageEnvelope(
            message_type=MessageType.PREPROCESS_REQUEST, payload_version="v2",
            trace_id=trace_id, attempt=1, video_ids=[video_id], issued_at=datetime.now(UTC),
        )

        resolved = await handlers._fail_interrupted_envelope(
            envelope, INTERRUPTED_HANDOFF_LIMIT_EXCEEDED_CODE,
        )

        assert resolved is True
        assert failed == [(video_id, "PROCESSING")]


def _sqlite_settings() -> Settings:
    return Settings(
        BROKER_TYPE="inmemory", DATABASE_URL="sqlite", GCP_PROJECT_ID="gcp",
        GCS_VIDEO_BUCKET_NAME="bucket", EMBEDDING_API_URL="https://embedding.local/embed",
    )


class _ServeOwnerConnection:
    def __init__(self, rows: list[dict[str, object] | Exception]) -> None:
        self._rows = list(rows)
        self.fetchrow_queries: list[str] = []
        self.ack_calls: list[tuple[object, ...]] = []
        self._listeners: list[Any] = []

    def add_termination_listener(self, callback: Any) -> None:
        self._listeners.append(callback)

    async def fetchrow(self, query: str, *_args: object) -> dict[str, object] | None:
        await asyncio.sleep(0)
        self.fetchrow_queries.append(query)
        if not self._rows:
            return None
        item = self._rows.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def fetchval(self, _query: str, *args: object) -> bool:
        await asyncio.sleep(0)
        self.ack_calls.append(args)
        return True

    async def fetch(self, _query: str, *_args: object) -> list[dict[str, object]]:
        await asyncio.sleep(0)
        return []

    class _Tx:
        async def __aenter__(self) -> None:
            return None

        async def __aexit__(self, *_args: object) -> None:
            return None

    def transaction(self) -> "_ServeOwnerConnection._Tx":
        return self._Tx()


class _FailingDiagnosticSession:
    def __init__(self, seen_queries: list[str], failed_event: asyncio.Event) -> None:
        self._seen_queries = seen_queries
        self._failed_event = failed_event

    async def execute(self, statement: Any) -> Any:
        await asyncio.sleep(0)
        self._seen_queries.append(str(statement))
        self._failed_event.set()
        raise RuntimeError("diagnostic query failed")

    async def __aenter__(self) -> "_FailingDiagnosticSession":
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None


class TestServeDiagnosticIsolation:
    @pytest.mark.asyncio
    async def test_serve_isolates_diagnostic_select_failures_from_worker_session(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        enqueued_at = datetime(2026, 8, 14, 12, 0, tzinfo=UTC)
        video_id = uuid4()
        run_id = uuid4()
        trace_id = uuid4()
        owner_conn = _ServeOwnerConnection(
            [
                {
                    "msg_id": 77,
                    "message": {
                        "message_type": "NORMALIZE_VIDEO",
                        "payload_version": "v2",
                        "trace_id": str(trace_id),
                        "attempt": 1,
                        "pipeline_run_id": str(run_id),
                        "video_id": str(video_id),
                        "pipeline_version": "work-unit-v1",
                        "issued_at": enqueued_at.isoformat(),
                    },
                    "enqueued_at": enqueued_at,
                    "visible_at": enqueued_at,
                    "read_ct": 1,
                    "handoff_count": 0,
                }
            ]
        )
        owner = WorkerSession(owner_conn, owner=23)
        broker = PGMQBrokerClient(owner)

        diagnostic_queries: list[str] = []
        diagnostic_failed = asyncio.Event()
        handled = asyncio.Event()
        stop_ref: list[tuple[asyncio.Event, asyncio.Event]] = []

        def capture_signals(
            stop_event: asyncio.Event,
            graceful: asyncio.Event | None = None,
        ) -> list[object]:
            assert graceful is not None
            stop_ref.append((stop_event, graceful))
            return []

        monkeypatch.setattr("src.bootstrap._install_shutdown_signals", capture_signals)

        async def handle_normalize(_context: Any) -> StageHandlerResult:
            await asyncio.sleep(0)
            handled.set()
            return StageHandlerResult("SUCCEEDED")

        consumer = PipelineWorkerConsumer({MessageType.NORMALIZE_VIDEO: handle_normalize})
        settings = Settings(
            BROKER_TYPE="pgmq",
            DATABASE_URL="postgresql+asyncpg://user:pass@localhost:5432/app",
            GCP_PROJECT_ID="gcp",
            GCS_VIDEO_BUCKET_NAME="bucket",
            EMBEDDING_API_URL="https://embedding.local/embed",
            WORKER_QUEUES=["NORMALIZE_VIDEO"],
            POLL_INTERVAL_SEC=0.01,
            QUEUE_SAMPLE_INTERVAL_SEC=0.01,
        )

        def failing_session_factory() -> _FailingDiagnosticSession:
            return _FailingDiagnosticSession(diagnostic_queries, diagnostic_failed)

        serve_task = asyncio.create_task(
            _serve(settings, consumer, broker, owner, failing_session_factory)
        )
        try:
            await asyncio.wait_for(diagnostic_failed.wait(), timeout=1.0)
            await asyncio.wait_for(handled.wait(), timeout=1.0)
            while not owner_conn.ack_calls:
                await asyncio.sleep(0.01)

            assert not owner.lost.is_set()
            stop_event, graceful = stop_ref[0]
            graceful.set()
            stop_event.set()
            await asyncio.wait_for(serve_task, timeout=2.0)
        finally:
            if not serve_task.done():
                serve_task.cancel()
                await asyncio.gather(serve_task, return_exceptions=True)

        assert not owner.lost.is_set()
        assert owner_conn.ack_calls == [("NORMALIZE_VIDEO", 23, 77)]
        assert any('pgmq."q_normalize_video"' in sql for sql in diagnostic_queries)
        assert not any("clock_timestamp()" in sql for sql in owner_conn.fetchrow_queries)

    @pytest.mark.asyncio
    async def test_serve_still_exits_on_real_owner_session_error_with_samplers_enabled(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        owner_conn = _ServeOwnerConnection(
            [asyncpg.PostgresConnectionError("owner connection dropped")]
        )
        owner = WorkerSession(owner_conn, owner=29)
        broker = PGMQBrokerClient(owner)
        monkeypatch.setattr("src.bootstrap._install_shutdown_signals", lambda *_args: [])

        consumer = PipelineWorkerConsumer(
            {MessageType.NORMALIZE_VIDEO: lambda _ctx: StageHandlerResult("SUCCEEDED")}
        )
        settings = Settings(
            BROKER_TYPE="pgmq",
            DATABASE_URL="postgresql+asyncpg://user:pass@localhost:5432/app",
            GCP_PROJECT_ID="gcp",
            GCS_VIDEO_BUCKET_NAME="bucket",
            EMBEDDING_API_URL="https://embedding.local/embed",
            WORKER_QUEUES=["NORMALIZE_VIDEO"],
            POLL_INTERVAL_SEC=0.01,
            QUEUE_SAMPLE_INTERVAL_SEC=0.01,
        )

        diagnostic_queries: list[str] = []
        diagnostic_failed = asyncio.Event()

        def failing_session_factory() -> _FailingDiagnosticSession:
            return _FailingDiagnosticSession(diagnostic_queries, diagnostic_failed)

        with pytest.raises((ConnectionError, asyncpg.PostgresConnectionError, ExceptionGroup)) as exc_info:
            await asyncio.wait_for(
                _serve(settings, consumer, broker, owner, failing_session_factory),
                timeout=2.0,
            )

        if isinstance(exc_info.value, ExceptionGroup):
            assert any(
                isinstance(err, (ConnectionError, asyncpg.PostgresConnectionError))
                for err in exc_info.value.exceptions
            )
        assert owner.lost.is_set()


class TestOwnerKeepaliveWiring:
    @pytest.mark.asyncio
    async def test_bootstrap_forwards_owner_tcp_keepalives_and_closes_owner(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        settings = Settings(
            BROKER_TYPE="pgmq",
            DATABASE_URL="postgresql+asyncpg://user:pass@localhost:5432/app",
            WORKER_OWNER_DATABASE_URL="postgresql+asyncpg://owner:pass@localhost:5432/app",
            GCP_PROJECT_ID="gcp",
            GCS_VIDEO_BUCKET_NAME="bucket",
            EMBEDDING_API_URL="https://embedding.local/embed",
            WORKER_OWNER_TCP_KEEPALIVES_IDLE_SEC=25,
            WORKER_OWNER_TCP_KEEPALIVES_INTERVAL_SEC=7,
            WORKER_OWNER_TCP_KEEPALIVES_COUNT=4,
        )
        captured: dict[str, Any] = {}

        class _StubOwner:
            def __init__(self) -> None:
                self.closed = False

            async def close(self) -> None:
                await asyncio.sleep(0)
                self.closed = True

        stub_owner = _StubOwner()

        async def fake_open(dsn: str, limits: dict[str, int], **kwargs: Any) -> _StubOwner:
            await asyncio.sleep(0)
            captured["dsn"] = dsn
            captured["limits"] = limits
            captured["kwargs"] = kwargs
            return stub_owner

        async def fake_run_worker(received_settings: Settings, owner: Any) -> None:
            await asyncio.sleep(0)
            captured["ran_with"] = (received_settings, owner)

        monkeypatch.setattr(WorkerSession, "open", staticmethod(fake_open))
        monkeypatch.setattr("src.bootstrap._run_worker", fake_run_worker)

        await create_production_bootstrap(settings)

        assert captured["dsn"] == "postgresql://owner:pass@localhost:5432/app"
        assert captured["kwargs"] == {
            "db_budget": settings.worker_db_budget,
            "pool_size": settings.worker_pool_size,
            "tcp_keepalives_idle_sec": 25,
            "tcp_keepalives_interval_sec": 7,
            "tcp_keepalives_count": 4,
        }
        assert captured["ran_with"] == (settings, stub_owner)
        assert stub_owner.closed is True

    def test_worker_orm_engine_does_not_enable_owner_tcp_keepalives(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        captured: dict[str, Any] = {}

        def fake_create_async_engine(url: str, **kwargs: Any) -> Any:
            captured["url"] = url
            captured["kwargs"] = kwargs
            return type("_StubEngine", (), {"sync_engine": object()})()

        monkeypatch.setattr("src.bootstrap.create_async_engine", fake_create_async_engine)
        monkeypatch.setattr("src.bootstrap.event.listens_for", lambda *_a, **_kw: (lambda fn: fn))

        build_worker_engine("postgresql+asyncpg://user:pass@localhost:5432/app", pool_size=3)

        assert captured["kwargs"]["connect_args"] == {
            "server_settings": {"application_name": "pipeline-orm"}
        }
