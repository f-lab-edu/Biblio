"""DB 없이 0017 전환 전 점검 SQL이 읽기 전용이고 실제 스키마·큐 이름과 맞는지 확인한다."""

import re
from typing import get_args

from sqlalchemy import text

from scripts.preflight_0017_delivery import (
    LOCK_SQL,
    PreflightRow,
    load_preflight_sql,
    orphan_rows,
    stop_reasons,
)
from src.infra.broker import VideoMessageType

WRITE_KEYWORDS = re.compile(
    r"\b(INSERT|UPDATE|DELETE|TRUNCATE|DROP|ALTER|CREATE|GRANT|REVOKE|COPY|VACUUM|CALL)\b",
    re.IGNORECASE,
)


def _sql_without_comments() -> str:
    return "\n".join(line.split("--", 1)[0] for line in load_preflight_sql().splitlines())


def _row(finding: str, target_id: str | None = None) -> PreflightRow:
    return PreflightRow(finding, target_id, None, None, None, 1, None, None)


class TestPreflightSqlShape:
    def test_has_only_select_statements(self) -> None:
        body = _sql_without_comments()

        assert WRITE_KEYWORDS.search(body) is None
        assert body.count(";") == 1
        assert "pgmq.send" not in body and "pgmq.archive" not in body

    def test_compiles_without_bind_parameters(self) -> None:
        assert text(load_preflight_sql()).compile().params == {}

    def test_reads_every_video_message_queue_by_its_message_type(self) -> None:
        body = _sql_without_comments()

        for message_type in get_args(VideoMessageType):
            assert f"pgmq.q_{message_type.lower()}" in body
            assert f"pgmq.a_{message_type.lower()}" in body

    def test_reports_every_resolvable_orphan_kind(self) -> None:
        body = load_preflight_sql()

        assert all(f"'{finding}'" in body for finding in LOCK_SQL)


class TestStopReasons:
    def test_invalid_delivery_blocks_migration_even_when_a_valid_message_covers_the_target(self) -> None:
        invalid = PreflightRow("INVALID_MESSAGE", "42", None, "DELETE_REQUEST", None, 1, None, None)

        assert orphan_rows([invalid]) == []
        assert stop_reasons([_row("WAITING_DELETING_VIDEO"), invalid]) == ["INVALID_MESSAGE DELETE_REQUEST/42"]

    def test_waiting_and_invisible_rows_do_not_stop_the_migration(self) -> None:
        rows = [_row("WAITING_UPLOADED"), _row("INVISIBLE_MESSAGES")]

        assert orphan_rows(rows) == []
        assert stop_reasons(rows) == []

    def test_each_orphan_blocks_the_migration(self) -> None:
        rows = [_row("ORPHAN_UPLOADED", "video-1"), _row("WAITING_UPLOADED")]

        assert stop_reasons(rows) == ["ORPHAN_UPLOADED video-1"]
