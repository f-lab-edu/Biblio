"""임시 *_test DB에서 확장·pgmq 메타데이터와 사용자 테이블을 실제로 구분하는지 확인한다.

PGMQ_TEST_DATABASE_URL이 가리키는 DB는 건드리지 않고 새 임시 DB를 만들었다가 지운다.
PGMQ는 SQL로 설치되므로 *_test DB를 템플릿으로 복제해 PGMQ 스키마를 가져온다.
"""

import os
from collections.abc import AsyncGenerator
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from tests.db_safety import NonEmptyTestDatabaseError, ensure_database_is_empty

ADMIN_DATABASE_URL = os.environ.get("PGMQ_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(ADMIN_DATABASE_URL is None, reason="PGMQ_TEST_DATABASE_URL is required.")


async def _run_autocommit(url, statement: str) -> None:
    engine = create_async_engine(url, isolation_level="AUTOCOMMIT")
    try:
        async with engine.connect() as connection:
            await connection.execute(text(statement))
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def scratch_connection() -> AsyncGenerator[AsyncConnection, None]:
    admin_url = make_url(ADMIN_DATABASE_URL)
    if not (admin_url.database or "").endswith("_test"):
        pytest.fail("Use a disposable *_test database")
    name = f"db_safety_{uuid4().hex[:10]}_test"
    maintenance_url = admin_url.set(database="postgres")
    await _run_autocommit(maintenance_url, f'CREATE DATABASE "{name}" TEMPLATE "{admin_url.database}"')
    engine = create_async_engine(admin_url.set(database=name))
    try:
        async with engine.begin() as connection:
            for extension in ("pgcrypto", "vector"):
                await connection.execute(text(f"CREATE EXTENSION IF NOT EXISTS {extension}"))
        async with engine.connect() as connection:
            yield connection
    finally:
        await engine.dispose()
        await _run_autocommit(maintenance_url, f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


class TestRealDatabaseGuard:
    @pytest.mark.asyncio
    async def test_accepts_database_with_only_extensions_and_pgmq_metadata(self, scratch_connection) -> None:
        await ensure_database_is_empty(scratch_connection)

    @pytest.mark.asyncio
    async def test_rejects_project_table_alone(self, scratch_connection) -> None:
        await scratch_connection.execute(text("CREATE TABLE project (id int)"))
        await scratch_connection.commit()

        with pytest.raises(NonEmptyTestDatabaseError, match="public.project"):
            await ensure_database_is_empty(scratch_connection)

    @pytest.mark.asyncio
    async def test_accepts_empty_alembic_version(self, scratch_connection) -> None:
        await scratch_connection.execute(text("CREATE TABLE IF NOT EXISTS alembic_version (version_num varchar(32) NOT NULL)"))
        await scratch_connection.commit()

        await ensure_database_is_empty(scratch_connection)

    @pytest.mark.asyncio
    async def test_rejects_alembic_version_that_holds_a_revision(self, scratch_connection) -> None:
        await scratch_connection.execute(
            text("CREATE TABLE IF NOT EXISTS alembic_version (version_num varchar(32) NOT NULL)")
        )
        await scratch_connection.execute(text("INSERT INTO alembic_version VALUES ('0001')"))
        await scratch_connection.commit()

        with pytest.raises(NonEmptyTestDatabaseError, match="alembic_version"):
            await ensure_database_is_empty(scratch_connection)
