"""파괴적 DDL·TRUNCATE 전에 시험 DB가 비어 있는지 확인하는 규칙의 단일 구현.

DB 드라이버에 의존하지 않도록 쿼리 실행은 호출자가 넘기는 함수로 받는다.
각 서비스의 tests/db_safety.py가 자기 드라이버(SQLAlchemy, asyncpg)에 맞춰 연결한다.
서비스 pytest 설정의 pythonpath에 ../../packages/test-support를 추가해 불러온다.
"""

from collections.abc import Awaitable, Callable

# 확장(pgcrypto·vector·pgmq)이 소유한 테이블과 pgmq 메타데이터는 사용자 테이블로 보지 않는다.
USER_TABLES_SQL = """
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
ALEMBIC_VERSION_TABLE = "public.alembic_version"
COUNT_REVISIONS_SQL = "SELECT count(*) FROM public.alembic_version"


class NonEmptyTestDatabaseError(RuntimeError):
    pass


async def list_user_tables(
    fetch_table_names: Callable[[str], Awaitable[list[str]]],
    fetch_count: Callable[[str], Awaitable[int]],
) -> list[str]:
    """이전 실행이 남긴 빈 alembic_version은 사용자 테이블로 세지 않는다."""
    names = list(await fetch_table_names(USER_TABLES_SQL))
    if ALEMBIC_VERSION_TABLE in names and await fetch_count(COUNT_REVISIONS_SQL) == 0:
        names.remove(ALEMBIC_VERSION_TABLE)
    return names


async def ensure_database_is_empty(
    fetch_table_names: Callable[[str], Awaitable[list[str]]],
    fetch_count: Callable[[str], Awaitable[int]],
) -> None:
    names = await list_user_tables(fetch_table_names, fetch_count)
    if names:
        raise NonEmptyTestDatabaseError(
            "Refusing destructive test setup: the database already has user tables: " + ", ".join(names)
        )
