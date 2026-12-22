from dataclasses import dataclass
from typing import Any
from uuid import UUID

from src.infra.db.project_repository import ProjectRepository
from src.infra.db.video_repository import VideoRepository
from src.usecases.delete_video import DeleteVideoUseCase

DELETE_PAGE_SIZE = 100


@dataclass(slots=True)
class DeleteProjectResult:
    deleted_video_count: int
    duplicate_video_count: int


class DeleteProjectUseCase:
    def __init__(
        self,
        *,
        video_repository: VideoRepository,
        delete_video_use_case: DeleteVideoUseCase,
        session_factory: Any,
    ) -> None:
        self._video_repository = video_repository
        self._delete_video_use_case = delete_video_use_case
        self._project_repository = ProjectRepository(session_factory)

    async def execute(self, *, project_id: str, trace_id: str) -> DeleteProjectResult:
        await self._video_repository.mark_project_videos_deleting(project_id)
        cursor: UUID | None = None
        deleted = duplicates = 0
        while video_ids := await self._video_repository.list_project_video_ids(
            project_id, after_id=cursor, limit=DELETE_PAGE_SIZE,
        ):
            result = await self._delete_video_use_case.execute(
                video_ids=[str(video_id) for video_id in video_ids], trace_id=trace_id,
            )
            deleted += result.deleted_count
            duplicates += result.duplicate_count
            cursor = video_ids[-1]
        await self._project_repository.delete_project_records(project_id)
        return DeleteProjectResult(deleted_video_count=deleted, duplicate_video_count=duplicates)
