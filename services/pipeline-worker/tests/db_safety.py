"""공통 시험 DB 안전 규칙(packages/test-support)을 asyncpg 연결에 맞춘다."""

from typing import Any

from biblio_test_support.db_safety import (
    NonEmptyTestDatabaseError,
    USER_TABLES_SQL,
    ensure_database_is_empty as ensure_empty,
)

__all__ = ["NonEmptyTestDatabaseError", "USER_TABLES_SQL", "ensure_database_is_empty"]


async def ensure_database_is_empty(connection: Any) -> None:
    async def fetch_table_names(sql: str) -> list[str]:
        return [row[0] for row in await connection.fetch(sql)]

    async def fetch_count(sql: str) -> int:
        return int(await connection.fetchval(sql))

    await ensure_empty(fetch_table_names, fetch_count)
