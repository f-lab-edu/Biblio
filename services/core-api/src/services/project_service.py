from typing import Any
from uuid import UUID, uuid4

from src.infra.broker import BrokerClient, build_message
from src.infra.db.project_repository import ProjectRepository, ProjectWithVideoCount
from src.middlewares.error_handler import ApiError, ConflictError, NotFoundError
from src.models.admin_ops import Project
from src.schemas.project_dto import (
    ProjectCreateRequest,
    ProjectResponse,
    ProjectUpdateRequest,
)
from src.services.transactional_publish import publish_video_messages_in_session


class ProjectService:
    def __init__(self, db_session_factory: Any, broker_client: BrokerClient | None = None) -> None:
        self._db_session_factory = db_session_factory
        self._broker_client = broker_client

    async def create_project(
        self,
        payload: ProjectCreateRequest,
        *,
        requester_user_id: UUID,
    ) -> ProjectResponse:
        self._ensure_db_session_factory()

        async with self._db_session_factory() as session:
            repository = ProjectRepository(session)
            project = await repository.add(
                Project(
                    id=uuid4(),
                    user_id=requester_user_id,
                    title=payload.title,
                )
            )
            await session.commit()
            return self._to_response(ProjectWithVideoCount(project=project, video_count=0))

    async def list_projects(self, *, requester_user_id: UUID) -> list[ProjectResponse]:
        self._ensure_db_session_factory()

        async with self._db_session_factory() as session:
            repository = ProjectRepository(session)
            projects = await repository.list_for_user(requester_user_id)

        return [self._to_response(project) for project in projects]

    async def update_project(
        self,
        project_id: UUID,
        payload: ProjectUpdateRequest,
        *,
        requester_user_id: UUID,
    ) -> ProjectResponse:
        self._ensure_db_session_factory()

        async with self._db_session_factory() as session:
            repository = ProjectRepository(session)
            project = await repository.get_for_user(project_id, requester_user_id)
            if project is None:
                raise NotFoundError("Project not found.")
            if project.lifecycle_state != "ACTIVE":
                raise ConflictError("Project is being deleted.")

            await repository.update_title(project, payload.title)
            video_count = await repository.count_active_videos(project_id)
            await session.commit()
            return self._to_response(
                ProjectWithVideoCount(project=project, video_count=video_count)
            )

    async def delete_project(
        self,
        project_id: UUID,
        *,
        requester_user_id: UUID,
        trace_id: UUID,
    ) -> None:
        self._ensure_db_session_factory()
        self._ensure_broker_client()

        async with self._db_session_factory() as session:
            repository = ProjectRepository(session)
            project = await repository.get_for_user(project_id, requester_user_id, for_update=True)
            if project is None:
                raise NotFoundError("Project not found.")

            if project.lifecycle_state == "DELETING":
                return
            await repository.mark_deleting(project)
            await repository.mark_videos_deleting(project_id)
            await publish_video_messages_in_session(
                session,
                self._broker_client,
                [build_message("PROJECT_DELETE_REQUEST", project_id=project_id, trace_id=trace_id)],
            )
            await session.commit()

    def _ensure_db_session_factory(self) -> None:
        if self._db_session_factory is None:
            raise ApiError("Database session factory is not configured.")

    def _ensure_broker_client(self) -> None:
        if self._broker_client is None:
            raise ApiError("Broker client is not configured.")

    @staticmethod
    def _to_response(project: ProjectWithVideoCount) -> ProjectResponse:
        return ProjectResponse(
            id=project.project.id,
            title=project.project.title,
            video_count=project.video_count,
            created_at=project.project.created_at,
            updated_at=project.project.updated_at,
        )
