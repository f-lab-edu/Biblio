import os
from typing import AsyncGenerator, Generator

import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from docker.errors import DockerException
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from testcontainers.postgres import PostgresContainer

from src.core.config import Settings
from src.infra.feedback_delivery import InMemoryFeedbackEventDeliveryClient
from src.infra.inmemory_broker import InMemoryBrokerClient
from src.infra.inmemory_storage import InMemoryStorageClient
from src.main import create_app
from tests.db_safety import ensure_url_is_empty
from tests.support import AppContext, SessionFactory, TEST_JWT_SIGNING_KEY


def to_asyncpg_url(connection_url: str) -> str:
    if connection_url.startswith("postgresql+psycopg2://"):
        return connection_url.replace("postgresql+psycopg2://", "postgresql+asyncpg://", 1)
    if connection_url.startswith("postgresql://"):
        return connection_url.replace("postgresql://", "postgresql+asyncpg://", 1)
    return connection_url


@pytest.fixture(scope="session")
def postgres_url() -> Generator[str, None, None]:
    dedicated_url = os.environ.get("CORE_TEST_POSTGRES_URL")
    if dedicated_url:
        if not (make_url(dedicated_url).database or "").endswith("_test"):
            raise ValueError("CORE_TEST_POSTGRES_URL must point to a disposable *_test database")
        yield to_asyncpg_url(dedicated_url)
        return
    try:
        container = PostgresContainer("pgvector/pgvector:pg16")
        container.start()
    except DockerException as exc:
        pytest.skip(f"Docker is required for integration-style tests: {exc}")

    try:
        yield to_asyncpg_url(container.get_connection_url())
    finally:
        container.stop()


@pytest.fixture(scope="session")
def migrated_database(postgres_url: str) -> Generator[None, None, None]:
    # 아래 downgrade와 TRUNCATE가 기존 데이터를 지우지 않도록 사용자 테이블이 있으면 먼저 중단한다.
    ensure_url_is_empty(postgres_url)
    previous_database_url = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = postgres_url

    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", postgres_url)
    command.upgrade(config, "head")

    try:
        yield
    finally:
        command.downgrade(config, "base")
        if previous_database_url is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = previous_database_url


@pytest_asyncio.fixture
async def session_factory(
    postgres_url: str,
    migrated_database: None,
) -> AsyncGenerator[SessionFactory, None]:
    engine = create_async_engine(postgres_url, future=True)

    async with engine.begin() as connection:
        await connection.execute(
            text(
                """
                TRUNCATE TABLE
                    model_snapshot,
                    model_release,
                    ml_pipeline_run,
                    model_evaluation,
                    search_response_snapshot,
                    vector_index_entry,
                    chunk,
                    transcript_segment,
                    asset,
                    video,
                    project,
                    app_user
                CASCADE
                """
            )
        )

    factory: SessionFactory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield factory
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def app_context(
    postgres_url: str,
    session_factory: SessionFactory,
) -> AsyncGenerator[AppContext, None]:
    settings = Settings(
        gcp_project_id="project-id",
        gcs_video_bucket_name="video-bucket",
        jwt_secret_key=TEST_JWT_SIGNING_KEY,
        database_url=postgres_url,
        broker_type="inmemory",
    )
    app = create_app(settings)
    app.state.container.db_session_factory = session_factory
    app.state.container.storage_client = InMemoryStorageClient()
    app.state.container.broker_client = InMemoryBrokerClient()
    app.state.container.feedback_delivery_client = InMemoryFeedbackEventDeliveryClient()

    yield AppContext(app=app, settings=settings, session_factory=session_factory)


@pytest_asyncio.fixture
async def api_client(app_context: AppContext) -> AsyncGenerator[AsyncClient, None]:
    async with AsyncClient(
        transport=ASGITransport(app=app_context.app),
        base_url="https://testserver",
    ) as client:
        yield client
