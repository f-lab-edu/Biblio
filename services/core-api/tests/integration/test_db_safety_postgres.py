"""임시 *_test DB에서 확장·pgmq 메타데이터와 사용자 테이블을 실제로 구분하는지 확인한다.

PGMQ_TEST_DATABASE_URL이 가리키는 DB는 건드리지 않고 새 임시 DB를 만들었다가 지운다.
PGMQ는 SQL로 설치되므로 *_test DB를 템플릿으로 복제해 PGMQ 스키마를 가져온 뒤,
복제한 임시 DB의 public 스키마와 큐만 비워 전체 테스트 세션 중 마이그레이션된 DB와도 충돌하지 않게 한다.
"""

import os
from collections.abc import AsyncGenerator

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from tests.db_safety import NonEmptyTestDatabaseError, ensure_database_is_empty
from tests.pgmq_scratch_db import create_clean_pgmq_scratch_database, drop_scratch_database

ADMIN_DATABASE_URL = os.environ.get("PGMQ_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(ADMIN_DATABASE_URL is None, reason="PGMQ_TEST_DATABASE_URL is required.")


@pytest_asyncio.fixture
async def scratch_connection() -> AsyncGenerator[AsyncConnection, None]:
    admin_url = make_url(ADMIN_DATABASE_URL)
    if not (admin_url.database or "").endswith("_test"):
        pytest.fail("Use a disposable *_test database")
    name, scratch_url = await create_clean_pgmq_scratch_database(admin_url, "db_safety")
    engine = create_async_engine(scratch_url)
    try:
        async with engine.connect() as connection:
            yield connection
    finally:
        await engine.dispose()
        await drop_scratch_database(admin_url, name)


class TestRealDatabaseGuard:
    @pytest.mark.asyncio
    async def test_accepts_database_with_only_extensions_and_pgmq_metadata(self, scratch_connection) -> None:
        await ensure_database_is_empty(scratch_connection)

    @pytest.mark.asyncio
    async def test_rejects_project_table_alone(self, scratch_connection) -> None:
        await scratch_connection.execute(text("CREATE TABLE project (id int)"))
        await scratch_connection.commit()

        with pytest.raises(NonEmptyTestDatabaseError) as exc_info:
            await ensure_database_is_empty(scratch_connection)
        assert str(exc_info.value).endswith(": public.project")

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

        with pytest.raises(NonEmptyTestDatabaseError) as exc_info:
            await ensure_database_is_empty(scratch_connection)
        assert str(exc_info.value).endswith(": public.alembic_version")
