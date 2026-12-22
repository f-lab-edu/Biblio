"""0016 -> 0017 전환 전 발행 누락 점검과 단일 대상 재발행.

check는 읽기 전용 트랜잭션에서 preflight_0017_delivery.sql만 실행하고 자동 재발행하지 않는다.
republish는 운영자가 고른 대상 한 건만 행 잠금 아래에서 다시 점검한 뒤 큐에 한 번 발행한다.
check는 발행 누락 또는 INVALID_MESSAGE가 있으면 종료 코드 2를 반환한다.
같은 큐에 INVALID_MESSAGE가 있으면 운영자가 해당 배달을 확인하고 해결한 뒤 재발행한다.

사용 예(services/core-api에서, 구버전 API와 워커를 모두 멈춘 뒤):
    DATABASE_URL=postgresql+asyncpg://... python -m scripts.preflight_0017_delivery check
    DATABASE_URL=... python -m scripts.preflight_0017_delivery republish ORPHAN_UPLOADED <video-id>
"""

import argparse
import asyncio
import os
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.infra.broker import build_message
from src.infra.pgmq_client import PGMQBrokerClient
from src.services.transactional_publish import publish_video_messages_in_session

PREFLIGHT_SQL_PATH = Path(__file__).with_name("preflight_0017_delivery.sql")
EXIT_CLEAN = 0
EXIT_BLOCKED = 2
EXIT_REPUBLISH_REFUSED = 3

ORPHAN_PREFIX = "ORPHAN_"
INVALID_MESSAGE = "INVALID_MESSAGE"
# 점검 결과 종류별로 발행할 메시지 종류와 행 잠금 SQL을 한 곳에 모은다.
LOCK_SQL = {
    "ORPHAN_UPLOADED": "SELECT id FROM video WHERE id = :target_id AND status = 'UPLOADED' FOR UPDATE",
    "ORPHAN_DELETING_VIDEO": "SELECT id FROM video WHERE id = :target_id AND status = 'DELETING' FOR UPDATE",
    "ORPHAN_DELETING_PROJECT": (
        "SELECT id FROM project WHERE id = :target_id AND lifecycle_state = 'DELETING' FOR UPDATE"
    ),
}


@dataclass(frozen=True, slots=True)
class PreflightRow:
    finding: str
    target_id: str | None
    project_id: str | None
    state: str | None
    updated_at: object
    item_count: int
    retry_after: object
    archived_copies: int | None

    @property
    def is_orphan(self) -> bool:
        return self.finding.startswith(ORPHAN_PREFIX)


class RepublishRefused(RuntimeError):
    """대상이 이미 대기 중이거나 더 이상 누락 상태가 아니라서 발행하지 않았다."""


def load_preflight_sql() -> str:
    return PREFLIGHT_SQL_PATH.read_text(encoding="utf-8")


async def run_preflight(session: AsyncSession) -> list[PreflightRow]:
    result = await session.execute(text(load_preflight_sql()))
    return [PreflightRow(*row) for row in result.all()]


def orphan_rows(rows: Sequence[PreflightRow]) -> list[PreflightRow]:
    return [row for row in rows if row.is_orphan]


def stop_reasons(rows: Sequence[PreflightRow]) -> list[str]:
    """0017 적용을 멈춰야 하는 이유. 비어 있어야 다음 단계로 진행한다."""
    return [
        f"{row.finding} {row.state}/{row.target_id}" if row.finding == INVALID_MESSAGE
        else f"{row.finding} {row.target_id}"
        for row in rows
        if row.is_orphan or row.finding == INVALID_MESSAGE
    ]


async def check(session_factory: async_sessionmaker[AsyncSession]) -> list[PreflightRow]:
    async with session_factory() as session:
        await session.execute(text("SET TRANSACTION READ ONLY"))
        rows = await run_preflight(session)
        await session.rollback()
    return rows


def _message_for(row_kind: str, target_id: UUID):
    trace_id = uuid4()
    if row_kind == "ORPHAN_UPLOADED":
        return build_message("PREPROCESS_REQUEST", video_ids=[target_id], trace_id=trace_id)
    if row_kind == "ORPHAN_DELETING_VIDEO":
        return build_message("DELETE_REQUEST", video_ids=[target_id], trace_id=trace_id)
    return build_message("PROJECT_DELETE_REQUEST", project_id=target_id, trace_id=trace_id)


async def republish_one(
    session_factory: async_sessionmaker[AsyncSession],
    finding: str,
    target_id: UUID,
) -> None:
    """대상 행을 잠그고 같은 점검을 다시 실행해 아직 누락 상태일 때만 메시지 한 건을 발행한다."""
    lock_sql = LOCK_SQL.get(finding)
    if lock_sql is None:
        raise RepublishRefused(f"Unsupported finding: {finding}")
    async with session_factory() as session:
        await session.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
        locked = await session.execute(text(lock_sql), {"target_id": target_id})
        if locked.first() is None:
            raise RepublishRefused("Target is not in the expected state.")
        rows = await run_preflight(session)
        if not any(row.finding == finding and row.target_id == str(target_id) for row in rows):
            raise RepublishRefused("Target already has a waiting message or was resolved.")
        message = _message_for(finding, target_id)
        queue = message.message_type
        if any(row.finding == INVALID_MESSAGE and row.state == queue for row in rows):
            raise RepublishRefused(f"Resolve invalid messages in {queue} before republishing.")
        await publish_video_messages_in_session(
            session, PGMQBrokerClient(), [message]
        )
        await session.commit()


def format_rows(rows: Sequence[PreflightRow]) -> str:
    lines = [
        "\t".join(
            str(value)
            for value in (row.finding, row.target_id, row.project_id, row.state, row.updated_at,
                          row.item_count, row.retry_after, row.archived_copies)
        )
        for row in rows
    ]
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check", help="읽기 전용 점검")
    republish = commands.add_parser("republish", help="누락 대상 한 건만 재발행")
    republish.add_argument("finding", choices=sorted(LOCK_SQL))
    republish.add_argument("target_id", type=UUID)
    return parser


async def _run(arguments: argparse.Namespace) -> int:
    engine = create_async_engine(os.environ["DATABASE_URL"], pool_size=1, max_overflow=0)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        if arguments.command == "republish":
            try:
                await republish_one(session_factory, arguments.finding, arguments.target_id)
            except RepublishRefused as exc:
                print(f"REFUSED: {exc}", file=sys.stderr)
                return EXIT_REPUBLISH_REFUSED
            print(f"republished {arguments.finding} {arguments.target_id}")
        rows = await check(session_factory)
    finally:
        await engine.dispose()
    print(format_rows(rows))
    return EXIT_BLOCKED if stop_reasons(rows) else EXIT_CLEAN


def main() -> int:
    return asyncio.run(_run(_build_parser().parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
