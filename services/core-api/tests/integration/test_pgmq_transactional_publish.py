"""실제 PGMQ에서 send_batch가 호출자의 트랜잭션에 참여하는지 확인한다.

기본 testcontainers 이미지에는 pgmq 확장이 없으므로 PGMQ_TEST_DATABASE_URL을 지정했을 때만 실행한다.
예: PGMQ_TEST_DATABASE_URL=postgresql+asyncpg://postgres:bench@localhost:55800/biblio_pipeline_test
"""

import asyncio
import json
import os
import re
from collections.abc import AsyncGenerator
from dataclasses import replace
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.core.config import Settings
from src.infra.broker import BrokerMessage, BrokerPublishError
from src.infra.inmemory_storage import InMemoryStorageClient
from src.infra.pgmq_client import PGMQBrokerClient
from src.middlewares.error_handler import ApiError, ConflictError
from src.models.admin_ops import Project
from src.schemas.video_dto import ExternalUrlVideoCreateRequest, ExternalVideoBatchRequest, VideoCompleteRequest
from src.services.external_video_ingest import (
    ExternalVideoIngestBatcher, ExternalVideoIngestWriter, build_ingest_batch_policy,
)
from src.services.project_service import ProjectService
from src.services.video_service import VideoService
from tests.support import build_video, seed_video

PGMQ_TEST_DATABASE_URL = os.environ.get("PGMQ_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    PGMQ_TEST_DATABASE_URL is None,
    reason="PGMQ_TEST_DATABASE_URL is required for real PGMQ tests.",
)


@pytest_asyncio.fixture
async def pgmq_session_factory() -> AsyncGenerator[tuple[async_sessionmaker[AsyncSession], str], None]:
    if not (make_url(PGMQ_TEST_DATABASE_URL).database or "").endswith("_test"):
        pytest.fail("Use a disposable *_test database")
    engine = create_async_engine(PGMQ_TEST_DATABASE_URL, future=True)
    queue_name = f"core_api_tx_test_{uuid4().hex[:12]}"
    async with engine.begin() as connection:
        await connection.execute(text("SELECT pgmq.create(:queue_name)"), {"queue_name": queue_name})
    try:
        yield async_sessionmaker(engine, expire_on_commit=False), queue_name
    finally:
        async with engine.begin() as connection:
            await connection.execute(text("SELECT pgmq.drop_queue(:queue_name)"), {"queue_name": queue_name})
        await engine.dispose()


def _messages(queue_name: str, count: int) -> list[BrokerMessage]:
    return [
        BrokerMessage(
            message_type="PREPROCESS_REQUEST",
            trace_id=uuid4(),
            video_ids=[uuid4()],
            queue_name=queue_name,
        )
        for _ in range(count)
    ]


_QUEUE_NAME_PATTERN = re.compile(r"^[a-z0-9_]+$")
_MAX_BACKWARD_CLOCK_SKEW_SEC = 5.0


async def _wait_for_backward_clock_skew(session: AsyncSession, queue_name: str) -> None:
    if not _QUEUE_NAME_PATTERN.fullmatch(queue_name):
        raise ValueError(f"Unsafe test queue name: {queue_name}")
    # VM/NTP가 CLOCK_REALTIME을 잠깐 뒤로 보정하면 지연 없는 메시지도 vt > clock_timestamp()로 잠깐 숨는다.
    # 실제 지연 발행(vt > enqueued_at + 5s)은 기다리지 않고 즉시 실패하도록 경계를 제한한다.
    skew_sql = text(
        f"SELECT EXTRACT(EPOCH FROM (max(vt) - clock_timestamp())) "
        f"FROM pgmq.q_{queue_name} "
        f"WHERE vt <= enqueued_at + interval '5 seconds' AND vt > clock_timestamp()"
    )
    deadline = asyncio.get_running_loop().time() + _MAX_BACKWARD_CLOCK_SKEW_SEC
    while True:
        skew = await session.scalar(skew_sql)
        if skew is None or skew <= 0:
            return
        remaining = deadline - asyncio.get_running_loop().time()
        if skew > _MAX_BACKWARD_CLOCK_SKEW_SEC or remaining <= 0:
            return
        await asyncio.sleep(min(float(skew) + 0.02, remaining))


async def _read_payloads(session_factory, queue_name: str) -> list[dict[str, object]]:
    async with session_factory() as session:
        await _wait_for_backward_clock_skew(session, queue_name)
        result = await session.execute(
            text("SELECT message FROM pgmq.read(:queue_name, 30, 100) ORDER BY msg_id"),
            {"queue_name": queue_name},
        )
        return [row if isinstance(row, dict) else json.loads(row) for row in result.scalars().all()]


class TestPGMQSendBatchTransaction:
    @pytest.mark.asyncio
    async def test_rollback_discards_batch(self, pgmq_session_factory) -> None:
        session_factory, queue_name = pgmq_session_factory
        async with session_factory() as session:
            await PGMQBrokerClient().publish_batch_in_session(
                session,
                _messages(queue_name, 3),
            )
            await session.rollback()

        assert await _read_payloads(session_factory, queue_name) == []

    @pytest.mark.asyncio
    async def test_commit_keeps_one_message_per_video_in_order(self, pgmq_session_factory) -> None:
        session_factory, queue_name = pgmq_session_factory
        messages = _messages(queue_name, 3)
        async with session_factory() as session:
            message_ids = await PGMQBrokerClient().publish_batch_in_session(
                session,
                messages,
            )
            await session.commit()

        payloads = await _read_payloads(session_factory, queue_name)
        assert len(message_ids) == 3
        assert [payload["trace_id"] for payload in payloads] == [str(message.trace_id) for message in messages]
        assert [payload["video_ids"] for payload in payloads] == [
            [str(message.video_ids[0])] for message in messages
        ]


class _IsolatedBroker(PGMQBrokerClient):
    def __init__(self, queue_name: str, *, fail_after_send=False):
        super().__init__()
        self._queue_name = queue_name
        self._fail_after_send = fail_after_send

    async def publish_batch_in_session(self, session, messages):
        routed = [replace(message, queue_name=self._queue_name) for message in messages]
        ids = await super().publish_batch_in_session(session, routed)
        if self._fail_after_send:
            raise BrokerPublishError("lost response after send")
        return ids


class _HoldFirstPublish(_IsolatedBroker):
    def __init__(self, queue_name):
        super().__init__(queue_name)
        self.lock_holder = asyncio.get_running_loop().create_future()
        self.resume = asyncio.Event()

    async def publish_batch_in_session(self, session, messages):
        ids = await super().publish_batch_in_session(session, messages)
        if not self.lock_holder.done():
            self.lock_holder.set_result(await session.scalar(text("SELECT pg_backend_pid()")))
            await self.resume.wait()
        return ids


async def _wait_for_contention(session_factory, holder):
    blocked = text("""
        SELECT EXISTS (SELECT FROM pg_locks WHERE NOT granted AND :holder = ANY(pg_blocking_pids(pid)))
    """)
    async with session_factory() as session:
        while not await session.scalar(blocked, {"holder": holder}):
            await asyncio.sleep(0.01)


@pytest.mark.skipif(
    os.environ.get("CORE_TEST_POSTGRES_URL") != PGMQ_TEST_DATABASE_URL,
    reason="PGMQ and migrated video tables must share the same test database",
)
class TestVideoIngestTransaction:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("after_publish", [False, True])
    async def test_ingest_timeout_releases_locks_and_rolls_back_the_entire_batch(
        self, session_factory, pgmq_session_factory, after_publish,
    ):
        _, queue = pgmq_session_factory
        user, project, original = await _deletion_inputs(session_factory)
        broker = _HoldFirstPublish(queue) if after_publish else _IsolatedBroker(queue)
        writer = ExternalVideoIngestWriter(db_session_factory=session_factory, broker_client=broker)
        settings = Settings.model_construct(external_ingest_timeout_sec=1.0)
        batcher = ExternalVideoIngestBatcher(
            flush_batch=writer.write, policy=build_ingest_batch_policy(settings),
        )
        service = VideoService(
            db_session_factory=session_factory, storage_client=None,
            broker_client=broker, external_video_ingest=batcher,
        )
        item = ExternalUrlVideoCreateRequest(
            title="timeout", category="IT", input_type="EXTERNAL_URL", source_url="https://youtu.be/offline",
        )
        batch = ExternalVideoBatchRequest(project_id=project, videos=[item] * 4)

        async with asyncio.timeout(12):
            try:
                async with session_factory.begin() as blocker:
                    if not after_publish:
                        await blocker.execute(text("SELECT id FROM project FOR UPDATE"))
                        holder = await blocker.scalar(text("SELECT pg_backend_pid()"))
                    pending = asyncio.create_task(service.create_external_batch(batch, requester_user_id=user))
                    if after_publish:
                        await broker.lock_holder
                    else:
                        await _wait_for_contention(session_factory, holder)
                    with pytest.raises(ApiError) as failure:
                        await pending
                    assert failure.value.status_code == 500
                assert not await _read_payloads(session_factory, queue)
                async with session_factory() as session:
                    assert set(await session.scalars(text("SELECT id FROM video"))) == set(original)
                receipts = await service.create_external_batch(batch, requester_user_id=user)
            finally:
                if after_publish:
                    broker.resume.set()
                async with asyncio.timeout(3):
                    await batcher.close()
        payloads = await _read_payloads(session_factory, queue)
        assert [payload["video_ids"] for payload in payloads] == [[str(v.video_id)] for v in receipts.videos]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("retry", [False, True])
    async def test_concurrent_requests_publish_once(self, session_factory, pgmq_session_factory, retry):
        _, queue = pgmq_session_factory
        user_id = uuid4()
        video = build_video(user_id=user_id, status="FAILED" if retry else "PENDING")
        await seed_video(session_factory, video)
        storage = InMemoryStorageClient()
        storage.put_object(video.storage_path, b"bytes", etag="etag")
        service = VideoService(
            db_session_factory=session_factory, broker_client=_IsolatedBroker(queue), storage_client=storage,
        )

        async def request():
            kwargs = {"requester_user_id": user_id, "trace_id": uuid4()}
            if retry:
                try:
                    return (await service.retry_video(video.id, **kwargs)).status_code
                except ConflictError:
                    return 409
            return (await service.complete_video(video.id, VideoCompleteRequest(), **kwargs)).status_code

        async with asyncio.timeout(20):
            codes = await asyncio.gather(*(request() for _ in range(16)))
        assert codes.count(202) == (1 if retry else 16)
        assert codes.count(409) == (15 if retry else 0)
        [payload] = await _read_payloads(session_factory, queue)
        assert payload["video_ids"] == [str(video.id)]
        async with session_factory() as session:
            assert await session.scalar(text("SELECT status FROM video")) == ("PENDING" if retry else "UPLOADED")

    @pytest.mark.asyncio
    async def test_failure_after_send_rolls_back_insert_and_all_attempts(self, session_factory, pgmq_session_factory):
        _, queue = pgmq_session_factory
        service = VideoService(
            db_session_factory=session_factory, storage_client=InMemoryStorageClient(),
            broker_client=_IsolatedBroker(queue, fail_after_send=True),
        )
        request = ExternalUrlVideoCreateRequest(
            title="rollback", category="IT", input_type="EXTERNAL_URL", source_url="https://youtu.be/offline",
        )
        with pytest.raises(ApiError, match="publish failed"):
            await service.create_video(request, requester_user_id=uuid4(), trace_id=uuid4())
        assert not await _read_payloads(session_factory, queue)
        async with session_factory() as session:
            assert await session.scalar(text("SELECT count(*) FROM video")) == 0

    @pytest.mark.asyncio
    @pytest.mark.parametrize("delete_first", [False, True])
    async def test_batch_and_project_deletion_are_serialized(
        self, session_factory, pgmq_session_factory, delete_first,
    ):
        _, queue = pgmq_session_factory
        user, project, existing = await _deletion_inputs(session_factory)
        broker = _HoldFirstPublish(queue)
        service = VideoService(db_session_factory=session_factory, storage_client=None, broker_client=broker)
        item = ExternalUrlVideoCreateRequest(
            title="race", category="IT", input_type="EXTERNAL_URL", source_url="https://youtu.be/offline",
        )
        batch = ExternalVideoBatchRequest(project_id=project, videos=[item] * 32)

        async def create():
            if delete_first:
                with pytest.raises(ConflictError, match="being deleted"):
                    await service.create_external_batch(batch, requester_user_id=user)
                return []
            receipts = await service.create_external_batch(batch, requester_user_id=user)
            return [str(receipt.video_id) for receipt in receipts.videos]

        async def delete():
            await ProjectService(session_factory, broker).delete_project(
                project, requester_user_id=user, trace_id=uuid4(),
            )

        async with asyncio.timeout(15), asyncio.TaskGroup() as tasks:
            first = tasks.create_task(delete() if delete_first else create())
            holder = await broker.lock_holder
            second = tasks.create_task(create() if delete_first else delete())
            await _wait_for_contention(session_factory, holder)
            broker.resume.set()

        created = (second if delete_first else first).result()
        assert len(created) == (0 if delete_first else 32)
        messages = await _read_payloads(session_factory, queue)
        assert [m["message_type"] for m in messages] == ["PREPROCESS_REQUEST"] * len(created) + [
            "PROJECT_DELETE_REQUEST",
        ]
        assert [m["video_ids"][0] for m in messages[:-1]] == created
        expected = ["DELETING"] * (len(existing) + len(created))
        assert await _deletion_snapshot(session_factory) == ("DELETING", expected)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("project_delete", [False, True])
    async def test_failed_deletion_never_exposes_deleting_to_workers(
        self, session_factory, pgmq_session_factory, project_delete,
    ):
        _, queue = pgmq_session_factory
        user, project, ids = await _deletion_inputs(session_factory)
        observed = []

        class FailingDeletion(_IsolatedBroker):
            async def publish_batch_in_session(self, session, messages):
                await super().publish_batch_in_session(session, messages)
                observed.append(await _deletion_snapshot(session_factory))
                raise BrokerPublishError("lost response after send")

        broker = FailingDeletion(queue)
        with pytest.raises(ApiError, match="publish failed"):
            if project_delete:
                await ProjectService(session_factory, broker).delete_project(
                    project, requester_user_id=user, trace_id=uuid4(),
                )
            else:
                service = VideoService(db_session_factory=session_factory, storage_client=None, broker_client=broker)
                await service.delete_videos(ids, requester_user_id=user, trace_id=uuid4())

        before = ("ACTIVE", ["PROCESSING", "PROCESSING"])
        assert observed == [before] * 3
        assert await _deletion_snapshot(session_factory) == before
        assert not await _read_payloads(session_factory, queue)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("project_delete", [False, True])
    async def test_simultaneous_delete_requests_publish_only_one_message(
        self, session_factory, pgmq_session_factory, project_delete,
    ):
        _, queue = pgmq_session_factory
        user, project, ids = await _deletion_inputs(session_factory)
        broker = _IsolatedBroker(queue)
        videos = VideoService(db_session_factory=session_factory, storage_client=None, broker_client=broker)
        projects = ProjectService(session_factory, broker)

        async def request(index):
            if project_delete:
                await projects.delete_project(project, requester_user_id=user, trace_id=uuid4())
            else:
                ordered = ids if index % 2 else list(reversed(ids))
                await videos.delete_videos(ordered, requester_user_id=user, trace_id=uuid4())

        async with asyncio.timeout(20):
            await asyncio.gather(*(request(i) for i in range(8)))
        [payload] = await _read_payloads(session_factory, queue)
        if project_delete:
            assert payload["message_type"] == "PROJECT_DELETE_REQUEST"
            assert payload["project_id"] == str(project)
        else:
            assert payload["message_type"] == "DELETE_REQUEST"
            assert set(payload["video_ids"]) == set(map(str, ids))
        state = "DELETING" if project_delete else "ACTIVE"
        assert await _deletion_snapshot(session_factory) == (state, ["DELETING", "DELETING"])


async def _deletion_inputs(session_factory):
    user, project = uuid4(), uuid4()
    videos = [build_video(user_id=user, project_id=project, status="PROCESSING") for _ in range(2)]
    async with session_factory.begin() as session:
        session.add(Project(id=project, user_id=user, title="delete"))
        await session.flush()
        session.add_all(videos)
    return user, project, [video.id for video in videos]


async def _deletion_snapshot(session_factory):
    async with session_factory() as session:
        project = await session.scalar(text("SELECT lifecycle_state FROM project"))
        videos = list(await session.scalars(text("SELECT status FROM video ORDER BY id")))
        return project, videos
