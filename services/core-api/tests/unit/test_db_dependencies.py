import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import asyncpg
import pytest
from sqlalchemy import text

from src.core import dependencies
from src.core.config import Settings
from src.core.dependencies import (
    API_IDLE_SESSION_TIMEOUT_SEC,
    API_POOL_SIZE,
    _build_db_connect_args,
    _build_db_session_factory,
)
from src.middlewares.error_handler import ServiceUnavailableError

TEST_DB_URL = "postgresql+asyncpg://postgres:postgres@localhost:5432/app"


class _FakeTransaction:
    def __init__(self, connection: "_FakeAsyncpgConnection") -> None:
        self._connection = connection

    async def start(self) -> None:
        await asyncio.sleep(0)
        self._connection._ensure_open()

    async def commit(self) -> None:
        await asyncio.sleep(0)
        self._connection._ensure_open()

    async def rollback(self) -> None:
        await asyncio.sleep(0)
        self._connection._ensure_open()


class _FakePreparedStatement:
    def __init__(self, connection: "_FakeAsyncpgConnection", query: str) -> None:
        self._connection = connection
        self._query = query

    def get_attributes(self) -> list[Any]:
        return [SimpleNamespace(name="result", type=SimpleNamespace(oid=23))]

    def get_parameters(self) -> list[Any]:
        return []

    async def fetch(self, *_args: Any, **_kwargs: Any) -> list[tuple[Any, ...]]:
        await asyncio.sleep(0)
        self._connection._ensure_open()
        query = self._query.lower()
        if "pg_backend_pid" in query:
            return [(self._connection.backend_pid,)]
        if "version()" in query:
            return [("PostgreSQL 16.4 on x86_64-pc-linux-gnu",)]
        if "current_schema" in query:
            return [("public",)]
        if "standard_conforming_strings" in query:
            return [("on",)]
        if "show transaction isolation level" in query:
            return [("read committed",)]
        return [(1,)]

    def get_statusmsg(self) -> str:
        return "SELECT 1"


class _FakeAsyncpgConnection:
    def __init__(
        self,
        server: "_FakePostgresServer",
        backend_pid: int,
        server_settings: dict[str, str],
    ) -> None:
        self._server = server
        self.backend_pid = backend_pid
        self.server_settings = dict(server_settings)
        self._closed = False
        self.reserved_slot: int | None = None
        self.ping_count = 0

    def _ensure_open(self) -> None:
        if self._closed:
            raise asyncpg.InterfaceError("connection is closed")

    def is_closed(self) -> bool:
        return self._closed

    def get_server_version(self) -> tuple[int, int, int]:
        return (16, 4, 0)

    async def set_type_codec(self, *_args: Any, **_kwargs: Any) -> None:
        await asyncio.sleep(0)

    def transaction(self, *_args: Any, **_kwargs: Any) -> _FakeTransaction:
        self._ensure_open()
        return _FakeTransaction(self)

    async def prepare(self, query: str, **_kwargs: Any) -> _FakePreparedStatement:
        await asyncio.sleep(0)
        self._ensure_open()
        return _FakePreparedStatement(self, query)

    async def fetchval(self, query: str, *args: Any) -> Any:
        await asyncio.sleep(0)
        self._ensure_open()
        if "pg_try_advisory_lock" in query:
            budget = int(args[0])
            slot = self._server.acquire_slot(self, budget)
            self.reserved_slot = slot
            return slot
        return 1

    async def fetchrow(self, query: str, *_args: Any) -> Any:
        await asyncio.sleep(0)
        self.ping_count += 1
        self._ensure_open()
        return (query,)

    async def close(self) -> None:
        await asyncio.sleep(0)
        self.force_close()

    def terminate(self) -> None:
        self.force_close()

    def force_close(self) -> None:
        if not self._closed:
            self._closed = True
            self._server.release_slot(self)


class _FakePostgresServer:
    def __init__(self, *, max_connections: int = 100) -> None:
        self.max_connections = max_connections
        self._next_pid = 1000
        self.held_slots: dict[int, _FakeAsyncpgConnection] = {}
        self.connections: list[_FakeAsyncpgConnection] = []
        self.connect_calls: list[dict[str, Any]] = []

    async def connect(self, *args: Any, **kwargs: Any) -> _FakeAsyncpgConnection:
        await asyncio.sleep(0)
        self.connect_calls.append({"args": args, "kwargs": dict(kwargs)})
        self._next_pid += 1
        conn = _FakeAsyncpgConnection(
            self,
            backend_pid=self._next_pid,
            server_settings=kwargs.get("server_settings") or {},
        )
        self.connections.append(conn)
        return conn

    def acquire_slot(
        self,
        connection: _FakeAsyncpgConnection,
        budget: int,
    ) -> int | None:
        effective_budget = min(budget, self.max_connections // 3)
        for slot in range(1, effective_budget + 1):
            if slot not in self.held_slots:
                self.held_slots[slot] = connection
                return slot
        return None

    def release_slot(self, connection: _FakeAsyncpgConnection) -> None:
        if connection.reserved_slot is not None:
            if self.held_slots.get(connection.reserved_slot) is connection:
                del self.held_slots[connection.reserved_slot]
            connection.reserved_slot = None

    def expire_idle_sessions(self) -> int:
        """Simulate PostgreSQL terminating sessions after idle_session_timeout."""
        reclaimed = 0
        for connection in list(self.connections):
            if not connection.is_closed() and int(connection.server_settings.get("idle_session_timeout", "0")) > 0:
                connection.force_close()
                reclaimed += 1
        return reclaimed


class TestDbEnginePolicy:
    def test_connect_args_include_application_name_and_default_idle_session_timeout(self) -> None:
        settings = Settings.model_construct(database_url=TEST_DB_URL)

        connect_args = _build_db_connect_args(settings)

        assert connect_args == {
            "server_settings": {
                "application_name": "biblio-api",
                "idle_session_timeout": str(round(API_IDLE_SESSION_TIMEOUT_SEC * 1000)),
            }
        }

    def test_connect_args_respect_settings_override_and_module_monkeypatch(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        override = Settings.model_construct(
            database_url=TEST_DB_URL,
            db_idle_session_timeout_sec=12.5,
        )
        assert _build_db_connect_args(override)["server_settings"]["idle_session_timeout"] == "12500"

        monkeypatch.setattr(dependencies, "API_IDLE_SESSION_TIMEOUT_SEC", 0.5)
        default_settings = Settings.model_construct(database_url=TEST_DB_URL)
        assert _build_db_connect_args(default_settings)["server_settings"]["idle_session_timeout"] == "500"

    @pytest.mark.parametrize("bad_timeout", [0, -1, float("inf"), float("nan"), True])
    def test_invalid_idle_session_timeout_is_rejected(
        self,
        monkeypatch: pytest.MonkeyPatch,
        bad_timeout: Any,
    ) -> None:
        monkeypatch.setattr(dependencies, "API_IDLE_SESSION_TIMEOUT_SEC", bad_timeout)
        settings = Settings.model_construct(database_url=TEST_DB_URL)

        with pytest.raises(ValueError, match="idle session timeout"):
            _build_db_session_factory(settings)

    def test_engine_enables_pre_ping_lifo_and_fixed_pool_size(self) -> None:
        factory = _build_db_session_factory(Settings.model_construct(database_url=TEST_DB_URL))
        pool = factory.kw["bind"].sync_engine.pool

        assert pool.size() == API_POOL_SIZE
        assert pool._max_overflow == 0
        assert pool._pre_ping is True
        assert pool._pool.use_lifo is True


class TestIdleSessionReclamationAndBudget:
    @pytest.mark.asyncio
    async def test_idle_session_reclamation_frees_budget_for_new_replica_and_pre_ping_reconnects(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        server = _FakePostgresServer(max_connections=100)
        monkeypatch.setattr(asyncpg, "connect", server.connect)
        monkeypatch.setattr(dependencies, "API_CONNECTION_BUDGET", 2)
        settings = Settings.model_construct(database_url=TEST_DB_URL)
        replica_one = _build_db_session_factory(settings)
        replica_two = _build_db_session_factory(settings)
        replica_three = _build_db_session_factory(settings)

        try:
            # Replica 1 bursts to 2 concurrent connections, occupying the full global budget.
            async with replica_one() as session_a, replica_one() as session_b:
                pid_a = await session_a.scalar(text("SELECT pg_backend_pid()"))
                pid_b = await session_b.scalar(text("SELECT pg_backend_pid()"))
            assert pid_a != pid_b
            assert len(server.held_slots) == 2

            # While Replica 1 holds its idle sessions, Replica 2 hits the global budget limit (503).
            async with replica_two() as session:
                with pytest.raises(ServiceUnavailableError, match="budget"):
                    await session.scalar(text("SELECT 1"))

            # PostgreSQL reclaims idle sessions with zero checkouts on Replica 1.
            assert server.expire_idle_sessions() == 2
            assert len(server.held_slots) == 0

            # Replica 2 now acquires a slot immediately without waiting for Replica 1 to checkout.
            async with replica_two() as session:
                replica_two_pid = await session.scalar(text("SELECT pg_backend_pid()"))
            assert replica_two_pid not in {pid_a, pid_b}
            assert len(server.held_slots) == 1

            # Replica 1 receives a new request; pre_ping detects termination and reconnects cleanly.
            async with replica_one() as session:
                reconnected_pid = await session.scalar(text("SELECT pg_backend_pid()"))
            assert reconnected_pid not in {pid_a, pid_b, replica_two_pid}
            assert len(server.held_slots) == 2

            # A follow-up sequential request reuses the newly reconnected LIFO slot instead of reopening the second expired slot.
            async with replica_one() as session:
                reused_pid = await session.scalar(text("SELECT pg_backend_pid()"))
            assert reused_pid == reconnected_pid
            assert len(server.held_slots) == 2

            # Global budget is still enforced across active replicas.
            async with replica_three() as session:
                with pytest.raises(ServiceUnavailableError, match="budget"):
                    await session.scalar(text("SELECT 1"))
        finally:
            await replica_one.kw["bind"].dispose()
            await replica_two.kw["bind"].dispose()
            await replica_three.kw["bind"].dispose()
        assert len(server.held_slots) == 0

    @pytest.mark.asyncio
    async def test_budget_exhaustion_during_pre_ping_reconnect_does_not_leak_pool_slot(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        server = _FakePostgresServer(max_connections=100)
        monkeypatch.setattr(asyncpg, "connect", server.connect)
        monkeypatch.setattr(dependencies, "API_CONNECTION_BUDGET", 1)
        settings = Settings.model_construct(database_url=TEST_DB_URL)
        replica_one = _build_db_session_factory(settings)
        replica_two = _build_db_session_factory(settings)

        try:
            async with replica_one() as session:
                first_pid = await session.scalar(text("SELECT pg_backend_pid()"))

            assert server.expire_idle_sessions() == 1
            assert len(server.held_slots) == 0

            async with replica_two() as session:
                second_pid = await session.scalar(text("SELECT pg_backend_pid()"))
            assert second_pid != first_pid
            assert len(server.held_slots) == 1

            # Replica 1 tries to reconnect via pre_ping while Replica 2 holds the sole slot.
            async with replica_one() as session:
                with pytest.raises(ServiceUnavailableError, match="budget"):
                    await session.scalar(text("SELECT 1"))

            # Freeing Replica 2 allows Replica 1 to reconnect cleanly without any leaked slot.
            await replica_two.kw["bind"].dispose()
            assert len(server.held_slots) == 0

            async with replica_one() as session:
                recovered_pid = await session.scalar(text("SELECT pg_backend_pid()"))
            assert recovered_pid not in {first_pid, second_pid}
            assert len(server.held_slots) == 1
        finally:
            await replica_one.kw["bind"].dispose()
            await replica_two.kw["bind"].dispose()

    @pytest.mark.asyncio
    async def test_lifo_reuses_hot_connection_so_excess_burst_connections_stay_idle(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        server = _FakePostgresServer(max_connections=100)
        monkeypatch.setattr(asyncpg, "connect", server.connect)
        monkeypatch.setattr(dependencies, "API_CONNECTION_BUDGET", 4)
        factory = _build_db_session_factory(Settings.model_construct(database_url=TEST_DB_URL))

        try:
            async with factory() as first, factory() as second:
                pid_first = await first.scalar(text("SELECT pg_backend_pid()"))
                pid_second = await second.scalar(text("SELECT pg_backend_pid()"))
            assert pid_first != pid_second

            observed_pids = []
            for _ in range(5):
                async with factory() as session:
                    observed_pids.append(await session.scalar(text("SELECT pg_backend_pid()")))

            # Sequential traffic keeps reusing a single LIFO connection instead of touching both.
            assert len(set(observed_pids)) == 1
        finally:
            await factory.kw["bind"].dispose()

    @pytest.mark.asyncio
    async def test_too_many_connections_error_still_maps_to_service_unavailable(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        connect = AsyncMock(side_effect=asyncpg.TooManyConnectionsError("role limit"))
        monkeypatch.setattr(asyncpg, "connect", connect)
        factory = _build_db_session_factory(Settings.model_construct(database_url=TEST_DB_URL))

        try:
            async with factory() as session:
                with pytest.raises(ServiceUnavailableError, match="connection limit"):
                    await session.scalar(text("SELECT 1"))
            connect.assert_awaited_once()
        finally:
            await factory.kw["bind"].dispose()
