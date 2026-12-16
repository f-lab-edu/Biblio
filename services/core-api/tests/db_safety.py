"""파괴적 DDL·TRUNCATE 전에 시험 DB가 비어 있는지 확인한다.

같은 규칙이 services/pipeline-worker/tests/db_safety.py에도 있다. 두 서비스는 시험 지원 코드를
공유하는 패키지가 없어 임시로 따로 두며, 규칙을 바꿀 때는 두 파일을 함께 고친다.
"""

import asyncio

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

# 확장(pgcrypto·vector·pgmq)이 소유한 테이블과 pgmq 메타데이터는 사용자 테이블로 보지 않는다.
USER_TABLES_SQL = text(
    """
    SELECT n.nspname || '.' || c.relname
    FROM pg_class AS c
    JOIN pg_namespace AS n ON n.oid = c.relnamespace
    WHERE c.relkind IN ('r', 'p', 'f', 'm', 'v')
      AND n.nspname NOT IN ('pg_catalog', 'information_schema')
      AND n.nspname NOT LIKE 'pg_toast%'
      AND n.nspname NOT LIKE 'pg_temp%'
      AND NOT EXISTS (
          SELECT 1 FROM pg_depend AS d
          WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid AND d.deptype = 'e'
      )
      AND NOT (n.nspname = 'pgmq' AND c.relname IN ('meta', 'notify_insert_throttle'))
    ORDER BY 1
    LIMIT 20
    """
)
ALEMBIC_VERSION_TABLE = "public.alembic_version"


class NonEmptyTestDatabaseError(RuntimeError):
    pass


async def list_user_tables(connection: AsyncConnection) -> list[str]:
    names = list((await connection.execute(USER_TABLES_SQL)).scalars().all())
    if ALEMBIC_VERSION_TABLE in names:
        revisions = (await connection.execute(text("SELECT count(*) FROM public.alembic_version"))).scalar_one()
        if revisions == 0:
            names.remove(ALEMBIC_VERSION_TABLE)
    return names


async def ensure_database_is_empty(connection: AsyncConnection) -> None:
    names = await list_user_tables(connection)
    if names:
        raise NonEmptyTestDatabaseError(
            "Refusing destructive test setup: the database already has user tables: " + ", ".join(names)
        )


async def _ensure_url_is_empty(database_url: str) -> None:
    engine = create_async_engine(database_url)
    try:
        async with engine.connect() as connection:
            await ensure_database_is_empty(connection)
    finally:
        await engine.dispose()


def ensure_url_is_empty(database_url: str) -> None:
    asyncio.run(_ensure_url_is_empty(database_url))
