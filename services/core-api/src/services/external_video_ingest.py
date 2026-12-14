"""외부 URL 영상 등록을 DB INSERT와 PREPROCESS_REQUEST 발행 한 트랜잭션으로 받는다.

- `ExternalVideoIngestWriter`: 요청 묶음을 한 세션에서 프로젝트 검증 → 일괄 INSERT →
  pgmq.send_batch → commit 한다. 영상마다 별도 메시지와 trace_id를 유지한다.
- `DirectExternalVideoIngest`: 요청 하나를 곧바로 writer에 넘긴다(일괄 수집을 끈 경우).
- `ExternalVideoIngestBatcher`: 요청을 유한 큐에 넣고 짧게 모아 writer에 넘긴다.
  큐가 가득 차 정해진 시간 안에 자리가 나지 않으면 503으로 거절해 DB를 보호한다.
"""

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol
from uuid import UUID

from src.common.logging import error as log_error
from src.infra.broker import BrokerClient, build_message
from src.infra.db.admin_repository import AdminRepository, ProjectProjection
from src.infra.db.video_repository import VideoRepository
from src.middlewares.error_handler import (
    ApiError, ConflictError, InvalidArgumentError, NotFoundError, ServiceUnavailableError,
)
from src.models.video import Video
from src.services.transactional_publish import publish_video_messages_in_session

PREPROCESS_MESSAGE_TYPE = "PREPROCESS_REQUEST"

IngestOutcome = UUID | ApiError


@dataclass(frozen=True, slots=True)
class ExternalVideoIngestRequest:
    video: Video
    requester_user_id: UUID
    project_id: UUID | None
    trace_id: UUID


class ExternalVideoIngestPort(Protocol):
    async def submit(self, request: ExternalVideoIngestRequest) -> UUID: ...

    async def submit_many(self, requests: Sequence[ExternalVideoIngestRequest]) -> list[UUID]: ...


class ExternalVideoIngestWriter:
    def __init__(
        self,
        *,
        db_session_factory: Any,
        broker_client: BrokerClient,
    ) -> None:
        self._db_session_factory = db_session_factory
        self._broker_client = broker_client

    async def write(self, requests: Sequence[ExternalVideoIngestRequest]) -> list[IngestOutcome]:
        """요청 순서대로 결과를 돌려준다. 프로젝트 검증 실패는 그 요청만 거절한다."""
        async with self._db_session_factory() as session:
            rejections = await self._find_project_rejections(session, requests)
            accepted = [request for request in requests if _admission_key(request) not in rejections]
            if accepted:
                await VideoRepository(session).add_all([request.video for request in accepted])
                await publish_video_messages_in_session(
                    session,
                    self._broker_client,
                    [
                        build_message(PREPROCESS_MESSAGE_TYPE, video_ids=[item.video.id], trace_id=item.trace_id)
                        for item in accepted
                    ],
                )
                await session.commit()
        return [rejections.get(_admission_key(request), request.video.id) for request in requests]

    @staticmethod
    async def _find_project_rejections(
        session: Any,
        requests: Sequence[ExternalVideoIngestRequest],
    ) -> dict[tuple[UUID, UUID], ApiError]:
        keys = {key for request in requests if (key := _admission_key(request)) is not None}
        if not keys:
            return {}
        projects = await AdminRepository(session).get_projects_for_ingest({key[0] for key in keys})
        rejections = {}
        for project_id, user_id in keys:
            try:
                ensure_ingest_allowed(projects.get(project_id), user_id)
            except ApiError as exc:
                rejections[project_id, user_id] = exc
        return rejections


def ensure_project_owner(project: ProjectProjection | None, user_id: UUID) -> ProjectProjection:
    if project is None or project.user_id != user_id:
        raise NotFoundError("Project not found.")
    return project


def ensure_ingest_allowed(project: ProjectProjection | None, user_id: UUID) -> None:
    project = ensure_project_owner(project, user_id)
    if project.search_serving_state == "ROLLBACK_EXCLUDED":
        raise ConflictError("Project is in rollback recovery; new video ingest is temporarily blocked.")
    if project.lifecycle_state == "DELETING":
        raise ConflictError("Project is being deleted; new video ingest is blocked.")


class DirectExternalVideoIngest:
    def __init__(self, writer: ExternalVideoIngestWriter) -> None:
        self._writer = writer

    async def submit(self, request: ExternalVideoIngestRequest) -> UUID:
        [video_id] = await self.submit_many([request])
        return video_id

    async def submit_many(self, requests: Sequence[ExternalVideoIngestRequest]) -> list[UUID]:
        return [_unwrap_outcome(outcome) for outcome in await self._writer.write(requests)]


@dataclass(frozen=True, slots=True)
class IngestBatchPolicy:
    max_batch_size: int
    max_wait_seconds: float
    queue_capacity: int
    enqueue_timeout_seconds: float
    max_concurrent_flushes: int


@dataclass(slots=True)
class _PendingIngest:
    requests: Sequence[ExternalVideoIngestRequest]
    result: asyncio.Future[list[IngestOutcome]] = field(repr=False)


class ExternalVideoIngestBatcher:
    """프로세스 안의 유한 큐. 이벤트 루프 하나에 묶여 동작한다.

    수집 태스크는 큐가 비면 스스로 끝나고 다음 요청이 들어오면 다시 시작된다.
    그래서 요청이 없을 때 남는 백그라운드 태스크가 없다.
    """

    def __init__(
        self,
        *,
        flush_batch: Callable[[Sequence[ExternalVideoIngestRequest]], Awaitable[list[IngestOutcome]]],
        policy: IngestBatchPolicy,
    ) -> None:
        self._flush_batch = flush_batch
        self._policy = policy
        self._queue: deque[_PendingIngest] = deque()
        self._queued_videos = 0
        self._closed = False
        self._has_work = asyncio.Event()
        self._has_space = asyncio.Event()
        self._flush_slots = asyncio.Semaphore(policy.max_concurrent_flushes)
        self._collector: asyncio.Task[None] | None = None
        self._flush_tasks: set[asyncio.Task[None]] = set()

    async def submit(self, request: ExternalVideoIngestRequest) -> UUID:
        [video_id] = await self.submit_many([request])
        return video_id

    async def submit_many(self, requests: Sequence[ExternalVideoIngestRequest]) -> list[UUID]:
        limit = min(self._policy.max_batch_size, self._policy.queue_capacity)
        if not 0 < len(requests) <= limit:
            raise InvalidArgumentError(f"Submit between 1 and {limit} videos at once.")
        loop = asyncio.get_running_loop()
        pending = _PendingIngest(requests=requests, result=loop.create_future())
        await self._enqueue(pending)
        if self._collector is None or self._collector.done():
            self._collector = loop.create_task(self._collect_until_empty())
        return [_unwrap_outcome(outcome) for outcome in await pending.result]

    async def close(self) -> None:
        """Finish all admitted transactions before releasing the application's DB pool."""
        self._closed = True
        self._has_space.set()
        if self._collector is not None:
            await self._collector
        if self._flush_tasks:
            await asyncio.gather(*self._flush_tasks)

    async def _enqueue(self, pending: _PendingIngest) -> None:
        weight = len(pending.requests)
        if self._queued_videos + weight > self._policy.queue_capacity:
            try:
                async with asyncio.timeout(self._policy.enqueue_timeout_seconds):
                    while not self._closed and self._queued_videos + weight > self._policy.queue_capacity:
                        self._has_space.clear()
                        await self._has_space.wait()
            except TimeoutError as exc:
                raise ServiceUnavailableError("Video ingest queue is full. Retry later.") from exc
        if self._closed:
            raise ServiceUnavailableError("Video ingestion is shutting down. Retry later.")
        self._queue.append(pending)
        self._queued_videos += weight
        self._has_work.set()

    async def _collect_until_empty(self) -> None:
        while self._queue:
            await self._flush_slots.acquire()
            batch = await self._take_batch()
            task = asyncio.create_task(self._flush(batch))
            self._flush_tasks.add(task)
            task.add_done_callback(self._flush_tasks.discard)

    async def _take_batch(self) -> list[_PendingIngest]:
        batch: list[_PendingIngest] = []
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._policy.max_wait_seconds
        remaining = self._policy.max_batch_size
        while remaining:
            if not self._queue:
                self._has_work.clear()
                if loop.time() >= deadline:
                    break
                try:
                    async with asyncio.timeout_at(deadline):
                        await self._has_work.wait()
                except TimeoutError:
                    break
            weight = len(self._queue[0].requests)
            if weight > remaining:
                break
            batch.append(self._queue.popleft())
            self._queued_videos -= weight
            remaining -= weight
            self._has_space.set()
        return batch

    async def _flush(self, batch: list[_PendingIngest]) -> None:
        try:
            requests = [request for pending in batch for request in pending.requests]
            outcomes = await self._flush_batch(requests)
            _resolve_batch(batch, outcomes)
        except Exception as exc:  # 묶음 전체 실패는 각 요청에 그대로 전달한다.
            log_error(
                "video.ingest.batch.failed",
                batch_size=len(batch),
                error_type=type(exc).__name__,
            )
            _fail_batch(batch, exc)
        finally:
            self._flush_slots.release()


def build_ingest_batch_policy(settings: Any) -> IngestBatchPolicy:
    return IngestBatchPolicy(
        max_batch_size=settings.external_ingest_batch_max_size,
        max_wait_seconds=settings.external_ingest_batch_max_wait_ms / 1000,
        queue_capacity=settings.external_ingest_queue_capacity,
        enqueue_timeout_seconds=settings.external_ingest_enqueue_timeout_ms / 1000,
        max_concurrent_flushes=settings.external_ingest_max_concurrent_flushes,
    )


def _admission_key(request: ExternalVideoIngestRequest) -> tuple[UUID, UUID] | None:
    if request.project_id is None:
        return None
    return request.project_id, request.requester_user_id


def _unwrap_outcome(outcome: IngestOutcome) -> UUID:
    if isinstance(outcome, ApiError):
        raise type(outcome)(outcome.message) from outcome
    return outcome


def _resolve_batch(batch: list[_PendingIngest], outcomes: list[IngestOutcome]) -> None:
    if len(outcomes) != sum(len(pending.requests) for pending in batch):
        raise ApiError("Video ingest batch returned a mismatched number of results.")
    start = 0
    for pending in batch:
        stop = start + len(pending.requests)
        if not pending.result.done():
            pending.result.set_result(outcomes[start:stop])
        start = stop


def _fail_batch(batch: list[_PendingIngest], exc: Exception) -> None:
    error = exc if isinstance(exc, ApiError) else ApiError("Video ingest batch failed.")
    for pending in batch:
        if not pending.result.done():
            pending.result.set_exception(type(error)(error.message))
