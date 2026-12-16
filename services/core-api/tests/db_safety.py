"""공통 시험 DB 안전 규칙(packages/test-support)을 SQLAlchemy 연결에 맞춘다."""

import asyncio

from biblio_test_support.db_safety import (
    NonEmptyTestDatabaseError,
    USER_TABLES_SQL,
    ensure_database_is_empty as ensure_empty,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

__all__ = ["NonEmptyTestDatabaseError", "USER_TABLES_SQL", "ensure_database_is_empty", "ensure_url_is_empty"]


async def ensure_database_is_empty(connection: AsyncConnection) -> None:
    async def fetch_table_names(sql: str) -> list[str]:
        return list((await connection.execute(text(sql))).scalars().all())

    async def fetch_count(sql: str) -> int:
        return int((await connection.execute(text(sql))).scalar_one())

    await ensure_empty(fetch_table_names, fetch_count)


async def _ensure_url_is_empty(database_url: str) -> None:
    engine = create_async_engine(database_url)
    try:
        async with engine.connect() as connection:
            await ensure_database_is_empty(connection)
    finally:
        await engine.dispose()


def ensure_url_is_empty(database_url: str) -> None:
    asyncio.run(_ensure_url_is_empty(database_url))
