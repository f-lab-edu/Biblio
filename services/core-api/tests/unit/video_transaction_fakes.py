"""DB 없이 영상 트랜잭션 경계를 검증하기 위한 테스트 더블.

세션마다 저장소의 영상을 복사해 읽고, commit 때만 저장소에 반영한다.
그래서 commit 없이 끝난 상태 변경은 저장소에 남지 않는다.
"""

import copy
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any
from uuid import UUID


@dataclass(slots=True)
class FakeVideoStore:
    videos: dict[UUID, Any] = field(default_factory=dict)
    commit_count: int = 0
    savepoint_rollbacks: int = 0
    locked_reads: list[UUID] = field(default_factory=list)
    inserted_batch_sizes: list[int] = field(default_factory=list)

    def put(self, video: Any) -> None:
        self.videos[video.id] = copy.copy(video)


class FakeSavepoint:
    def __init__(self, store: FakeVideoStore) -> None:
        self._store = store

    async def __aenter__(self) -> "FakeSavepoint":
        # Async to satisfy the AsyncSessionTransaction context manager contract.
        return self

    async def __aexit__(self, exc_type, exc, traceback) -> bool:
        # Async to satisfy the AsyncSessionTransaction context manager contract.
        if exc_type is not None:
            self._store.savepoint_rollbacks += 1
        return False


class FakeSession:
    def __init__(self, store: FakeVideoStore) -> None:
        self.store = store
        self.loaded: dict[UUID, Any] = {}
        self.pending: list[Any] = []

    async def __aenter__(self) -> "FakeSession":
        # Async to satisfy the AsyncSession context manager contract.
        return self

    async def __aexit__(self, exc_type, exc, traceback) -> bool:
        # Async to satisfy the AsyncSession context manager contract.
        return False

    def begin_nested(self) -> FakeSavepoint:
        return FakeSavepoint(self.store)

    async def commit(self) -> None:
        # Async to satisfy the AsyncSession contract.
        for video in [*self.loaded.values(), *self.pending]:
            self.store.videos[video.id] = copy.copy(video)
        self.store.commit_count += 1

    def load(self, video_id: UUID) -> Any | None:
        stored = self.store.videos.get(video_id)
        if stored is None:
            return None
        self.loaded[video_id] = copy.copy(stored)
        return self.loaded[video_id]


class FakeSessionFactory:
    def __init__(self, store: FakeVideoStore) -> None:
        self.store = store

    def __call__(self) -> FakeSession:
        return FakeSession(self.store)


class FakeVideoRepository:
    def __init__(self, session: FakeSession) -> None:
        self.session = session

    async def add(self, video: Any) -> Any:
        # Async to satisfy the VideoRepository contract.
        self.session.pending.append(video)
        return video

    async def add_all(self, videos: list[Any]) -> list[Any]:
        # Async to satisfy the VideoRepository contract.
        self.session.pending.extend(videos)
        self.session.store.inserted_batch_sizes.append(len(videos))
        return videos

    async def get_by_id(self, video_id: UUID) -> Any | None:
        # Async to satisfy the VideoRepository contract.
        return self.session.load(video_id)

    async def get_by_id_for_update(self, video_id: UUID) -> Any | None:
        # Async to satisfy the VideoRepository contract.
        self.session.store.locked_reads.append(video_id)
        return self.session.load(video_id)


def build_fake_video(
    *,
    video_id: UUID,
    user_id: UUID,
    status: str,
    input_type: str = "LOCAL_FILE",
) -> SimpleNamespace:
    return SimpleNamespace(
        id=video_id,
        user_id=user_id,
        status=status,
        input_type=input_type,
        storage_path=f"videos/{user_id}/{video_id}/original.mp4",
        failed_stage="STT" if status == "FAILED" else None,
        failure_code="STT_FAILED" if status == "FAILED" else None,
        failure_trace_id=None,
    )
