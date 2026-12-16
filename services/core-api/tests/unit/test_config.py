from typing import Generator

import pytest
from pydantic import ValidationError

from src.core.config import Settings, get_settings
from src.main import create_app
from tests.support import TEST_JWT_SIGNING_KEY

REQUIRED_ENV_VARS = (
    "GCP_PROJECT_ID",
    "GCS_VIDEO_BUCKET_NAME",
    "JWT_SECRET_KEY",
    "DATABASE_URL",
)


@pytest.fixture(autouse=True)
def reset_settings_cache(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> Generator[None, None, None]:
    monkeypatch.chdir(tmp_path)
    get_settings.cache_clear()

    for env_var in (*REQUIRED_ENV_VARS, "BROKER_TYPE", "DB_IDLE_SESSION_TIMEOUT_SEC"):
        monkeypatch.delenv(env_var, raising=False)

    yield

    get_settings.cache_clear()


def test_settings_require_mandatory_environment_variables() -> None:
    with pytest.raises(ValidationError):
        Settings()


def test_settings_load_values_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GCP_PROJECT_ID", "project-id")
    monkeypatch.setenv("GCS_VIDEO_BUCKET_NAME", "video-bucket")
    monkeypatch.setenv("JWT_SECRET_KEY", TEST_JWT_SIGNING_KEY)
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://user:pass@localhost:5432/app")

    settings = get_settings()

    assert settings.gcp_project_id == "project-id"
    assert settings.gcs_video_bucket_name == "video-bucket"
    assert settings.jwt_secret_key == TEST_JWT_SIGNING_KEY
    assert settings.database_url == "postgresql+asyncpg://user:pass@localhost:5432/app"
    assert settings.broker_type == "pgmq"
    assert settings.db_idle_session_timeout_sec is None
    assert settings.feedback_rollback_queue_name == "feedback.rollback.high"


def test_db_idle_session_timeout_reads_override_and_rejects_non_positive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GCP_PROJECT_ID", "project-id")
    monkeypatch.setenv("GCS_VIDEO_BUCKET_NAME", "video-bucket")
    monkeypatch.setenv("JWT_SECRET_KEY", TEST_JWT_SIGNING_KEY)
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://user:pass@localhost:5432/app")
    monkeypatch.setenv("DB_IDLE_SESSION_TIMEOUT_SEC", "45")

    settings = get_settings()

    assert settings.db_idle_session_timeout_sec == pytest.approx(45.0)

    monkeypatch.setenv("DB_IDLE_SESSION_TIMEOUT_SEC", "0")
    get_settings.cache_clear()
    with pytest.raises(ValidationError):
        get_settings()


def test_feedback_rollback_queue_name_reads_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GCP_PROJECT_ID", "project-id")
    monkeypatch.setenv("GCS_VIDEO_BUCKET_NAME", "video-bucket")
    monkeypatch.setenv("JWT_SECRET_KEY", TEST_JWT_SIGNING_KEY)
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://user:pass@localhost:5432/app")
    monkeypatch.setenv("FEEDBACK_ROLLBACK_QUEUE_NAME", "feedback.rollback.custom")

    settings = get_settings()

    assert settings.feedback_rollback_queue_name == "feedback.rollback.custom"


def test_create_app_fails_without_required_settings() -> None:
    with pytest.raises(ValidationError):
        create_app()


def test_create_app_boots_with_valid_settings() -> None:
    settings = Settings(
        gcp_project_id="project-id",
        gcs_video_bucket_name="video-bucket",
        jwt_secret_key=TEST_JWT_SIGNING_KEY,
        database_url="postgresql+asyncpg://user:pass@localhost:5432/app",
        broker_type="inmemory",
    )

    app = create_app(settings)
    registered_paths = {route.path for route in app.router.routes}

    assert app.title == "Biblio Core API"
    assert app.state.container.settings == settings
    assert "/health" in registered_paths
    assert "/api/v1/projects/{project_id}/videos" in registered_paths
