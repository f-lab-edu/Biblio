import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import asyncpg
import pytest

from src.infra.queue.inmemory_broker import InMemoryBrokerClient
from src.infra.queue.pgmq_client import PGMQBrokerClient, _ACK, _claim_sql
from src.infra.queue.worker_session import (
    OWNER_TCP_KEEPALIVES_COUNT,
    OWNER_TCP_KEEPALIVES_IDLE_SEC,
    OWNER_TCP_KEEPALIVES_INTERVAL_SEC,
    WorkerCapacityError,
    WorkerSession,
)


class _FakeConnection:
    def __init__(
        self,
        rows: list[dict[str, Any] | Exception] | None = None,
        *,
        ack_results: list[Any] | None = None,
    ) -> None:
        self.fetched: list[tuple[str, tuple[Any, ...]]] = []
        self.fetchvals: list[tuple[str, tuple[Any, ...]]] = []
        self.fetches: list[tuple[str, tuple[Any, ...]]] = []
        self._rows = list(rows or [])
        self._ack_results = list(ack_results) if ack_results is not None else []
        self._termination_listeners: list[Any] = []

    def add_termination_listener(self, callback: Any) -> None:
        self._termination_listeners.append(callback)

    @asynccontextmanager
    async def transaction(self):
        yield

    async def fetchrow(self, query: str, *args: Any) -> dict[str, Any] | None:
        self.fetched.append((query, args))
        if not self._rows:
            return None
        item = self._rows.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def fetchval(self, query: str, *args: Any) -> Any:
        self.fetchvals.append((query, args))
        if self._ack_results:
            result = self._ack_results.pop(0)
            if isinstance(result, Exception):
                raise result
            return result
        return True

    async def fetch(self, query: str, *args: Any) -> list[dict[str, Any]]:
        self.fetches.append((query, args))
        return [{"queue_name": "NORMALIZE_VIDEO"}]


class _FakePool:
    def __init__(self, connection: _FakeConnection) -> None:
        self._connection = connection
        self.owner = 17
        self.lost = asyncio.Event()

    def acquire(self) -> "_FakePool":
        return self

    async def __aenter__(self) -> _FakeConnection:
        if self.lost.is_set():
            raise ConnectionError("Pipeline worker session lost")
        return self._connection

    async def __aexit__(self, exc_type: Any, _exc: Any, _tb: Any) -> None:
        if exc_type is not None:
            self.lost.set()
        return None


@pytest.mark.asyncio
async def test_inmemory_broker_round_trip() -> None:
    broker = InMemoryBrokerClient()
    await broker.enqueue("PREPROCESS_REQUEST", {"message_type": "PREPROCESS_REQUEST"})

    messages = await broker.consume("PREPROCESS_REQUEST")

    assert len(messages) == 1
    assert messages[0].enqueued_at.tzinfo is UTC
    assert messages[0].read_ct == 1
    assert messages[0].handoff_count == 0
    await broker.ack("PREPROCESS_REQUEST", messages[0].receipt_handle)
    assert broker.acked_receipts == [f"PREPROCESS_REQUEST:{messages[0].receipt_handle}"]


@pytest.mark.asyncio
async def test_pgmq_rejects_unbounded_prefetch_and_unknown_queues() -> None:
    broker = PGMQBrokerClient(_FakePool(_FakeConnection()))
    with pytest.raises(ValueError):
        await broker.consume("PREPROCESS_REQUEST", limit=4)
    with pytest.raises(ValueError):
        await broker.consume("NOT_A_QUEUE")


@pytest.mark.asyncio
async def test_pgmq_consume_preserves_queue_metadata() -> None:
    enqueued_at = datetime(2026, 8, 13, 12, 0, tzinfo=UTC)
    connection = _FakeConnection(
        [
            {
                "msg_id": 42,
                "message": {"message_type": "PREPROCESS_REQUEST"},
                "enqueued_at": enqueued_at,
                "visible_at": enqueued_at,
                "read_ct": 3,
                "handoff_count": 2,
            }
        ]
    )
    broker = PGMQBrokerClient(_FakePool(connection))

    messages = await broker.consume("PREPROCESS_REQUEST")

    assert len(messages) == 1
    assert messages[0].receipt_handle == "42"
    assert messages[0].enqueued_at == enqueued_at
    assert messages[0].read_ct == 3
    assert messages[0].handoff_count == 2


class TestPGMQPayloadIsolation:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "bad_payload",
        [
            '"scalar"',
            "[1, 2, 3]",
            '[["k", "v"]]',
            "123",
            "true",
            "null",
            "{invalid json",
            None,
            123,
            [1, 2],
            [["k", "v"]],
        ],
    )
    async def test_non_object_jsonb_is_quarantined_and_valid_message_continues(
        self,
        bad_payload: Any,
    ) -> None:
        enqueued_at = datetime(2026, 8, 13, 12, 0, tzinfo=UTC)
        connection = _FakeConnection(
            [
                {
                    "msg_id": 10,
                    "message": bad_payload,
                    "enqueued_at": enqueued_at,
                    "visible_at": enqueued_at,
                    "read_ct": 1,
                    "handoff_count": 0,
                },
                {
                    "msg_id": 11,
                    "message": {"message_type": "NORMALIZE_VIDEO"},
                    "enqueued_at": enqueued_at,
                    "visible_at": enqueued_at,
                    "read_ct": 1,
                    "handoff_count": 0,
                },
            ]
        )
        session = WorkerSession(connection, owner=17)
        broker = PGMQBrokerClient(session)

        messages = await broker.consume("NORMALIZE_VIDEO")

        assert not session.lost.is_set()
        assert len(messages) == 1
        assert messages[0].receipt_handle == "11"
        assert messages[0].payload == {"message_type": "NORMALIZE_VIDEO"}
        assert len(connection.fetchvals) == 1
        ack_query, ack_args = connection.fetchvals[0]
        assert ack_query == _ACK
        assert ack_args == ("NORMALIZE_VIDEO", 17, 10)

    @pytest.mark.asyncio
    async def test_only_malformed_payload_returns_empty_without_losing_session(self) -> None:
        enqueued_at = datetime(2026, 8, 13, 12, 0, tzinfo=UTC)
        connection = _FakeConnection(
            [
                {
                    "msg_id": 10,
                    "message": "[1, 2]",
                    "enqueued_at": enqueued_at,
                    "visible_at": enqueued_at,
                    "read_ct": 1,
                    "handoff_count": 0,
                }
            ]
        )
        session = WorkerSession(connection, owner=17)
        broker = PGMQBrokerClient(session)

        assert await broker.consume("NORMALIZE_VIDEO") == []
        assert not session.lost.is_set()
        assert connection.fetchvals[0][1] == ("NORMALIZE_VIDEO", 17, 10)

    @pytest.mark.asyncio
    async def test_db_error_during_claim_still_marks_session_lost(self) -> None:
        connection = _FakeConnection([asyncpg.PostgresConnectionError("connection dropped")])
        session = WorkerSession(connection, owner=17)
        broker = PGMQBrokerClient(session)

        with pytest.raises(asyncpg.PostgresConnectionError, match="connection dropped"):
            await broker.consume("NORMALIZE_VIDEO")
        assert session.lost.is_set()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("ack_result", "expected_error"),
        [
            (None, RuntimeError),
            (asyncpg.PostgresConnectionError("ack failed"), asyncpg.PostgresConnectionError),
        ],
    )
    async def test_ownership_loss_or_db_error_during_quarantine_ack_marks_session_lost(
        self,
        ack_result: Any,
        expected_error: type[Exception],
    ) -> None:
        enqueued_at = datetime(2026, 8, 13, 12, 0, tzinfo=UTC)
        connection = _FakeConnection(
            [
                {
                    "msg_id": 10,
                    "message": "123",
                    "enqueued_at": enqueued_at,
                    "visible_at": enqueued_at,
                    "read_ct": 1,
                    "handoff_count": 0,
                }
            ],
            ack_results=[ack_result],
        )
        session = WorkerSession(connection, owner=17)
        broker = PGMQBrokerClient(session)

        with pytest.raises(expected_error):
            await broker.consume("NORMALIZE_VIDEO")
        assert session.lost.is_set()


class TestPGMQHandoffTracking:
    def test_claim_and_ack_sql_scope_handoff_count_to_receipt_and_ownership(self) -> None:
        claim_sql = _claim_sql("NORMALIZE_VIDEO")
        assert "read_ct = q.read_ct + (c.interrupted IS NULL)::int" in claim_sql
        assert "INSERT INTO pipeline_message_handoff" in claim_sql
        assert "WHERE d.interrupted IS NOT NULL" in claim_sql
        assert "DELETE FROM pipeline_message_handoff" in _ACK
        assert "EXISTS (SELECT FROM released)" in _ACK

    @pytest.mark.asyncio
    async def test_worker_session_release_owned_restores_slots_without_touching_handoffs(
        self,
    ) -> None:
        connection = _FakeConnection(ack_results=[2])
        session = WorkerSession(connection, owner=17)

        released = await session.release_owned()

        assert released == 2
        assert not session.lost.is_set()
        assert len(connection.fetchvals) == 1
        release_query, release_args = connection.fetchvals[0]
        assert "pipeline_message_handoff" not in release_query
        assert "WITH held AS MATERIALIZED" in release_query
        assert "FROM held h" in release_query
        assert "read_ct = greatest(q.read_ct - 1, 0)" in release_query
        assert release_args == ("NORMALIZE_VIDEO", 17)

    @pytest.mark.asyncio
    async def test_worker_session_release_owned_is_noop_when_session_is_lost(self) -> None:
        connection = _FakeConnection()
        session = WorkerSession(connection, owner=17)
        session.lost.set()

        assert await session.release_owned() == 0
        assert connection.fetches == []
        assert connection.fetchvals == []


@pytest.mark.asyncio
async def test_owner_login_limit_fails_before_opening_the_worker_pool(monkeypatch):
    connect = AsyncMock(side_effect=asyncpg.TooManyConnectionsError("role limit"))
    monkeypatch.setattr(asyncpg, "connect", connect)
    with pytest.raises(WorkerCapacityError, match="owner session"):
        await WorkerSession.open("unused", {"EMBED_BATCH": 1}, db_budget=4, pool_size=3)
    connect.assert_awaited_once()


class _FakeOwnerOpenConnection:
    def __init__(self, *, fail_on_seqscan: bool = False) -> None:
        self.executed: list[tuple[str, tuple[Any, ...]]] = []
        self.fetchvals: list[tuple[str, tuple[Any, ...]]] = []
        self.closed = False
        self.close_timeouts: list[float | None] = []
        self._termination_listeners: list[Any] = []
        self._fail_on_seqscan = fail_on_seqscan

    def add_termination_listener(self, callback: Any) -> None:
        self._termination_listeners.append(callback)

    @asynccontextmanager
    async def transaction(self):
        yield

    async def execute(self, query: str, *args: Any) -> None:
        await asyncio.sleep(0)
        self.executed.append((query, args))
        if self._fail_on_seqscan and "enable_seqscan" in query:
            raise RuntimeError("seqscan setup failed")

    async def fetchval(self, query: str, *args: Any) -> Any:
        await asyncio.sleep(0)
        self.fetchvals.append((query, args))
        if query == "SHOW max_connections":
            return "100"
        if "FROM pipeline_worker_policy" in query:
            return True
        if "FROM pipeline_consumer_slot" in query:
            return False
        if "pg_try_advisory_lock" in query:
            return True
        return None

    async def close(self, timeout: float | None = None) -> None:
        await asyncio.sleep(0)
        self.closed = True
        self.close_timeouts.append(timeout)


class TestWorkerSessionKeepalive:
    @pytest.mark.asyncio
    async def test_open_passes_default_postgresql_tcp_keepalives_and_preserves_timeouts(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        connection = _FakeOwnerOpenConnection()
        connect = AsyncMock(return_value=connection)
        monkeypatch.setattr(asyncpg, "connect", connect)

        session = await WorkerSession.open(
            "postgresql://owner:secret@localhost:5432/app",
            {"EMBED_BATCH": 1},
            db_budget=4,
            pool_size=3,
        )

        connect.assert_awaited_once_with(
            "postgresql://owner:secret@localhost:5432/app",
            timeout=10,
            command_timeout=10,
            server_settings={
                "application_name": "pipeline-owner",
                "tcp_keepalives_idle": str(OWNER_TCP_KEEPALIVES_IDLE_SEC),
                "tcp_keepalives_interval": str(OWNER_TCP_KEEPALIVES_INTERVAL_SEC),
                "tcp_keepalives_count": str(OWNER_TCP_KEEPALIVES_COUNT),
            },
        )
        assert ("SET enable_seqscan = off", ()) in connection.executed
        assert any("pipeline_init" in query for query, _ in connection.executed)
        assert any("pipeline_policy" in query for query, _ in connection.executed)
        assert any("pipeline_owner" in query for query, _ in connection.fetchvals)
        assert any("pipeline_worker" in query for query, _ in connection.fetchvals)
        assert not session.lost.is_set()
        await session.close()
        assert connection.closed is True
        assert connection.close_timeouts == [5]

    @pytest.mark.asyncio
    async def test_open_forwards_custom_keepalive_overrides_as_strings(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        connection = _FakeOwnerOpenConnection()
        connect = AsyncMock(return_value=connection)
        monkeypatch.setattr(asyncpg, "connect", connect)

        await WorkerSession.open(
            "postgresql://owner:secret@localhost:5432/app",
            {"EMBED_BATCH": 1},
            db_budget=4,
            pool_size=3,
            tcp_keepalives_idle_sec=30,
            tcp_keepalives_interval_sec=10,
            tcp_keepalives_count=4,
        )

        assert connect.await_args is not None
        assert connect.await_args.kwargs["timeout"] == 10
        assert connect.await_args.kwargs["command_timeout"] == 10
        assert connect.await_args.kwargs["server_settings"] == {
            "application_name": "pipeline-owner",
            "tcp_keepalives_idle": "30",
            "tcp_keepalives_interval": "10",
            "tcp_keepalives_count": "4",
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "overrides",
        [
            {"tcp_keepalives_idle_sec": 0},
            {"tcp_keepalives_interval_sec": 0},
            {"tcp_keepalives_count": 0},
            {"tcp_keepalives_idle_sec": -1},
            {"tcp_keepalives_count": True},
        ],
    )
    async def test_open_rejects_invalid_keepalive_values_before_connecting(
        self,
        monkeypatch: pytest.MonkeyPatch,
        overrides: dict[str, Any],
    ) -> None:
        connect = AsyncMock()
        monkeypatch.setattr(asyncpg, "connect", connect)

        with pytest.raises(ValueError, match="TCP keepalive"):
            await WorkerSession.open(
                "postgresql://owner:secret@localhost:5432/app",
                {"EMBED_BATCH": 1},
                db_budget=4,
                pool_size=3,
                **overrides,
            )

        connect.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_open_closes_connection_when_session_setup_fails(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        connection = _FakeOwnerOpenConnection(fail_on_seqscan=True)
        monkeypatch.setattr(asyncpg, "connect", AsyncMock(return_value=connection))

        with pytest.raises(RuntimeError, match="seqscan setup failed"):
            await WorkerSession.open(
                "postgresql://owner:secret@localhost:5432/app",
                {"EMBED_BATCH": 1},
                db_budget=4,
                pool_size=3,
            )

        assert connection.closed is True
