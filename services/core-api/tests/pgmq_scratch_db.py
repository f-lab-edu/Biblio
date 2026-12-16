"""PGMQ가 SQL로 설치된 *_test DB를 복제해 깨끗한 임시 DB를 만들고 정리한다.

전체 core-api 테스트에서 CORE_TEST_POSTGRES_URL과 PGMQ_TEST_DATABASE_URL이 같은 DB를 가리키면
세션 픽스처(migrated_database)가 먼저 마이그레이션을 적용한다. 원본 DB는 건드리지 않고 복제한
임시 DB의 public 스키마와 복제된 큐만 비워 PGMQ 함수·메타데이터와 기본 확장만 남긴다.
"""

import asyncio
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.engine import URL
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

_CLONE_RETRY_ATTEMPTS = 5
_CLONE_RETRY_DELAY_SEC = 0.1
_OBJECT_IN_USE_SQLSTATE = "55006"
_DROP_CLONED_QUEUES_SQL = """
DO $$
DECLARE
    queue_row record;
BEGIN
    IF to_regclass('pgmq.meta') IS NOT NULL THEN
        FOR queue_row IN SELECT queue_name FROM pgmq.meta LOOP
            PERFORM pgmq.drop_queue(queue_row.queue_name);
        END LOOP;
    END IF;
END $$;
"""


async def _run_autocommit(url: URL, statement: str) -> None:
    engine = create_async_engine(url, isolation_level="AUTOCOMMIT")
    try:
        async with engine.connect() as connection:
            await connection.execute(text(statement))
    finally:
        await engine.dispose()


def _is_object_in_use(exc: DBAPIError) -> bool:
    orig = exc.orig
    sqlstate = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    return sqlstate == _OBJECT_IN_USE_SQLSTATE


async def _clone_template_database(maintenance_url: URL, template_name: str, scratch_name: str) -> None:
    statement = f'CREATE DATABASE "{scratch_name}" TEMPLATE "{template_name}"'
    for attempt in range(_CLONE_RETRY_ATTEMPTS):
        try:
            await _run_autocommit(maintenance_url, statement)
            return
        except DBAPIError as exc:
            if not _is_object_in_use(exc) or attempt + 1 == _CLONE_RETRY_ATTEMPTS:
                raise
            await asyncio.sleep(_CLONE_RETRY_DELAY_SEC)


async def _reset_scratch_database(scratch_url: URL) -> None:
    engine = create_async_engine(scratch_url)
    try:
        async with engine.begin() as connection:
            await connection.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
            await connection.execute(text("CREATE SCHEMA public"))
            await connection.execute(text(_DROP_CLONED_QUEUES_SQL))
            for extension in ("pgcrypto", "vector"):
                await connection.execute(text(f"CREATE EXTENSION IF NOT EXISTS {extension}"))
    finally:
        await engine.dispose()


async def create_clean_pgmq_scratch_database(admin_url: URL, prefix: str) -> tuple[str, URL]:
    template_name = admin_url.database or ""
    if not template_name.endswith("_test"):
        raise ValueError("Use a disposable *_test database")
    scratch_name = f"{prefix}_{uuid4().hex[:10]}_test"
    maintenance_url = admin_url.set(database="postgres")
    scratch_url = admin_url.set(database=scratch_name)
    await _clone_template_database(maintenance_url, template_name, scratch_name)
    try:
        await _reset_scratch_database(scratch_url)
    except Exception:
        await drop_scratch_database(admin_url, scratch_name)
        raise
    return scratch_name, scratch_url


async def drop_scratch_database(admin_url: URL, database_name: str) -> None:
    maintenance_url = admin_url.set(database="postgres")
    await _run_autocommit(maintenance_url, f'DROP DATABASE IF EXISTS "{database_name}" WITH (FORCE)')
