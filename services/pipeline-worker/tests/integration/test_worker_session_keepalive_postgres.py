"""PostgreSQL integration check for WorkerSession TCP keepalive parameters.

Requires PIPELINE_TEST_POSTGRES_URL pointing to a disposable empty *_test DB.
"""
import os

import asyncpg
import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from src.bootstrap import build_worker_engine
from src.infra.db.models import Base
from src.infra.queue.worker_session import WorkerSession
from tests.db_safety import NonEmptyTestDatabaseError, ensure_database_is_empty

POSTGRES_URL = os.getenv("PIPELINE_TEST_POSTGRES_URL")
pytestmark = pytest.mark.skipif(not POSTGRES_URL, reason="PIPELINE_TEST_POSTGRES_URL is required")
QUEUE = "NORMALIZE_VIDEO"


@pytest_asyncio.fixture
async def empty_postgres():
    url = make_url(POSTGRES_URL)
    if not url.database or not url.database.endswith("_test"):
        pytest.fail("Use a disposable *_test database")
    dsn = POSTGRES_URL.replace("+asyncpg", "")
    db = await asyncpg.connect(dsn)
    try:
        await ensure_database_is_empty(db)
        if await db.fetchval("SELECT to_regclass('pgmq.q_normalize_video') IS NOT NULL"):
            raise NonEmptyTestDatabaseError(f"The {QUEUE} queue already exists")
    except NonEmptyTestDatabaseError as exc:
        await db.close()
        pytest.fail(str(exc))
    engine = create_async_engine(POSTGRES_URL, pool_size=2, max_overflow=0)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        await db.execute("SELECT pgmq.create($1)", QUEUE)
        yield dsn
    finally:
        await db.execute("SELECT pgmq.drop_queue($1)", QUEUE)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.drop_all)
        await engine.dispose()
        await db.close()


@pytest.mark.asyncio
async def test_owner_session_sets_postgresql_tcp_keepalives_without_affecting_orm_pool(
    empty_postgres: str,
) -> None:
    owner = await WorkerSession.open(
        empty_postgres,
        {QUEUE: 1},
        db_budget=4,
        pool_size=1,
        tcp_keepalives_idle_sec=21,
        tcp_keepalives_interval_sec=7,
        tcp_keepalives_count=4,
    )
    orm_engine = build_worker_engine(POSTGRES_URL, pool_size=1)
    try:
        async with owner.acquire() as conn:
            owner_app = await conn.fetchval("SHOW application_name")
            owner_idle = await conn.fetchval("SHOW tcp_keepalives_idle")
            owner_interval = await conn.fetchval("SHOW tcp_keepalives_interval")
            owner_count = await conn.fetchval("SHOW tcp_keepalives_count")

        assert owner_app == "pipeline-owner"
        assert int(owner_idle) == 21
        assert int(owner_interval) == 7
        assert int(owner_count) == 4

        async with orm_engine.connect() as conn:
            orm_app = await conn.scalar(text("SHOW application_name"))
            orm_idle = await conn.scalar(text("SHOW tcp_keepalives_idle"))

        assert orm_app == "pipeline-orm"
        assert int(orm_idle) != 21
    finally:
        await orm_engine.dispose()
        await owner.close()
