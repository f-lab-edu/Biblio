import asyncio
from unittest.mock import AsyncMock

import asyncpg
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from src.core import dependencies
from src.core.config import Settings
from src.core.dependencies import _build_db_session_factory
from src.main import create_app
from src.middlewares.error_handler import ServiceUnavailableError


@pytest.mark.asyncio
async def test_pre_ping_replaces_terminated_pooled_connection(
    postgres_url: str,
) -> None:
    settings = Settings(
        _env_file=None,
        GCP_PROJECT_ID="test-project",
        GCS_VIDEO_BUCKET_NAME="test-bucket",
        JWT_SECRET_KEY="test-jwt-key",
        DATABASE_URL=postgres_url,
    )
    session_factory = _build_db_session_factory(settings)
    app_engine = session_factory.kw["bind"]
    assert isinstance(app_engine, AsyncEngine)

    admin_engine = create_async_engine(postgres_url)
    connection_terminated = asyncio.Event()

    try:
        async with session_factory() as session:
            terminated_backend_pid = await session.scalar(
                text("SELECT pg_backend_pid()")
            )

            app_connection = await session.connection()
            pooled_connection = await app_connection.get_raw_connection()
            driver_connection = pooled_connection.driver_connection
            driver_connection.add_termination_listener(
                lambda _: connection_terminated.set()
            )

        assert terminated_backend_pid is not None

        async with admin_engine.begin() as connection:
            terminated = await connection.scalar(
                text("SELECT pg_terminate_backend(:pid)"),
                {"pid": terminated_backend_pid},
            )

        assert terminated is True

        await asyncio.wait_for(
            connection_terminated.wait(),
            timeout=1.0,
        )

        async with session_factory() as session:
            replacement_backend_pid = await session.scalar(
                text("SELECT pg_backend_pid()")
            )

        assert replacement_backend_pid is not None
        assert replacement_backend_pid != terminated_backend_pid
    finally:
        await app_engine.dispose()
        await admin_engine.dispose()


@pytest.mark.asyncio
async def test_database_budget_is_shared_by_pools_and_freed_on_close(postgres_url, monkeypatch):
    monkeypatch.setattr(dependencies, "API_CONNECTION_BUDGET", 2)
    settings = Settings.model_construct(database_url=postgres_url)
    factories = [_build_db_session_factory(settings) for _ in range(3)]
    try:
        for factory in factories[:2]:
            async with factory() as session:
                assert await session.scalar(text("SELECT 1")) == 1
        async with factories[2]() as session:
            with pytest.raises(ServiceUnavailableError, match="budget"):
                await session.scalar(text("SELECT 1"))
        await factories[0].kw["bind"].dispose()
        async with factories[2]() as session:
            assert await session.scalar(text("SELECT 1")) == 1
    finally:
        for factory in factories:
            await factory.kw["bind"].dispose()


@pytest.mark.asyncio
async def test_app_lifespan_returns_only_owned_connections(postgres_url, monkeypatch):
    monkeypatch.setattr(dependencies, "API_CONNECTION_BUDGET", 1)
    settings = Settings.model_construct(database_url=postgres_url)
    app = create_app(settings)
    external = _build_db_session_factory(settings)
    try:
        async with app.router.lifespan_context(app):
            factory = dependencies.get_db_session_factory(app.state.container)
            async with factory() as session:
                assert await session.scalar(text("SELECT 1")) == 1
        async with app.router.lifespan_context(app):
            app.state.container.db_session_factory = external
            async with external() as session:
                assert await session.scalar(text("SELECT 1")) == 1
        assert external.kw["bind"].pool.checkedin() == 1
    finally:
        await external.kw["bind"].dispose()


@pytest.mark.asyncio
async def test_login_capacity_error_maps_to_retryable_api_error(postgres_url, monkeypatch):
    connect = AsyncMock(side_effect=asyncpg.TooManyConnectionsError("role limit"))
    monkeypatch.setattr(asyncpg, "connect", connect)
    factory = _build_db_session_factory(Settings.model_construct(database_url=postgres_url))
    try:
        async with factory() as session:
            with pytest.raises(ServiceUnavailableError, match="connection limit"):
                await session.scalar(text("SELECT 1"))
        connect.assert_awaited_once()
    finally:
        await factory.kw["bind"].dispose()


@pytest.mark.asyncio
async def test_idle_session_timeout_reclaims_lock_for_new_replica_and_pre_ping_reconnects(
    postgres_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(dependencies, "API_CONNECTION_BUDGET", 1)
    monkeypatch.setattr(dependencies, "API_IDLE_SESSION_TIMEOUT_SEC", 0.5)
    settings = Settings.model_construct(database_url=postgres_url)
    replica_one = _build_db_session_factory(settings)
    replica_two = _build_db_session_factory(settings)
    idle_closed = asyncio.Event()

    try:
        async with replica_one() as session:
            configured_timeout = await session.scalar(text("SHOW idle_session_timeout"))
            first_pid = await session.scalar(text("SELECT pg_backend_pid()"))
            app_connection = await session.connection()
            pooled_connection = await app_connection.get_raw_connection()
            pooled_connection.driver_connection.add_termination_listener(
                lambda _: idle_closed.set()
            )

        assert configured_timeout == "500ms"
        assert first_pid is not None

        async with replica_two() as session:
            with pytest.raises(ServiceUnavailableError, match="budget"):
                await session.scalar(text("SELECT 1"))

        # Wait with zero checkouts on replica_one so PostgreSQL reclaims the idle session itself.
        await asyncio.wait_for(idle_closed.wait(), timeout=3.0)

        async with replica_two() as session:
            replica_two_pid = await session.scalar(text("SELECT pg_backend_pid()"))
        assert replica_two_pid is not None
        assert replica_two_pid != first_pid

        await replica_two.kw["bind"].dispose()

        async with replica_one() as session:
            reconnected_pid = await session.scalar(text("SELECT pg_backend_pid()"))
        assert reconnected_pid is not None
        assert reconnected_pid != first_pid
    finally:
        await replica_one.kw["bind"].dispose()
        await replica_two.kw["bind"].dispose()
