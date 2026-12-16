from uuid import UUID, uuid4

import pytest

from src.infra.inmemory_broker import InMemoryBrokerClient
from src.infra.inmemory_storage import InMemoryStorageClient
from src.middlewares.error_handler import ApiError, ConflictError
from src.schemas.video_dto import ExternalUrlVideoCreateRequest, LocalFileVideoCreateRequest, VideoCompleteRequest
from src.services.external_video_ingest import ExternalVideoIngestRequest
from src.services.video_service import VideoService
from tests.unit.video_transaction_fakes import (
    FakeSessionFactory,
    FakeVideoRepository,
    FakeVideoStore,
    build_fake_video,
)


@pytest.fixture
def fake_store(monkeypatch) -> FakeVideoStore:
    monkeypatch.setattr("src.services.video_service.VideoRepository", FakeVideoRepository)
    monkeypatch.setattr("src.services.external_video_ingest.VideoRepository", FakeVideoRepository)
    return FakeVideoStore()


def _service(
    store: FakeVideoStore,
    broker: InMemoryBrokerClient,
    storage: InMemoryStorageClient | None = None,
    external_video_ingest=None,
) -> VideoService:
    return VideoService(
        db_session_factory=FakeSessionFactory(store),
        storage_client=storage or InMemoryStorageClient(),
        broker_client=broker,
        external_video_ingest=external_video_ingest,
    )


def _seed(store: FakeVideoStore, *, status: str) -> tuple[UUID, UUID]:
    user_id, video_id = uuid4(), uuid4()
    store.put(build_fake_video(video_id=video_id, user_id=user_id, status=status))
    return user_id, video_id


class TestRetryVideo:
    @pytest.mark.asyncio
    async def test_resets_failure_and_publishes_in_same_commit_under_row_lock(self, fake_store: FakeVideoStore) -> None:
        user_id, video_id = _seed(fake_store, status="FAILED")
        broker = InMemoryBrokerClient()
        trace_id = uuid4()

        result = await _service(fake_store, broker).retry_video(video_id, requester_user_id=user_id, trace_id=trace_id)

        assert result.status_code == 202
        assert fake_store.locked_reads == [video_id]
        assert fake_store.commit_count == 1
        stored = fake_store.videos[video_id]
        assert (stored.status, stored.failed_stage, stored.failure_code) == ("PENDING", None, None)
        assert broker.published_messages[0]["video_ids"] == [str(video_id)]
        assert broker.published_messages[0]["trace_id"] == str(trace_id)

    @pytest.mark.asyncio
    async def test_publish_failure_keeps_failed_state(self, fake_store: FakeVideoStore) -> None:
        user_id, video_id = _seed(fake_store, status="FAILED")

        with pytest.raises(ApiError, match="publish failed after retries"):
            await _service(fake_store, InMemoryBrokerClient(failures_before_success=3)).retry_video(
                video_id,
                requester_user_id=user_id,
                trace_id=uuid4(),
            )

        assert fake_store.commit_count == 0
        assert fake_store.videos[video_id].status == "FAILED"
        assert fake_store.videos[video_id].failed_stage == "STT"

    @pytest.mark.asyncio
    async def test_second_retry_after_transition_is_rejected_without_publishing(
        self,
        fake_store: FakeVideoStore,
    ) -> None:
        user_id, video_id = _seed(fake_store, status="FAILED")
        broker = InMemoryBrokerClient()
        service = _service(fake_store, broker)
        await service.retry_video(video_id, requester_user_id=user_id, trace_id=uuid4())

        with pytest.raises(ConflictError):
            await service.retry_video(video_id, requester_user_id=user_id, trace_id=uuid4())

        assert len(broker.published_messages) == 1


class TestCompleteVideo:
    @staticmethod
    def _storage_with_blob(store: FakeVideoStore, video_id: UUID) -> InMemoryStorageClient:
        storage = InMemoryStorageClient()
        storage.put_object(store.videos[video_id].storage_path, b"video-bytes")
        return storage

    @pytest.mark.asyncio
    async def test_marks_uploaded_and_publishes_in_same_commit(self, fake_store: FakeVideoStore) -> None:
        user_id, video_id = _seed(fake_store, status="PENDING")
        broker = InMemoryBrokerClient()
        storage = self._storage_with_blob(fake_store, video_id)

        result = await _service(fake_store, broker, storage).complete_video(
            video_id,
            VideoCompleteRequest(),
            requester_user_id=user_id,
            trace_id=uuid4(),
        )

        assert (result.status_code, result.payload.status) == (202, "UPLOADED")
        assert fake_store.videos[video_id].status == "UPLOADED"
        assert fake_store.locked_reads == [video_id]
        assert fake_store.commit_count == 1
        assert len(broker.published_messages) == 1

    @pytest.mark.asyncio
    async def test_publish_failure_keeps_pending_so_client_can_complete_again(
        self,
        fake_store: FakeVideoStore,
    ) -> None:
        user_id, video_id = _seed(fake_store, status="PENDING")
        broker = InMemoryBrokerClient(failures_before_success=3)
        service = _service(fake_store, broker, self._storage_with_blob(fake_store, video_id))

        with pytest.raises(ApiError, match="publish failed after retries"):
            await service.complete_video(video_id, VideoCompleteRequest(), requester_user_id=user_id, trace_id=uuid4())

        assert fake_store.videos[video_id].status == "PENDING"

        retry_result = await service.complete_video(
            video_id,
            VideoCompleteRequest(),
            requester_user_id=user_id,
            trace_id=uuid4(),
        )

        assert retry_result.status_code == 202
        assert fake_store.videos[video_id].status == "UPLOADED"
        assert len(broker.published_messages) == 1

    @pytest.mark.asyncio
    async def test_already_uploaded_video_is_not_published_again(self, fake_store: FakeVideoStore) -> None:
        user_id, video_id = _seed(fake_store, status="UPLOADED")
        broker = InMemoryBrokerClient()

        result = await _service(fake_store, broker).complete_video(
            video_id,
            VideoCompleteRequest(),
            requester_user_id=user_id,
            trace_id=uuid4(),
        )

        assert (result.status_code, result.payload.status) == (202, "UPLOADED")
        assert broker.published_messages == []

    @pytest.mark.asyncio
    async def test_concurrent_completion_that_won_the_lock_is_not_duplicated(
        self,
        fake_store: FakeVideoStore,
    ) -> None:
        user_id, video_id = _seed(fake_store, status="PENDING")
        broker = InMemoryBrokerClient()
        storage = self._storage_with_blob(fake_store, video_id)
        read_metadata = storage.get_blob_metadata

        def metadata_after_other_request_committed(object_name: str):
            # 저장소 확인 중 다른 완료 요청이 먼저 커밋한 상황을 만든다.
            fake_store.videos[video_id].status = "UPLOADED"
            return read_metadata(object_name)

        storage.get_blob_metadata = metadata_after_other_request_committed

        result = await _service(fake_store, broker, storage).complete_video(
            video_id,
            VideoCompleteRequest(),
            requester_user_id=user_id,
            trace_id=uuid4(),
        )

        assert (result.status_code, result.payload.status) == (202, "UPLOADED")
        assert broker.published_messages == []
        assert fake_store.commit_count == 0


class _RecordingIngestPort:
    def __init__(self) -> None:
        self.requests: list[ExternalVideoIngestRequest] = []

    async def submit(self, request: ExternalVideoIngestRequest) -> UUID:
        # Async to satisfy the ExternalVideoIngestPort contract.
        self.requests.append(request)
        return request.video.id


class TestCreateVideo:
    @pytest.mark.asyncio
    async def test_external_url_goes_through_injected_ingest_with_trace_and_project(
        self,
        fake_store: FakeVideoStore,
    ) -> None:
        ingest = _RecordingIngestPort()
        broker = InMemoryBrokerClient()
        user_id, project_id, trace_id = uuid4(), uuid4(), uuid4()

        result = await _service(fake_store, broker, external_video_ingest=ingest).create_video(
            ExternalUrlVideoCreateRequest(
                title="External",
                category="IT",
                input_type="EXTERNAL_URL",
                source_url="https://www.youtube.com/watch?v=1",
            ),
            requester_user_id=user_id,
            trace_id=trace_id,
            project_id=project_id,
        )

        assert (result.status_code, result.payload.status) == (202, "PENDING")
        [request] = ingest.requests
        assert request.video.id == result.payload.video_id
        assert (request.trace_id, request.project_id, request.requester_user_id) == (trace_id, project_id, user_id)
        assert broker.published_messages == []

    @pytest.mark.asyncio
    async def test_external_url_without_injected_ingest_commits_video_with_message(
        self,
        fake_store: FakeVideoStore,
    ) -> None:
        broker = InMemoryBrokerClient()
        trace_id = uuid4()

        result = await _service(fake_store, broker).create_video(
            ExternalUrlVideoCreateRequest(
                title="External",
                category="IT",
                input_type="EXTERNAL_URL",
                source_url="https://www.youtube.com/watch?v=1",
            ),
            requester_user_id=uuid4(),
            trace_id=trace_id,
        )

        assert result.status_code == 202
        assert list(fake_store.videos) == [result.payload.video_id]
        assert broker.published_messages[0]["trace_id"] == str(trace_id)

    @pytest.mark.asyncio
    async def test_local_file_does_not_use_ingest_queue(self, fake_store: FakeVideoStore) -> None:
        ingest = _RecordingIngestPort()

        result = await _service(fake_store, InMemoryBrokerClient(), external_video_ingest=ingest).create_video(
            LocalFileVideoCreateRequest(
                title="Upload",
                category="IT",
                input_type="LOCAL_FILE",
                extension=".mp4",
            ),
            requester_user_id=uuid4(),
            trace_id=uuid4(),
        )

        assert result.status_code == 201
        assert ingest.requests == []
        assert list(fake_store.videos) == [result.payload.video_id]
