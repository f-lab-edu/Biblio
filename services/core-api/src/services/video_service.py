import asyncio
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

from src.common.logging import error as log_error
from src.common.logging import info as log_info
from src.infra.broker import BrokerClient, build_message
from src.infra.db.admin_repository import AdminRepository, ProjectProjection
from src.infra.db.video_repository import VideoRepository
from src.infra.storage import MAX_UPLOAD_SIZE_BYTES, SignedUrlRequest, StorageClient
from src.middlewares.error_handler import (
    ApiError,
    ConflictError,
    FileTooLargeError,
    ForbiddenError,
    InvalidArgumentError,
    NotFoundError,
)
from src.models.video import Video
from src.schemas.video_dto import (
    BatchDeleteVideosResponse,
    DeleteVideoResponse,
    ExternalUrlVideoCreateResponse,
    ExternalVideoBatchRequest,
    ExternalVideoBatchResponse,
    ExternalVideoReceipt,
    LocalFileVideoCreateRequest,
    LocalFileVideoCreateResponse,
    PlaybackUrlResponse,
    RetryVideoResponse,
    VideoCompleteRequest,
    VideoCompleteResponse,
    VideoCreateRequest,
    VideoListResponse,
    VideoMutationRequest,
    VideoResponse,
)
from src.services.external_video_ingest import (
    DirectExternalVideoIngest,
    ExternalVideoIngestPort,
    ExternalVideoIngestRequest,
    ExternalVideoIngestWriter,
    PREPROCESS_MESSAGE_TYPE,
    ensure_ingest_allowed,
    ensure_project_owner,
)
from src.services.transactional_publish import publish_video_messages_in_session


@dataclass(frozen=True, slots=True)
class VideoActionResult:
    payload: Any
    status_code: int


COMPLETED_UPLOAD_STATUS_CODES = {"UPLOADED": 202, "PROCESSING": 200, "READY": 200}


class VideoService:
    def __init__(
        self,
        *,
        db_session_factory: Any,
        storage_client: StorageClient | None,
        broker_client: BrokerClient | None,
        external_video_ingest: ExternalVideoIngestPort | None = None,
    ) -> None:
        self._db_session_factory = db_session_factory
        self._storage_client = storage_client
        self._broker_client = broker_client
        # 주입하지 않으면 요청마다 곧바로 한 건짜리 트랜잭션으로 INSERT·발행한다.
        self._external_video_ingest = external_video_ingest

    async def create_video(
        self,
        payload: VideoCreateRequest,
        *,
        requester_user_id: UUID,
        trace_id: UUID,
        project_id: UUID | None = None,
    ) -> VideoActionResult:
        self._ensure_db_session_factory()

        video = self._pending_video(payload, requester_user_id, project_id)
        if isinstance(payload, LocalFileVideoCreateRequest):
            self._ensure_storage_client()
            return await self._create_local_file_video(
                video,
                requester_user_id=requester_user_id,
                project_id=project_id,
            )
        return await self._create_external_url_video(
            video,
            requester_user_id=requester_user_id,
            project_id=project_id,
            trace_id=trace_id,
        )

    def _pending_video(
        self, payload: VideoCreateRequest, requester_user_id: UUID, project_id: UUID | None,
    ) -> Video:
        video_id = uuid4()
        storage_path = self._build_storage_path(
            requester_user_id=requester_user_id,
            video_id=video_id,
            payload=payload,
        )
        source_url = str(payload.source_url) if hasattr(payload, "source_url") else None

        return Video(
            id=video_id,
            user_id=requester_user_id,
            project_id=project_id,
            title=payload.title,
            category=payload.category,
            input_type=payload.input_type,
            source_url=source_url,
            storage_path=storage_path,
            status="PENDING",
        )

    async def create_external_batch(
        self, payload: ExternalVideoBatchRequest, *, requester_user_id: UUID,
    ) -> ExternalVideoBatchResponse:
        self._ensure_db_session_factory()
        requests = [
            ExternalVideoIngestRequest(
                video=self._pending_video(item, requester_user_id, payload.project_id),
                requester_user_id=requester_user_id,
                project_id=payload.project_id,
                trace_id=uuid4(),
            )
            for item in payload.videos
        ]
        ids = await self._get_external_video_ingest().submit_many(requests)
        return ExternalVideoBatchResponse(videos=[
            ExternalVideoReceipt(video_id=video_id, trace_id=request.trace_id)
            for video_id, request in zip(ids, requests, strict=True)
        ])

    async def _create_local_file_video(
        self,
        video: Video,
        *,
        requester_user_id: UUID,
        project_id: UUID | None,
    ) -> VideoActionResult:
        async with self._db_session_factory() as session:
            if project_id is not None:
                await self._ensure_project_accepts_ingest(
                    session,
                    project_id=project_id,
                    requester_user_id=requester_user_id,
                )
            repository = VideoRepository(session)
            await repository.add(video)
            await session.commit()

        signed_url = await asyncio.to_thread(
            self._generate_signed_url,
            SignedUrlRequest(
                object_name=video.storage_path,
                operation="upload",
                max_size_bytes=MAX_UPLOAD_SIZE_BYTES,
            )
        )
        return VideoActionResult(
            payload=LocalFileVideoCreateResponse(
                video_id=video.id,
                status="PENDING",
                signed_url=signed_url.url,
                expires_at=signed_url.expires_at,
                upload_headers=signed_url.required_headers,
            ),
            status_code=201,
        )

    async def _create_external_url_video(
        self,
        video: Video,
        *,
        requester_user_id: UUID,
        project_id: UUID | None,
        trace_id: UUID,
    ) -> VideoActionResult:
        # 영상 INSERT와 PREPROCESS_REQUEST 발행은 같은 트랜잭션에서 함께 커밋되거나 함께 취소된다.
        video_id = await self._get_external_video_ingest().submit(
            ExternalVideoIngestRequest(
                video=video,
                requester_user_id=requester_user_id,
                project_id=project_id,
                trace_id=trace_id,
            )
        )
        return VideoActionResult(
            payload=ExternalUrlVideoCreateResponse(
                video_id=video_id,
                status="PENDING",
            ),
            status_code=202,
        )

    async def complete_video(
        self,
        video_id: UUID,
        payload: VideoCompleteRequest,
        *,
        requester_user_id: UUID,
        trace_id: UUID,
    ) -> VideoActionResult:
        del payload
        self._ensure_db_session_factory()
        self._ensure_storage_client()

        async with self._db_session_factory() as session:
            _, video = await self._get_video_for_requester(
                session,
                video_id=video_id,
                requester_user_id=requester_user_id,
            )
            if video.input_type != "LOCAL_FILE":
                raise InvalidArgumentError("Upload completion is only supported for LOCAL_FILE videos.")
            if video.status != "PENDING":
                return self._completed_upload_result(video)
            storage_path = self._require_storage_path(video)

        # 저장소 조회는 행 잠금 밖에서 한다.
        size_bytes = await asyncio.to_thread(self._get_upload_size_bytes, storage_path)
        if size_bytes > MAX_UPLOAD_SIZE_BYTES:
            await self.delete_video(
                video_id,
                requester_user_id=requester_user_id,
                trace_id=trace_id,
            )
            raise FileTooLargeError()

        self._ensure_broker_client()
        return await self._mark_uploaded_and_publish(video_id, trace_id=trace_id)

    async def _mark_uploaded_and_publish(self, video_id: UUID, *, trace_id: UUID) -> VideoActionResult:
        async with self._db_session_factory() as session:
            video = await VideoRepository(session).get_by_id_for_update(video_id)
            if video is None:
                raise NotFoundError("Video was not found.")
            # 동시에 들어온 다른 완료 요청이 먼저 전이했다면 다시 발행하지 않는다.
            if video.status != "PENDING":
                return self._completed_upload_result(video)
            video.status = "UPLOADED"
            await publish_video_messages_in_session(
                session,
                self._broker_client,
                [build_message(PREPROCESS_MESSAGE_TYPE, video_ids=[video_id], trace_id=trace_id)],
            )
            await session.commit()

        return VideoActionResult(
            payload=VideoCompleteResponse(video_id=video_id, status="UPLOADED"),
            status_code=202,
        )

    @staticmethod
    def _completed_upload_result(video: Video) -> VideoActionResult:
        # UPLOADED는 상태 전이와 PREPROCESS_REQUEST가 같은 트랜잭션으로 커밋된 상태라 재발행하지 않는다.
        status_code = COMPLETED_UPLOAD_STATUS_CODES.get(video.status)
        if status_code is None:
            raise ConflictError("Video upload cannot be completed from the current state.")
        return VideoActionResult(
            payload=VideoCompleteResponse(video_id=video.id, status=video.status),
            status_code=status_code,
        )

    async def list_videos(
        self,
        *,
        requester_user_id: UUID,
        project_id: UUID | None = None,
        limit: int = 20,
        cursor: str | None = None,
    ) -> VideoListResponse:
        self._ensure_db_session_factory()

        async with self._db_session_factory() as session:
            if project_id is not None:
                await self._ensure_project_owned(
                    session,
                    project_id=project_id,
                    requester_user_id=requester_user_id,
                )
            repository = VideoRepository(session)
            page = await repository.list_for_user(
                requester_user_id,
                project_id=project_id,
                limit=limit,
                cursor=cursor,
            )

        return VideoListResponse(
            items=[self._to_video_response(video) for video in page.items],
            next_cursor=page.next_cursor,
        )

    async def get_video(
        self,
        video_id: UUID,
        *,
        requester_user_id: UUID,
    ) -> VideoResponse:
        self._ensure_db_session_factory()

        async with self._db_session_factory() as session:
            _, video = await self._get_video_for_requester(
                session,
                video_id=video_id,
                requester_user_id=requester_user_id,
            )
            return self._to_video_response(video)

    async def update_video(
        self,
        video_id: UUID,
        payload: VideoMutationRequest,
        *,
        requester_user_id: UUID,
    ) -> VideoResponse:
        self._ensure_db_session_factory()

        async with self._db_session_factory() as session:
            _, video = await self._get_video_for_requester(
                session,
                video_id=video_id,
                requester_user_id=requester_user_id,
            )
            if video.status == "DELETING":
                raise ConflictError("Deleting videos cannot be modified.")

            if payload.title is not None:
                video.title = payload.title
            if payload.category is not None:
                video.category = payload.category

            await session.commit()
            await session.refresh(video)
            return self._to_video_response(video)

    async def delete_video(
        self,
        video_id: UUID,
        *,
        requester_user_id: UUID,
        trace_id: UUID,
    ) -> VideoActionResult:
        result = await self.delete_videos(
            [video_id],
            requester_user_id=requester_user_id,
            trace_id=trace_id,
        )
        return VideoActionResult(
            payload=DeleteVideoResponse(video_id=video_id, delete_requested=True),
            status_code=result.status_code,
        )

    async def delete_videos(
        self,
        video_ids: list[UUID],
        *,
        requester_user_id: UUID,
        trace_id: UUID,
    ) -> VideoActionResult:
        self._ensure_db_session_factory()
        self._ensure_broker_client()

        unique_video_ids = list(dict.fromkeys(video_ids))
        async with self._db_session_factory() as session:
            repository = VideoRepository(session)
            videos = await repository.lock_by_ids_for_user(unique_video_ids, requester_user_id)
            if len(videos) != len(unique_video_ids):
                raise NotFoundError("Video was not found.")
            pending = [video for video in videos if video.status != "DELETING"]
            if pending:
                for video in pending:
                    video.status = "DELETING"
                await publish_video_messages_in_session(
                    session,
                    self._broker_client,
                    [build_message("DELETE_REQUEST", video_ids=[video.id for video in pending], trace_id=trace_id)],
                )
                await session.commit()
        return VideoActionResult(
            payload=BatchDeleteVideosResponse(video_ids=unique_video_ids, delete_requested=True),
            status_code=202,
        )

    async def retry_video(
        self,
        video_id: UUID,
        *,
        requester_user_id: UUID,
        trace_id: UUID,
    ) -> VideoActionResult:
        self._ensure_db_session_factory()
        self._ensure_broker_client()

        async with self._db_session_factory() as session:
            # 행을 잠가 동시에 들어온 재시도 중 하나만 FAILED에서 전이하고 발행한다.
            _, video = await self._get_video_for_requester(
                session,
                video_id=video_id,
                requester_user_id=requester_user_id,
                for_update=True,
            )
            if video.status != "FAILED":
                raise ConflictError("Only failed videos can be retried.")

            video.status = "PENDING"
            video.failed_stage = None
            video.failure_code = None
            video.failure_trace_id = None
            await publish_video_messages_in_session(
                session,
                self._broker_client,
                [build_message(PREPROCESS_MESSAGE_TYPE, video_ids=[video_id], trace_id=trace_id)],
            )
            await session.commit()

        return VideoActionResult(
            payload=RetryVideoResponse(video_id=video_id, status="PENDING"),
            status_code=202,
        )

    async def issue_playback_url(
        self,
        video_id: UUID,
        *,
        requester_user_id: UUID,
    ) -> PlaybackUrlResponse:
        self._ensure_db_session_factory()
        self._ensure_storage_client()

        async with self._db_session_factory() as session:
            _, video = await self._get_video_for_requester(
                session,
                video_id=video_id,
                requester_user_id=requester_user_id,
            )

        if video.status != "READY":
            raise ConflictError("Playback URL can only be issued for READY videos.")

        signed_url = self._generate_signed_url(
            SignedUrlRequest(
                object_name=self._require_storage_path(video),
                operation="download",
            )
        )
        return PlaybackUrlResponse(
            signed_url=signed_url.url,
            expires_at=signed_url.expires_at,
        )

    @staticmethod
    def _build_storage_path(
        *,
        requester_user_id: UUID,
        video_id: UUID,
        payload: VideoCreateRequest,
    ) -> str:
        base = f"videos/{requester_user_id}/{video_id}/original"
        if isinstance(payload, LocalFileVideoCreateRequest):
            return f"{base}{payload.extension}"
        return base

    def _ensure_db_session_factory(self) -> None:
        if self._db_session_factory is None:
            raise ApiError("Database session factory is not configured.")

    def _ensure_storage_client(self) -> None:
        if self._storage_client is None:
            raise ApiError("Storage client is not configured.")

    def _ensure_broker_client(self) -> None:
        if self._broker_client is None:
            raise ApiError("Broker client is not configured.")

    def _get_external_video_ingest(self) -> ExternalVideoIngestPort:
        if self._external_video_ingest is not None:
            return self._external_video_ingest
        self._ensure_broker_client()
        return DirectExternalVideoIngest(
            ExternalVideoIngestWriter(
                db_session_factory=self._db_session_factory,
                broker_client=self._broker_client,
            )
        )

    def _get_upload_size_bytes(self, object_name: str) -> int:
        metadata = self._storage_client.get_blob_metadata(object_name)
        if not metadata.exists:
            raise InvalidArgumentError("Uploaded object was not found in storage.")
        if metadata.size_bytes is None:
            raise ApiError("Uploaded object metadata is incomplete.")
        return metadata.size_bytes

    async def _get_video_for_requester(
        self,
        session: Any,
        *,
        video_id: UUID,
        requester_user_id: UUID,
        for_update: bool = False,
    ) -> tuple[VideoRepository, Video]:
        repository = VideoRepository(session)
        if for_update:
            video = await repository.get_by_id_for_update(video_id)
        else:
            video = await repository.get_by_id(video_id)
        if video is None:
            raise NotFoundError("Video was not found.")
        if video.user_id != requester_user_id:
            raise ForbiddenError("You do not have access to this video.")
        return repository, video

    @staticmethod
    async def _ensure_project_accepts_ingest(
        session: Any,
        *,
        project_id: UUID,
        requester_user_id: UUID,
    ) -> None:
        projects = await AdminRepository(session).get_projects_for_ingest({project_id})
        ensure_ingest_allowed(projects.get(project_id), requester_user_id)

    @staticmethod
    async def _ensure_project_owned(
        session: Any,
        *,
        project_id: UUID,
        requester_user_id: UUID,
    ) -> ProjectProjection:
        project = await AdminRepository(session).get_project(project_id)
        return ensure_project_owner(project, requester_user_id)

    def _generate_signed_url(self, request: SignedUrlRequest):
        try:
            result = self._storage_client.generate_signed_url(request)
            log_info(
                "storage.signed_url.generated",
                object_name=request.object_name,
                operation=request.operation,
            )
            return result
        except Exception as exc:
            log_error(
                "storage.signed_url.failed",
                object_name=request.object_name,
                operation=request.operation,
                error_type=type(exc).__name__,
                # 임시 디버깅용: 서명 URL 실패 원인을 추적한다.
                # repr(exc)에는 버킷 이름·경로·계정 같은 내부 정보가 섞일 수 있다.
                # 배포 안정화 후에는 error_type만 남기고 이 줄을 제거한다.
                error_detail=repr(exc),
            )
            raise ApiError("Failed to generate a signed URL.") from exc

    @staticmethod
    def _require_storage_path(video: Video) -> str:
        if video.storage_path is None:
            raise ApiError("Video storage path is not configured.")
        return video.storage_path

    @staticmethod
    def _to_video_response(video: Video) -> VideoResponse:
        return VideoResponse(
            video_id=video.id,
            status=video.status,
            title=video.title,
            category=video.category,
            input_type=video.input_type,
            source_url=video.source_url,
            failed_stage=video.failed_stage,
            failure_code=video.failure_code,
            failure_trace_id=video.failure_trace_id,
            storage_path=video.storage_path,
            created_at=video.created_at,
            updated_at=video.updated_at,
        )
