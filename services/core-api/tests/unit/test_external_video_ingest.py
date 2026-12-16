import asyncio
import json
from uuid import UUID, uuid4

import pytest
from sqlalchemy.exc import OperationalError

from src.infra.broker import BrokerPublishError, build_message
from src.infra.db.admin_repository import AdminRepository, ProjectProjection
from src.infra.inmemory_broker import InMemoryBrokerClient
from src.infra.pgmq_client import PGMQBrokerClient
from src.middlewares.error_handler import ApiError, ConflictError, ServiceUnavailableError
from src.models.video import Video
from src.services.external_video_ingest import (
    ExternalVideoIngestBatcher,
    ExternalVideoIngestRequest,
    ExternalVideoIngestWriter,
    IngestBatchPolicy,
)
from tests.unit.video_transaction_fakes import FakeSessionFactory, FakeVideoRepository, FakeVideoStore


def _ingest_request(*, project_id: UUID | None = None, user_id: UUID | None = None) -> ExternalVideoIngestRequest:
    requester_user_id = user_id or uuid4()
    video = Video(
        id=uuid4(),
        user_id=requester_user_id,
        project_id=project_id,
        title="External video",
        category="GENERAL",
        input_type="EXTERNAL_URL",
        source_url="https://www.youtube.com/watch?v=1",
        storage_path="videos/original",
        status="PENDING",
    )
    return ExternalVideoIngestRequest(
        video=video,
        requester_user_id=requester_user_id,
        project_id=project_id,
        trace_id=uuid4(),
    )


def _policy(**overrides) -> IngestBatchPolicy:
    values = {
        "max_batch_size": 100,
        "max_wait_seconds": 0.02,
        "queue_capacity": 100,
        "enqueue_timeout_seconds": 0.5,
        "max_concurrent_flushes": 1,
    }
    values.update(overrides)
    return IngestBatchPolicy(**values)


class _RecordingFlush:
    def __init__(self) -> None:
        self.batch_sizes: list[int] = []

    async def __call__(self, requests):
        # Async to satisfy the batch flush contract.
        self.batch_sizes.append(len(requests))
        return [request.video.id for request in requests]


@pytest.fixture
def fake_store(monkeypatch) -> FakeVideoStore:
    monkeypatch.setattr("src.services.external_video_ingest.VideoRepository", FakeVideoRepository)
    return FakeVideoStore()


class TestExternalVideoIngestWriter:
    @pytest.mark.asyncio
    async def test_inserts_batch_and_publishes_one_message_per_video_in_one_commit(
        self,
        fake_store: FakeVideoStore,
    ) -> None:
        broker = InMemoryBrokerClient()
        writer = ExternalVideoIngestWriter(
            db_session_factory=FakeSessionFactory(fake_store),
            broker_client=broker,
        )
        requests = [_ingest_request() for _ in range(3)]

        outcomes = await writer.write(requests)

        assert outcomes == [request.video.id for request in requests]
        assert fake_store.inserted_batch_sizes == [3]
        assert fake_store.commit_count == 1
        assert [message["video_ids"] for message in broker.published_messages] == [
            [str(request.video.id)] for request in requests
        ]
        assert [message["trace_id"] for message in broker.published_messages] == [
            str(request.trace_id) for request in requests
        ]
        assert {message["message_type"] for message in broker.published_messages} == {"PREPROCESS_REQUEST"}

    @pytest.mark.asyncio
    async def test_rejects_only_requests_of_blocked_project(self, fake_store: FakeVideoStore, monkeypatch) -> None:
        blocked_project_id = uuid4()
        blocked_user_id = uuid4()
        admission_calls = []
        accepted = _ingest_request(project_id=uuid4())

        async def load_projects(_repository, ids):
            # Async to satisfy the repository contract.
            admission_calls.append(ids)
            return {
                blocked_project_id: ProjectProjection(blocked_project_id, blocked_user_id, "ACTIVE", "DELETING"),
                accepted.project_id: ProjectProjection(accepted.project_id, accepted.requester_user_id, "ACTIVE", "ACTIVE"),
            }

        monkeypatch.setattr(AdminRepository, "get_projects_for_ingest", load_projects)
        broker = InMemoryBrokerClient()
        writer = ExternalVideoIngestWriter(
            db_session_factory=FakeSessionFactory(fake_store),
            broker_client=broker,
        )
        blocked = [_ingest_request(project_id=blocked_project_id, user_id=blocked_user_id) for _ in range(2)]

        outcomes = await writer.write([blocked[0], accepted, blocked[1]])

        assert isinstance(outcomes[0], ConflictError)
        assert outcomes[1] == accepted.video.id
        assert isinstance(outcomes[2], ConflictError)
        assert admission_calls == [{blocked_project_id, accepted.project_id}]
        assert list(fake_store.videos) == [accepted.video.id]
        assert len(broker.published_messages) == 1

    @pytest.mark.asyncio
    async def test_publish_failure_discards_inserted_videos(self, fake_store: FakeVideoStore) -> None:
        broker = InMemoryBrokerClient(failures_before_success=3)
        writer = ExternalVideoIngestWriter(
            db_session_factory=FakeSessionFactory(fake_store),
            broker_client=broker,
        )

        with pytest.raises(ApiError, match="publish failed after retries"):
            await writer.write([_ingest_request(), _ingest_request()])

        assert fake_store.commit_count == 0
        assert fake_store.videos == {}
        assert fake_store.savepoint_rollbacks == 3
        assert broker.published_messages == []

    @pytest.mark.asyncio
    async def test_publish_retry_rebuilds_messages_with_next_attempt(self, fake_store: FakeVideoStore) -> None:
        broker = InMemoryBrokerClient(failures_before_success=1)
        writer = ExternalVideoIngestWriter(
            db_session_factory=FakeSessionFactory(fake_store),
            broker_client=broker,
        )

        await writer.write([_ingest_request()])

        assert [message["attempt"] for message in broker.published_messages] == [2]
        assert fake_store.commit_count == 1


class TestExternalVideoIngestBatcher:
    @pytest.mark.asyncio
    async def test_merges_concurrent_submissions_into_one_flush(self) -> None:
        flush = _RecordingFlush()
        batcher = ExternalVideoIngestBatcher(flush_batch=flush, policy=_policy())
        requests = [_ingest_request() for _ in range(5)]

        video_ids = await asyncio.gather(*(batcher.submit(request) for request in requests))

        assert video_ids == [request.video.id for request in requests]
        assert flush.batch_sizes == [5]

    @pytest.mark.asyncio
    async def test_splits_batches_at_max_size(self) -> None:
        flush = _RecordingFlush()
        batcher = ExternalVideoIngestBatcher(flush_batch=flush, policy=_policy(max_batch_size=2))

        await asyncio.gather(*(batcher.submit(_ingest_request()) for _ in range(5)))

        assert flush.batch_sizes == [2, 2, 1]

    @pytest.mark.asyncio
    async def test_http_batches_are_never_split_between_transactions(self):
        flush = _RecordingFlush()
        batcher = ExternalVideoIngestBatcher(flush_batch=flush, policy=_policy(max_batch_size=4))
        requests = [_ingest_request() for _ in range(6)]
        results = await asyncio.gather(batcher.submit_many(requests[:3]), batcher.submit_many(requests[3:]))
        assert flush.batch_sizes == [3, 3]
        assert results[0] + results[1] == [request.video.id for request in requests]

    @pytest.mark.asyncio
    async def test_raises_item_rejection_only_to_its_submitter(self) -> None:
        rejected = _ingest_request()

        async def flush(requests):
            # Async to satisfy the batch flush contract.
            return [
                ConflictError("Project not accepting ingest.") if request is rejected else request.video.id
                for request in requests
            ]

        batcher = ExternalVideoIngestBatcher(flush_batch=flush, policy=_policy())
        accepted = _ingest_request()

        results = await asyncio.gather(
            batcher.submit(accepted),
            batcher.submit(rejected),
            return_exceptions=True,
        )

        assert results[0] == accepted.video.id
        assert isinstance(results[1], ConflictError)

    @pytest.mark.asyncio
    async def test_fails_every_request_when_flush_raises(self) -> None:
        async def flush(requests):
            # Async to satisfy the batch flush contract.
            del requests
            raise RuntimeError("database unavailable")

        batcher = ExternalVideoIngestBatcher(flush_batch=flush, policy=_policy())

        results = await asyncio.gather(
            *(batcher.submit(_ingest_request()) for _ in range(3)),
            return_exceptions=True,
        )

        assert all(type(result) is ApiError for result in results)
        assert len({id(result) for result in results}) == len(results)

    @pytest.mark.asyncio
    async def test_project_rejections_have_independent_tracebacks(self) -> None:
        rejection = ConflictError("Project is being deleted.")

        async def flush(requests):
            # The writer validates the project once for the whole batch.
            return [rejection] * len(requests)

        batcher = ExternalVideoIngestBatcher(flush_batch=flush, policy=_policy())
        results = await asyncio.gather(
            *(batcher.submit(_ingest_request()) for _ in range(3)),
            return_exceptions=True,
        )

        assert all(isinstance(result, ConflictError) and str(result) == str(rejection) for result in results)
        assert len({id(result) for result in results}) == len(results)
        assert rejection.__traceback__ is None

    @pytest.mark.asyncio
    async def test_rejects_with_503_when_queue_stays_full(self) -> None:
        release_flush = asyncio.Event()
        flush_started = asyncio.Event()

        async def blocking_flush(requests):
            flush_started.set()
            await release_flush.wait()
            return [request.video.id for request in requests]

        batcher = ExternalVideoIngestBatcher(
            flush_batch=blocking_flush,
            policy=_policy(max_batch_size=1, max_wait_seconds=0, queue_capacity=1, enqueue_timeout_seconds=0.01),
        )
        in_flight = asyncio.create_task(batcher.submit(_ingest_request()))
        await flush_started.wait()
        queued = asyncio.create_task(batcher.submit(_ingest_request()))
        await asyncio.sleep(0)

        with pytest.raises(ServiceUnavailableError):
            await batcher.submit(_ingest_request())

        release_flush.set()
        assert len(await asyncio.gather(in_flight, queued)) == 2

    @pytest.mark.asyncio
    async def test_shutdown_waits_for_admitted_items_and_rejects_new_ones(self):
        started = asyncio.Event()
        release = asyncio.Event()

        async def flush(requests):
            started.set()
            await release.wait()
            return [request.video.id for request in requests]

        batcher = ExternalVideoIngestBatcher(flush_batch=flush, policy=_policy(max_batch_size=1))
        request = _ingest_request()
        submitting = asyncio.create_task(batcher.submit(request))
        await asyncio.wait_for(started.wait(), timeout=2)
        closing = asyncio.create_task(batcher.close())
        await asyncio.sleep(0)
        try:
            assert not closing.done()
            with pytest.raises(ServiceUnavailableError, match="shutting down"):
                await batcher.submit(_ingest_request())
        finally:
            release.set()
        await asyncio.wait_for(closing, timeout=2)
        assert await submitting == request.video.id

    @pytest.mark.asyncio
    async def test_collector_stops_when_queue_drains(self) -> None:
        batcher = ExternalVideoIngestBatcher(flush_batch=_RecordingFlush(), policy=_policy())

        await batcher.submit(_ingest_request())
        await asyncio.sleep(0)

        assert batcher._collector is not None
        assert batcher._collector.done()


class _StallingFlush:
    """첫 호출부터 `stall_calls`번째 호출까지 writer가 멈춘 것처럼 응답하지 않는다."""

    def __init__(self, *, stall_calls: int = 1) -> None:
        self.calls: list[list[ExternalVideoIngestRequest]] = []
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self._stall_calls = stall_calls

    async def __call__(self, requests):
        self.calls.append(list(requests))
        self.started.set()
        if len(self.calls) <= self._stall_calls:
            await self.release.wait()
        return [request.video.id for request in requests]


class TestExternalVideoIngestTimeout:
    @pytest.mark.asyncio
    async def test_stalled_writer_ends_with_500_and_frees_slot_for_next_request(self) -> None:
        flush = _StallingFlush()
        batcher = ExternalVideoIngestBatcher(
            flush_batch=flush,
            policy=_policy(max_wait_seconds=0, ingest_timeout_seconds=0.05),
        )

        async with asyncio.timeout(2):
            with pytest.raises(ApiError) as exc_info:
                await batcher.submit(_ingest_request())
            follow_up = _ingest_request()
            assert await batcher.submit(follow_up) == follow_up.video.id
            await batcher.close()

        assert type(exc_info.value) is ApiError
        assert "save status is unknown" in exc_info.value.message
        assert len(flush.calls) == 2

    @pytest.mark.asyncio
    async def test_item_expired_before_writer_gets_503_and_is_not_written(self) -> None:
        # 수집 태스크가 묶음을 더 모으는 동안 첫 항목의 시한이 지난다.
        flush = _RecordingFlush()
        batcher = ExternalVideoIngestBatcher(
            flush_batch=flush,
            policy=_policy(max_batch_size=2, max_wait_seconds=0.2, ingest_timeout_seconds=0.05),
        )

        async with asyncio.timeout(2):
            with pytest.raises(ServiceUnavailableError, match="before saving"):
                await batcher.submit(_ingest_request())
            await batcher.close()

        assert flush.batch_sizes == []

    @pytest.mark.asyncio
    async def test_cancelled_queued_request_is_withdrawn_before_writer(self) -> None:
        flush = _StallingFlush()
        batcher = ExternalVideoIngestBatcher(
            flush_batch=flush,
            policy=_policy(max_batch_size=1, max_wait_seconds=0, ingest_timeout_seconds=5),
        )
        in_flight_request = _ingest_request()
        in_flight = asyncio.create_task(batcher.submit(in_flight_request))
        await flush.started.wait()
        queued = asyncio.create_task(batcher.submit(_ingest_request()))
        await asyncio.sleep(0)

        queued.cancel()
        with pytest.raises(asyncio.CancelledError):
            await queued
        flush.release.set()

        async with asyncio.timeout(2):
            assert await in_flight == in_flight_request.video.id
            await batcher.close()
        assert flush.calls == [[in_flight_request]]

    @pytest.mark.asyncio
    async def test_cancelled_flush_fails_requests_with_500_and_reraises(self) -> None:
        flush = _StallingFlush()
        batcher = ExternalVideoIngestBatcher(
            flush_batch=flush,
            policy=_policy(max_wait_seconds=0, ingest_timeout_seconds=5),
        )
        submitted = asyncio.create_task(batcher.submit(_ingest_request()))
        await flush.started.wait()
        [flush_task] = batcher._flush_tasks

        flush_task.cancel()
        async with asyncio.timeout(2):
            with pytest.raises(ApiError, match="interrupted") as exc_info:
                await submitted
            with pytest.raises(asyncio.CancelledError):
                await flush_task
            follow_up = _ingest_request()
            assert await batcher.submit(follow_up) == follow_up.video.id

        assert type(exc_info.value) is ApiError

    @pytest.mark.asyncio
    async def test_close_returns_within_timeout_while_writer_is_stalled(self) -> None:
        flush = _StallingFlush()
        batcher = ExternalVideoIngestBatcher(
            flush_batch=flush,
            policy=_policy(max_wait_seconds=0, ingest_timeout_seconds=0.05),
        )
        submitted = asyncio.create_task(batcher.submit(_ingest_request()))
        await flush.started.wait()

        async with asyncio.timeout(2):
            await batcher.close()
            with pytest.raises(ApiError, match="save status is unknown"):
                await submitted
        with pytest.raises(ServiceUnavailableError, match="shutting down"):
            await batcher.submit(_ingest_request())


class _FakeScalarResult:
    def __init__(self, values: list[int]) -> None:
        self._values = values

    def scalars(self) -> "_FakeScalarResult":
        return self

    def all(self) -> list[int]:
        return self._values


class _FakeSendBatchSession:
    def __init__(self, *, error: Exception | None = None) -> None:
        self.calls: list[dict[str, object]] = []
        self._error = error

    async def execute(self, statement, params):
        # Async to satisfy the AsyncSession.execute contract.
        if self._error is not None:
            raise self._error
        self.calls.append({"sql": str(statement), **params})
        return _FakeScalarResult(list(range(1, len(json.loads(params["messages"])) + 1)))


class TestPGMQBatchPublishInSession:
    @pytest.mark.asyncio
    async def test_sends_one_send_batch_per_queue_in_callers_session(self) -> None:
        session = _FakeSendBatchSession()
        broker = PGMQBrokerClient()
        messages = [
            build_message("PREPROCESS_REQUEST", video_ids=[uuid4()], trace_id=uuid4()),
            build_message("DELETE_REQUEST", video_ids=[uuid4()], trace_id=uuid4()),
            build_message("PREPROCESS_REQUEST", video_ids=[uuid4()], trace_id=uuid4()),
        ]

        message_ids = await broker.publish_batch_in_session(session, messages)

        assert message_ids == [1, 1, 2]
        assert [call["queue_name"] for call in session.calls] == ["PREPROCESS_REQUEST", "DELETE_REQUEST"]
        assert all("pgmq.send_batch" in call["sql"] for call in session.calls)
        preprocess_payloads = json.loads(session.calls[0]["messages"])
        assert [payload["trace_id"] for payload in preprocess_payloads] == [
            str(messages[0].trace_id),
            str(messages[2].trace_id),
        ]

    @pytest.mark.asyncio
    async def test_translates_database_error_to_publish_error(self) -> None:
        session = _FakeSendBatchSession(error=OperationalError("SELECT", {}, Exception("queue missing")))
        broker = PGMQBrokerClient()

        with pytest.raises(BrokerPublishError):
            await broker.publish_batch_in_session(
                session,
                [build_message("PREPROCESS_REQUEST", video_ids=[uuid4()], trace_id=uuid4())],
            )
