import pytest
from pydantic import ValidationError

from src.config.settings import Settings, get_settings


REQUIRED_ENV = {
    "BROKER_TYPE": "pgmq",
    "DATABASE_URL": "postgresql+asyncpg://postgres:postgres@localhost:5432/app",
    "GCP_PROJECT_ID": "biblio-dev",
    "GCS_VIDEO_BUCKET_NAME": "bucket-name",
    "EMBEDDING_API_URL": "https://localhost:8002/embed",
}


def _set_env(monkeypatch: pytest.MonkeyPatch, extra: dict[str, str] | None = None) -> None:
    for key, value in REQUIRED_ENV.items():
        monkeypatch.setenv(key, value)

    if extra:
        for key, value in extra.items():
            monkeypatch.setenv(key, value)


def test_settings_requires_mandatory_environment_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in REQUIRED_ENV:
        monkeypatch.delenv(key, raising=False)

    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_settings_loads_defaults_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_env(monkeypatch)
    get_settings.cache_clear()

    settings = Settings(_env_file=None)

    assert settings.broker_type == "pgmq"
    assert settings.normalization_signed_url_ttl_sec == 8100
    assert settings.stale_processing_reclaim_sec == 1500
    assert settings.stage_max_delivery_attempts == 3
    assert settings.stage_max_interrupted_handoffs == 3
    assert settings.chunk_overlap_sentences == 1
    assert settings.stt_location == "us"
    assert settings.vision_location == "global"
    assert settings.vision_model == "gemini-3.1-flash-lite"
    assert settings.vision_timeout_sec == 15
    assert settings.poll_interval_sec == pytest.approx(0.1)
    assert settings.worker_db_budget == 32
    assert settings.worker_pool_size == 3
    assert settings.worker_owner_tcp_keepalives_idle_sec == 15
    assert settings.worker_owner_tcp_keepalives_interval_sec == 5
    assert settings.worker_owner_tcp_keepalives_count == 3
    assert settings.queue_sample_interval_sec == pytest.approx(0.0)
    assert settings.worker_process_sample_interval_sec == pytest.approx(0.0)
    assert settings.stt_recognizer == ""
    assert settings.stt_model_version == ""
    assert settings.embedding_model_version == ""
    assert settings.embedding_timeout_sec == 30
    assert settings.embedding_batch_size == 16
    assert settings.chunk_max_tokens == 300
    assert settings.download_timeout_sec == 600
    assert settings.max_audio_duration_sec == 3600
    assert settings.audio_part_duration_sec == 900
    assert settings.audio_part_overlap_sec == 5
    assert settings.stt_part_concurrency == 8
    assert settings.normalization_concurrency == 1
    assert settings.enrichment_concurrency == 4
    assert settings.embedding_concurrency == 1
    assert settings.frame_candidate_interval_sec == 60
    assert settings.frame_candidate_max_width == 1280
    assert settings.frame_extraction_concurrency == 2
    assert settings.audio_processing_timeout_sec == 120
    assert settings.youtube_max_duration_sec == 3600
    assert settings.youtube_max_filesize_bytes == 500 * 1024 * 1024
    assert settings.youtube_max_height == 720
    assert settings.pipeline_version == "work-unit-v1"


def test_settings_reads_stage_policy_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_env(
        monkeypatch,
        {
            "NORMALIZATION_SIGNED_URL_TTL_SEC": "9000",
            "STAGE_MAX_DELIVERY_ATTEMPTS": "4",
            "STAGE_MAX_INTERRUPTED_HANDOFFS": "2",
            "NORMALIZATION_CONCURRENCY": "2",
            "ENRICHMENT_CONCURRENCY": "3",
            "EMBEDDING_CONCURRENCY": "2",
            "FRAME_CANDIDATE_INTERVAL_SEC": "45",
            "FRAME_CANDIDATE_MAX_WIDTH": "960",
            "FRAME_EXTRACTION_CONCURRENCY": "3",
        },
    )

    settings = Settings(_env_file=None)

    assert settings.normalization_signed_url_ttl_sec == 9000
    assert settings.stage_max_delivery_attempts == 4
    assert settings.stage_max_interrupted_handoffs == 2
    assert settings.normalization_concurrency == 2
    assert settings.enrichment_concurrency == 3
    assert settings.embedding_concurrency == 2
    assert settings.frame_candidate_interval_sec == 45
    assert settings.frame_candidate_max_width == 960
    assert settings.frame_extraction_concurrency == 3


def test_settings_reads_performance_sampler_intervals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_env(
        monkeypatch,
        {
            "QUEUE_SAMPLE_INTERVAL_SEC": "5",
            "WORKER_PROCESS_SAMPLE_INTERVAL_SEC": "1",
        },
    )

    settings = Settings(_env_file=None)

    assert settings.queue_sample_interval_sec == pytest.approx(5.0)
    assert settings.worker_process_sample_interval_sec == pytest.approx(1.0)


def test_settings_reads_independent_ai_locations(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_env(monkeypatch, {
        "STT_LOCATION": "eu",
        "VISION_LOCATION": "europe-west4",
    })

    settings = Settings(_env_file=None)

    assert settings.stt_location == "eu"
    assert settings.vision_location == "europe-west4"


def test_settings_reads_vision_max_output_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_env(monkeypatch, {"VISION_MAX_OUTPUT_TOKENS": "2048"})

    settings = Settings(_env_file=None)

    assert settings.vision_max_output_tokens == 2048


def test_settings_reads_long_audio_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_env(monkeypatch, {
        "MAX_AUDIO_DURATION_SEC": "3500",
        "AUDIO_PART_DURATION_SEC": "800",
        "AUDIO_PART_OVERLAP_SEC": "4",
        "STT_PART_CONCURRENCY": "2",
        "AUDIO_PROCESSING_TIMEOUT_SEC": "300",
        "YOUTUBE_MAX_DURATION_SEC": "3500",
    })

    settings = Settings(_env_file=None)

    assert settings.max_audio_duration_sec == 3500
    assert settings.audio_part_duration_sec == 800
    assert settings.audio_part_overlap_sec == 4
    assert settings.stt_part_concurrency == 2
    assert settings.audio_processing_timeout_sec == 300
    assert settings.youtube_max_duration_sec == 3500


@pytest.mark.parametrize(
    "overrides",
    [
        {"AUDIO_PART_DURATION_SEC": "5", "AUDIO_PART_OVERLAP_SEC": "5"},
        {"AUDIO_PART_DURATION_SEC": "1196", "AUDIO_PART_OVERLAP_SEC": "5"},
    ],
)
def test_settings_rejects_unsafe_long_audio_combinations(
    monkeypatch: pytest.MonkeyPatch,
    overrides: dict[str, str],
) -> None:
    _set_env(monkeypatch, overrides)

    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_settings_reads_stt_batch_timeouts(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_env(monkeypatch, {
        "STT_SUBMIT_TIMEOUT_SEC": "30",
        "STT_OPERATION_TIMEOUT_SEC": "900",
    })

    settings = Settings(_env_file=None)

    assert settings.stt_submit_timeout_sec == 30
    assert settings.stt_operation_timeout_sec == 900


def test_settings_stt_batch_timeouts_have_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_env(monkeypatch)

    settings = Settings(_env_file=None)

    assert settings.stt_submit_timeout_sec == 30
    assert settings.stt_operation_timeout_sec == 900


@pytest.mark.parametrize(
    ("queues", "omitted"),
    [
        (["EMBED_BATCH"], ["GCP_PROJECT_ID", "GCS_VIDEO_BUCKET_NAME"]),
        (["TRANSCRIBE_PART", "ASSEMBLE_CHUNKS"], ["EMBEDDING_API_URL"]),
    ],
)
def test_role_requires_only_its_own_endpoints(monkeypatch, queues, omitted):
    _set_env(monkeypatch)
    for name in omitted:
        monkeypatch.delenv(name)
    assert Settings(_env_file=None, WORKER_QUEUES=queues).worker_queues == queues
    with pytest.raises(ValidationError, match=omitted[0]):
        Settings(_env_file=None)


def test_owner_login_must_share_the_orm_database(monkeypatch):
    _set_env(monkeypatch)
    other_user = REQUIRED_ENV["DATABASE_URL"].replace("postgres:postgres@", "owner:testing@")
    settings = Settings(_env_file=None, WORKER_OWNER_DATABASE_URL=other_user)
    assert settings.worker_owner_database_url == other_user
    assert "owner:testing" not in repr(settings)
    with pytest.raises(ValidationError, match="same PostgreSQL database"):
        Settings(_env_file=None, WORKER_OWNER_DATABASE_URL=other_user.replace("/app", "/other"))


def test_settings_reads_and_validates_owner_tcp_keepalives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_env(
        monkeypatch,
        {
            "WORKER_OWNER_TCP_KEEPALIVES_IDLE_SEC": "25",
            "WORKER_OWNER_TCP_KEEPALIVES_INTERVAL_SEC": "8",
            "WORKER_OWNER_TCP_KEEPALIVES_COUNT": "4",
        },
    )

    settings = Settings(_env_file=None)

    assert settings.worker_owner_tcp_keepalives_idle_sec == 25
    assert settings.worker_owner_tcp_keepalives_interval_sec == 8
    assert settings.worker_owner_tcp_keepalives_count == 4

    for env_name in (
        "WORKER_OWNER_TCP_KEEPALIVES_IDLE_SEC",
        "WORKER_OWNER_TCP_KEEPALIVES_INTERVAL_SEC",
        "WORKER_OWNER_TCP_KEEPALIVES_COUNT",
    ):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, **{env_name: 0})
