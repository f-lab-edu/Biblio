"""0016 스키마에서 구버전이 남긴 발행 누락 행을 점검하고 안전하게 재발행하는지 실제 PGMQ로 확인한다.

PGMQ_TEST_DATABASE_URL이 가리키는 *_test DB에서 새 임시 DB를 만들어 0016까지만 마이그레이션한다.
PGMQ는 확장이 아니라 SQL로 설치되므로 *_test DB를 템플릿으로 복제해 PGMQ 함수를 가져온 뒤,
복제한 임시 DB의 public 스키마와 큐를 비워 전체 테스트 세션 중 마이그레이션된 DB에서 복제해도
실제 0016 스키마를 처음부터 적용한다(기존 DB의 데이터와 스키마는 건드리지 않으며 시험이 끝나면 임시 DB를 지운다).
예: PGMQ_TEST_DATABASE_URL=postgresql+asyncpg://postgres:bench@127.0.0.1:55800/biblio_pipeline_test
"""

import asyncio
import json
import os
from collections.abc import AsyncGenerator, Generator
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from scripts.preflight_0017_delivery import (
    PreflightRow,
    RepublishRefused,
    check,
    orphan_rows,
    republish_one,
    stop_reasons,
)
from tests.pgmq_scratch_db import create_clean_pgmq_scratch_database, drop_scratch_database

ADMIN_DATABASE_URL = os.environ.get("PGMQ_TEST_DATABASE_URL")
LEGACY_REVISION = "0016_pipeline_failed_stages"
QUEUES = ("PREPROCESS_REQUEST", "DELETE_REQUEST", "PROJECT_DELETE_REQUEST")

pytestmark = pytest.mark.skipif(
    ADMIN_DATABASE_URL is None,
    reason="PGMQ_TEST_DATABASE_URL is required for the 0016 preflight fixture.",
)


async def _install_queues(url: URL) -> None:
    engine = create_async_engine(url)
    try:
        async with engine.begin() as connection:
            for queue_name in QUEUES:
                await connection.execute(text("SELECT pgmq.create(:queue_name)"), {"queue_name": queue_name})
    finally:
        await engine.dispose()


@pytest.fixture(scope="module")
def legacy_database_url() -> Generator[URL, None, None]:
    admin_url = make_url(ADMIN_DATABASE_URL)
    if not (admin_url.database or "").endswith("_test"):
        pytest.fail("Use a disposable *_test database")
    database_name, legacy_url = asyncio.run(create_clean_pgmq_scratch_database(admin_url, "preflight_0016"))
    previous = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = legacy_url.render_as_string(hide_password=False)
    try:
        asyncio.run(_install_queues(legacy_url))
        command.upgrade(Config("alembic.ini"), LEGACY_REVISION)
        yield legacy_url
    finally:
        if previous is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = previous
        asyncio.run(drop_scratch_database(admin_url, database_name))


@pytest_asyncio.fixture
async def session_factory(legacy_database_url: URL) -> AsyncGenerator[async_sessionmaker[AsyncSession], None]:
    engine = create_async_engine(legacy_database_url)
    async with engine.begin() as connection:
        await connection.execute(text("TRUNCATE video, project CASCADE"))
        for queue_name in QUEUES:
            await connection.execute(text("SELECT pgmq.purge_queue(:queue_name)"), {"queue_name": queue_name})
            await connection.execute(
                text(f"TRUNCATE pgmq.a_{queue_name.lower()}")
            )
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


async def _add_project(session: AsyncSession, *, lifecycle_state: str) -> UUID:
    project_id = uuid4()
    await session.execute(
        text("INSERT INTO project (id, user_id, title, lifecycle_state) VALUES (:id, :user_id, 'p', :state)"),
        {"id": project_id, "user_id": uuid4(), "state": lifecycle_state},
    )
    return project_id


async def _add_video(session: AsyncSession, *, status: str, project_id: UUID | None = None) -> UUID:
    video_id = uuid4()
    await session.execute(
        text(
            "INSERT INTO video (id, user_id, project_id, title, category, input_type, status, storage_path) "
            "VALUES (:id, :user_id, :project_id, 'v', 'GENERAL', 'LOCAL_FILE', :status, 'videos/x/original.mp4')"
        ),
        {"id": video_id, "user_id": uuid4(), "project_id": project_id, "status": status},
    )
    return video_id


async def _send(session: AsyncSession, queue_name: str, message: dict[str, object]) -> int:
    payload = {
        "message_type": queue_name,
        "payload_version": "v2",
        "attempt": 1,
        "trace_id": str(uuid4()),
        "issued_at": datetime.now(UTC).isoformat(),
        **message,
    }
    result = await session.execute(
        text("SELECT pgmq.send(:queue_name, CAST(:message AS jsonb))"),
        {"queue_name": queue_name, "message": json.dumps(payload)},
    )
    return int(result.scalar_one())


async def _count_waiting(session_factory: async_sessionmaker[AsyncSession], queue_name: str) -> int:
    async with session_factory() as session:
        result = await session.execute(text(f"SELECT count(*) FROM pgmq.q_{queue_name.lower()}"))
        return int(result.scalar_one())


def _by_finding(rows: list[PreflightRow], finding: str) -> list[PreflightRow]:
    return [row for row in rows if row.finding == finding]


async def _seed_legacy_state(session_factory: async_sessionmaker[AsyncSession]) -> dict[str, UUID]:
    ids: dict[str, UUID] = {}
    async with session_factory.begin() as session:
        ids["uploaded_waiting"] = await _add_video(session, status="UPLOADED")
        ids["uploaded_invisible"] = await _add_video(session, status="UPLOADED")
        ids["uploaded_orphan"] = await _add_video(session, status="UPLOADED")
        ids["uploaded_archived"] = await _add_video(session, status="UPLOADED")
        ids["deleting_batch_a"] = await _add_video(session, status="DELETING")
        ids["deleting_batch_b"] = await _add_video(session, status="DELETING")
        ids["deleting_orphan"] = await _add_video(session, status="DELETING")
        ids["project_waiting"] = await _add_project(session, lifecycle_state="DELETING")
        ids["project_orphan"] = await _add_project(session, lifecycle_state="DELETING")
        ids["covered_video"] = await _add_video(session, status="DELETING", project_id=ids["project_waiting"])
        ids["project_orphan_video"] = await _add_video(session, status="DELETING", project_id=ids["project_orphan"])
        await _send(session, "PREPROCESS_REQUEST", {"video_ids": [str(ids["uploaded_waiting"])]})
        invisible_id = await _send(session, "PREPROCESS_REQUEST", {"video_ids": [str(ids["uploaded_invisible"])]})
        archived_id = await _send(session, "PREPROCESS_REQUEST", {"video_ids": [str(ids["uploaded_archived"])]})
        await _send(session, "DELETE_REQUEST", {"video_ids": [str(ids["deleting_batch_a"]), str(ids["deleting_batch_b"])]})
        await _send(session, "PROJECT_DELETE_REQUEST", {"project_id": str(ids["project_waiting"])})
        await session.execute(text("SELECT pgmq.set_vt('PREPROCESS_REQUEST', CAST(:id AS bigint), 3600)"), {"id": invisible_id})
        await session.execute(text("SELECT pgmq.archive('PREPROCESS_REQUEST', CAST(:id AS bigint))"), {"id": archived_id})
    return ids


class TestLegacyPreflight:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "override",
        [
            {"message_type": "DELETE_REQUEST"},
            {"trace_id": None},
            {"issued_at": "2026-02-30T00:00:00+00:00"},
            {"payload_version": "2"},
            {"attempt": 0},
            {"video_ids": "not-a-list"},
            {"project_id": "not-a-uuid"},
            {"unexpected": True},
        ],
    )
    async def test_invalid_delivery_does_not_cover_target(self, session_factory, override) -> None:
        async with session_factory.begin() as session:
            video_id = await _add_video(session, status="UPLOADED")
            receipt = await _send(
                session, "PREPROCESS_REQUEST", {"video_ids": [str(video_id)], **override},
            )

        rows = await check(session_factory)

        assert stop_reasons(rows) == [
            f"INVALID_MESSAGE PREPROCESS_REQUEST/{receipt}",
            f"ORPHAN_UPLOADED {video_id}",
        ]

    @pytest.mark.asyncio
    async def test_fixture_runs_on_0016_schema_before_0017_delivery_tables(self, session_factory) -> None:
        async with session_factory() as session:
            revision = await session.scalar(text("SELECT version_num FROM alembic_version"))
            legacy_schedule = await session.scalar(text("SELECT to_regclass('public.pipeline_stage_schedule')"))
            delivery_slots = await session.scalar(text("SELECT to_regclass('public.pipeline_consumer_slot')"))
        assert revision == LEGACY_REVISION
        assert legacy_schedule == "pipeline_stage_schedule"
        assert delivery_slots is None

    @pytest.mark.asyncio
    async def test_separates_waiting_messages_from_orphans(self, session_factory) -> None:
        ids = await _seed_legacy_state(session_factory)

        rows = await check(session_factory)

        orphans = {(row.finding, row.target_id): row for row in orphan_rows(rows)}
        assert set(orphans) == {
            ("ORPHAN_UPLOADED", str(ids["uploaded_orphan"])),
            ("ORPHAN_UPLOADED", str(ids["uploaded_archived"])),
            ("ORPHAN_DELETING_VIDEO", str(ids["deleting_orphan"])),
            ("ORPHAN_DELETING_PROJECT", str(ids["project_orphan"])),
        }
        assert orphans[("ORPHAN_UPLOADED", str(ids["uploaded_archived"]))].archived_copies == 1
        assert orphans[("ORPHAN_UPLOADED", str(ids["uploaded_orphan"]))].archived_copies == 0
        assert _by_finding(rows, "WAITING_UPLOADED")[0].item_count == 2
        # 묶음 메시지의 영상 2개와 삭제 중 프로젝트에 속한 영상 2개를 센다. 후자의 정상 여부는 프로젝트 행을 따른다.
        assert _by_finding(rows, "WAITING_DELETING_VIDEO")[0].item_count == 4
        assert _by_finding(rows, "WAITING_DELETING_PROJECT")[0].item_count == 1
        invisible = _by_finding(rows, "INVISIBLE_MESSAGES")
        assert [(row.state, row.item_count) for row in invisible] == [("PREPROCESS_REQUEST", 1)]

    @pytest.mark.asyncio
    async def test_check_never_changes_rows_or_queues(self, session_factory) -> None:
        await _seed_legacy_state(session_factory)
        before = [await _count_waiting(session_factory, queue_name) for queue_name in QUEUES]

        await check(session_factory)
        await check(session_factory)

        assert [await _count_waiting(session_factory, queue_name) for queue_name in QUEUES] == before

    @pytest.mark.asyncio
    async def test_clean_database_has_no_orphans(self, session_factory) -> None:
        async with session_factory.begin() as session:
            video_id = await _add_video(session, status="UPLOADED")
            await _send(session, "PREPROCESS_REQUEST", {"video_ids": [str(video_id)]})

        assert orphan_rows(await check(session_factory)) == []


class TestRepublishOneTarget:
    @pytest.mark.asyncio
    async def test_malformed_and_valid_messages_for_same_target_do_not_trigger_duplicate(
        self, session_factory,
    ) -> None:
        async with session_factory.begin() as session:
            video_id = await _add_video(session, status="UPLOADED")
            await _send(session, "PREPROCESS_REQUEST", {"video_ids": [str(video_id)], "trace_id": None})
            await _send(session, "PREPROCESS_REQUEST", {"video_ids": [str(video_id).upper()]})

        rows = await check(session_factory)
        assert orphan_rows(rows) == []
        assert _by_finding(rows, "WAITING_UPLOADED")[0].item_count == 1
        assert len(_by_finding(rows, "INVALID_MESSAGE")) == 1
        with pytest.raises(RepublishRefused, match="already has a waiting message"):
            await republish_one(session_factory, "ORPHAN_UPLOADED", video_id)
        assert await _count_waiting(session_factory, "PREPROCESS_REQUEST") == 2

    @pytest.mark.asyncio
    async def test_republish_waits_for_invalid_delivery_to_be_resolved(self, session_factory) -> None:
        async with session_factory.begin() as session:
            video_id = await _add_video(session, status="UPLOADED")
            receipt = await _send(
                session, "PREPROCESS_REQUEST", {"video_ids": [str(video_id), "not-a-uuid"]},
            )

        with pytest.raises(RepublishRefused, match="Resolve invalid messages"):
            await republish_one(session_factory, "ORPHAN_UPLOADED", video_id)
        assert await _count_waiting(session_factory, "PREPROCESS_REQUEST") == 1

        async with session_factory.begin() as session:
            await session.execute(
                text("SELECT pgmq.archive('PREPROCESS_REQUEST', CAST(:receipt AS bigint))"), {"receipt": receipt},
            )

        await republish_one(session_factory, "ORPHAN_UPLOADED", video_id)
        assert await _count_waiting(session_factory, "PREPROCESS_REQUEST") == 1
        assert stop_reasons(await check(session_factory)) == []

    @pytest.mark.asyncio
    async def test_republishes_orphan_once_and_refuses_repeat(self, session_factory) -> None:
        ids = await _seed_legacy_state(session_factory)
        before = await _count_waiting(session_factory, "PREPROCESS_REQUEST")

        await republish_one(session_factory, "ORPHAN_UPLOADED", ids["uploaded_orphan"])
        with pytest.raises(RepublishRefused):
            await republish_one(session_factory, "ORPHAN_UPLOADED", ids["uploaded_orphan"])

        assert await _count_waiting(session_factory, "PREPROCESS_REQUEST") == before + 1
        remaining = {(row.finding, row.target_id) for row in orphan_rows(await check(session_factory))}
        assert ("ORPHAN_UPLOADED", str(ids["uploaded_orphan"])) not in remaining
        assert ("ORPHAN_UPLOADED", str(ids["uploaded_archived"])) in remaining

    @pytest.mark.asyncio
    async def test_refuses_target_that_already_waits_in_queue(self, session_factory) -> None:
        ids = await _seed_legacy_state(session_factory)
        before = await _count_waiting(session_factory, "PREPROCESS_REQUEST")

        with pytest.raises(RepublishRefused):
            await republish_one(session_factory, "ORPHAN_UPLOADED", ids["uploaded_waiting"])

        assert await _count_waiting(session_factory, "PREPROCESS_REQUEST") == before

    @pytest.mark.asyncio
    async def test_project_republish_covers_its_deleting_videos(self, session_factory) -> None:
        ids = await _seed_legacy_state(session_factory)

        await republish_one(session_factory, "ORPHAN_DELETING_PROJECT", ids["project_orphan"])

        remaining = {(row.finding, row.target_id) for row in orphan_rows(await check(session_factory))}
        assert ("ORPHAN_DELETING_PROJECT", str(ids["project_orphan"])) not in remaining
        assert ("ORPHAN_DELETING_VIDEO", str(ids["project_orphan_video"])) not in remaining

    @pytest.mark.asyncio
    async def test_concurrent_requests_publish_one_message(self, session_factory) -> None:
        ids = await _seed_legacy_state(session_factory)
        before = await _count_waiting(session_factory, "DELETE_REQUEST")

        results = await asyncio.gather(
            *[republish_one(session_factory, "ORPHAN_DELETING_VIDEO", ids["deleting_orphan"]) for _ in range(3)],
            return_exceptions=True,
        )

        assert sum(isinstance(result, RepublishRefused) for result in results) == 2
        assert await _count_waiting(session_factory, "DELETE_REQUEST") == before + 1
