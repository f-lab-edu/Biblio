from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient

from src.infra.db.video_repository import VideoRepository
from src.infra.inmemory_broker import InMemoryBrokerClient
from src.models.admin_ops import Project
from tests.support import AppContext, auth_headers, create_token


@pytest.mark.asyncio
async def test_post_videos_local_file_returns_201_and_persists_pending_video(
    app_context: AppContext,
    api_client: AsyncClient,
) -> None:
    requester_user_id = str(uuid4())
    token = create_token(app_context.settings.jwt_secret_key, requester_user_id)
    response = await api_client.post(
        "/api/v1/videos",
        headers=auth_headers(token),
        json={
            "title": "Local upload",
            "category": "GENERAL",
            "input_type": "LOCAL_FILE",
            "extension": ".MP4",
        },
    )

    assert response.status_code == 201
    body = response.json()
    assert body["status"] == "PENDING"
    assert body["signed_url"].endswith(".mp4?method=put")

    async with app_context.session_factory() as session:
        repository = VideoRepository(session)
        stored_video = await repository.get_by_id_for_user(UUID(body["video_id"]), UUID(requester_user_id))

    assert stored_video is not None
    assert stored_video.status == "PENDING"


@pytest.mark.asyncio
async def test_post_videos_external_url_returns_202_and_publishes_message(
    app_context: AppContext,
    api_client: AsyncClient,
) -> None:
    requester_user_id = str(uuid4())
    token = create_token(app_context.settings.jwt_secret_key, requester_user_id)
    response = await api_client.post(
        "/api/v1/videos",
        headers=auth_headers(token),
        json={
            "title": "External upload",
            "category": "IT",
            "input_type": "EXTERNAL_URL",
            "source_url": "https://www.youtube.com/watch?v=1",
        },
    )

    assert response.status_code == 202
    body = response.json()
    assert body["status"] == "PENDING"
    assert app_context.app.state.container.broker_client.published_messages[0]["message_type"] == "PREPROCESS_REQUEST"

    async with app_context.session_factory() as session:
        repository = VideoRepository(session)
        stored_video = await repository.get_by_id_for_user(UUID(body["video_id"]), UUID(requester_user_id))

    assert stored_video is not None
    assert stored_video.source_url == "https://www.youtube.com/watch?v=1"


@pytest.mark.asyncio
async def test_post_videos_requires_authentication(
    api_client: AsyncClient,
) -> None:
    response = await api_client.post(
        "/api/v1/videos",
        json={
            "title": "No auth",
            "category": "GENERAL",
            "input_type": "LOCAL_FILE",
            "extension": ".mp4",
        },
    )

    assert response.status_code == 401
    assert response.json()["code"] == "UNAUTHENTICATED"


@pytest.mark.asyncio
async def test_post_videos_rejects_invalid_extension(
    app_context: AppContext,
    api_client: AsyncClient,
) -> None:
    requester_user_id = uuid4()
    token = create_token(app_context.settings.jwt_secret_key, str(requester_user_id))
    response = await api_client.post(
        "/api/v1/videos",
        headers=auth_headers(token),
        json={
            "title": "Bad extension",
            "category": "GENERAL",
            "input_type": "LOCAL_FILE",
            "extension": ".exe",
        },
    )

    assert response.status_code == 400
    assert response.json()["code"] == "UNSUPPORTED_FILE_TYPE"
    assert app_context.app.state.container.broker_client.published_messages == []

    async with app_context.session_factory() as session:
        page = await VideoRepository(session).list_for_user(requester_user_id, limit=20)

    assert page.items == []


@pytest.mark.asyncio
async def test_post_videos_returns_500_after_broker_retry_failure(
    app_context: AppContext,
    api_client: AsyncClient,
) -> None:
    app_context.app.state.container.broker_client = InMemoryBrokerClient(failures_before_success=3)
    token = create_token(app_context.settings.jwt_secret_key, str(uuid4()))
    response = await api_client.post(
        "/api/v1/videos",
        headers=auth_headers(token),
        json={
            "title": "Broken broker",
            "category": "LEGAL",
            "input_type": "EXTERNAL_URL",
            "source_url": "https://www.youtube.com/watch?v=fail",
        },
    )

    assert response.status_code == 500
    assert response.json()["code"] == "INTERNAL_ERROR"


@pytest.mark.asyncio
async def test_post_project_videos_rejects_rollback_excluded_project(
    app_context: AppContext,
    api_client: AsyncClient,
) -> None:
    requester_user_id = uuid4()
    project_id = uuid4()
    async with app_context.session_factory() as session:
        session.add(
            Project(
                id=project_id,
                user_id=requester_user_id,
                title="Recovering project",
                search_serving_state="ROLLBACK_EXCLUDED",
            )
        )
        await session.commit()

    token = create_token(app_context.settings.jwt_secret_key, str(requester_user_id))
    response = await api_client.post(
        f"/api/v1/projects/{project_id}/videos",
        headers=auth_headers(token),
        json={
            "title": "Blocked upload",
            "category": "GENERAL",
            "input_type": "LOCAL_FILE",
            "extension": ".mp4",
        },
    )

    assert response.status_code == 409
    assert response.json()["code"] == "CONFLICT"


@pytest.mark.asyncio
async def test_post_project_videos_rejects_deleting_project(
    app_context: AppContext,
    api_client: AsyncClient,
) -> None:
    requester_user_id = uuid4()
    project_id = uuid4()
    async with app_context.session_factory() as session:
        session.add(
            Project(
                id=project_id,
                user_id=requester_user_id,
                title="Deleting project",
                lifecycle_state="DELETING",
            )
        )
        await session.commit()

    token = create_token(app_context.settings.jwt_secret_key, str(requester_user_id))
    response = await api_client.post(
        f"/api/v1/projects/{project_id}/videos",
        headers=auth_headers(token),
        json={
            "title": "Blocked upload",
            "category": "GENERAL",
            "input_type": "LOCAL_FILE",
            "extension": ".mp4",
        },
    )

    assert response.status_code == 409
    assert response.json()["code"] == "CONFLICT"


@pytest.mark.asyncio
async def test_batch_keeps_video_order_and_unique_queue_receipts(app_context, api_client):
    user_id = uuid4()
    headers = auth_headers(create_token(app_context.settings.jwt_secret_key, str(user_id)))
    videos = [
        {"title": f"External {i}", "category": "IT", "input_type": "EXTERNAL_URL",
         "source_url": f"https://youtu.be/video-{i}"}
        for i in range(3)
    ]
    response = await api_client.post("/api/v1/videos/batch", headers=headers, json={"videos": videos})
    assert response.status_code == 202
    receipts = response.json()["videos"]
    messages = app_context.app.state.container.broker_client.published_messages
    assert len(messages) == len(receipts) == 3
    assert len({receipt["trace_id"] for receipt in receipts}) == 3
    async with app_context.session_factory() as session:
        repo = VideoRepository(session)
        for i, (message, receipt) in enumerate(zip(messages, receipts, strict=True)):
            assert message["video_ids"] == [receipt["video_id"]]
            assert message["trace_id"] == receipt["trace_id"]
            stored = await repo.get_by_id_for_user(UUID(receipt["video_id"]), user_id)
            assert stored.title == videos[i]["title"]


@pytest.mark.asyncio
async def test_batch_rejects_invalid_or_oversized_input_without_publishing(app_context, api_client):
    headers = auth_headers(create_token(app_context.settings.jwt_secret_key, str(uuid4())))
    item = {"title": "test", "category": "IT", "input_type": "EXTERNAL_URL",
            "source_url": "https://youtu.be/example"}
    for videos in [
        [], [item, {**item, "source_url": "https://example.com"}],
        [item, {**item, "title": "invalid\x00title"}], [item] * 257,
    ]:
        response = await api_client.post("/api/v1/videos/batch", headers=headers, json={"videos": videos})
        assert response.status_code == 400
    assert not app_context.app.state.container.broker_client.published_messages


@pytest.mark.asyncio
async def test_batch_applies_project_admission_to_every_item(app_context, api_client):
    user_id = uuid4()
    project_id = uuid4()
    async with app_context.session_factory.begin() as session:
        session.add(Project(id=project_id, user_id=user_id, title="Busy", search_serving_state="ROLLBACK_EXCLUDED"))
    trace_id = str(uuid4())
    headers = {**auth_headers(create_token(app_context.settings.jwt_secret_key, str(user_id))),
               "X-Trace-Id": trace_id}
    item = {"title": "test", "category": "IT", "input_type": "EXTERNAL_URL",
            "source_url": "https://youtu.be/example"}
    response = await api_client.post(
        "/api/v1/videos/batch", headers=headers, json={"videos": [item, item], "project_id": str(project_id)},
    )
    assert response.status_code == 409
    assert response.headers["X-Trace-Id"] == trace_id
    assert not app_context.app.state.container.broker_client.published_messages
    async with app_context.session_factory() as session:
        assert not (await VideoRepository(session).list_for_user(user_id)).items
