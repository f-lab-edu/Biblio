import pytest

from tests.db_safety import NonEmptyTestDatabaseError, USER_TABLES_SQL, ensure_database_is_empty


class _Rows:
    def __init__(self, values: list) -> None:
        self._values = values

    def scalars(self) -> "_Rows":
        return self

    def all(self) -> list:
        return self._values

    def scalar_one(self):
        return self._values[0]


class FakeConnection:
    def __init__(self, tables: list[str], alembic_rows: int = 0) -> None:
        self.tables = tables
        self.alembic_rows = alembic_rows
        self.statements: list[str] = []

    async def execute(self, statement) -> _Rows:
        sql = str(statement)
        self.statements.append(sql)
        if "alembic_version" in sql:
            return _Rows([self.alembic_rows])
        return _Rows(list(self.tables))


class TestEnsureDatabaseIsEmpty:
    @pytest.mark.asyncio
    async def test_accepts_database_without_user_tables(self) -> None:
        connection = FakeConnection([])

        await ensure_database_is_empty(connection)

        assert all("TRUNCATE" not in statement for statement in connection.statements)

    @pytest.mark.asyncio
    async def test_rejects_project_table_alone(self) -> None:
        with pytest.raises(NonEmptyTestDatabaseError, match="public.project"):
            await ensure_database_is_empty(FakeConnection(["public.project"]))

    @pytest.mark.asyncio
    async def test_accepts_empty_alembic_version_left_by_previous_run(self) -> None:
        await ensure_database_is_empty(FakeConnection(["public.alembic_version"], alembic_rows=0))

    @pytest.mark.asyncio
    async def test_rejects_alembic_version_with_revision(self) -> None:
        with pytest.raises(NonEmptyTestDatabaseError, match="alembic_version"):
            await ensure_database_is_empty(FakeConnection(["public.alembic_version"], alembic_rows=1))

    def test_sql_skips_extension_members_and_pgmq_metadata(self) -> None:
        sql = str(USER_TABLES_SQL)

        assert "deptype = 'e'" in sql
        assert "notify_insert_throttle" in sql
