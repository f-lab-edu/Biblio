from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

LLMProvider = Literal["gemini", "claude", "mock"]
LLMEffort = Literal["low", "medium", "high", "xhigh", "max"]
CookieSameSite = Literal["lax", "strict", "none"]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
        populate_by_name=True,
    )

    app_name: str = "Biblio Search Service"
    api_v1_prefix: str = "/api/v1"

    # Required
    jwt_secret_key: str = Field(alias="JWT_SECRET_KEY", min_length=1)
    auth_cookie_name: str = Field(
        default="biblio_access_token",
        alias="AUTH_COOKIE_NAME",
        min_length=1,
    )
    csrf_cookie_name: str = Field(
        default="biblio_csrf_token",
        alias="CSRF_COOKIE_NAME",
        min_length=1,
    )
    auth_cookie_secure: bool = Field(default=False, alias="AUTH_COOKIE_SECURE")
    auth_cookie_samesite: CookieSameSite = Field(default="lax", alias="AUTH_COOKIE_SAMESITE")
    database_url: str = Field(alias="DATABASE_URL", min_length=1)
    embedding_api_url: str = Field(alias="EMBEDDING_API_URL", min_length=1)

    # GCP / Vertex AI (aligned with Pipeline Worker naming)
    gcp_project_id: str = Field(default="", alias="GCP_PROJECT_ID")
    gcp_location: str = Field(default="us-central1", alias="GCP_LOCATION")

    # LLM provider
    llm_provider: LLMProvider = Field(default="gemini", alias="LLM_PROVIDER")
    gemini_model_name: str = Field(default="", alias="GEMINI_MODEL_NAME")
    # Claude: 키를 비워 두면 SDK 기본 방식(ANTHROPIC_API_KEY 환경변수, ant auth login 프로필)으로 인증한다
    claude_model_name: str = Field(default="", alias="CLAUDE_MODEL_NAME")
    anthropic_api_key: SecretStr | None = Field(default=None, alias="ANTHROPIC_API_KEY")
    # Claude 전용. 답변 생성은 깊은 추론이 필요 없어 기본값을 low로 둔다
    llm_effort: LLMEffort = Field(default="low", alias="LLM_EFFORT")
    llm_temperature: float = Field(
        default=0.2,
        alias="LLM_TEMPERATURE",
        ge=0.0,
        le=2.0,
    )
    llm_max_output_tokens: int = Field(
        default=512,
        alias="LLM_MAX_OUTPUT_TOKENS",
        ge=1,
    )

    # Search tuning
    search_top_k: int = Field(default=20, alias="SEARCH_TOP_K")
    final_top_k: int = Field(default=5, alias="FINAL_TOP_K")
    rrf_k: int = Field(default=60, alias="RRF_K")
    search_snapshot_ttl_hours: int = Field(
        default=168,
        alias="SEARCH_SNAPSHOT_TTL_HOURS",
        ge=1,
    )
    # Timeout & retry
    embedding_timeout_sec: int = Field(default=15, alias="EMBEDDING_TIMEOUT_SEC")
    embedding_max_retries: int = Field(default=1, alias="EMBEDDING_MAX_RETRIES")
    llm_timeout_sec: int = Field(default=3, alias="LLM_TIMEOUT_SEC")
    llm_max_retries: int = Field(default=1, alias="LLM_MAX_RETRIES")


@lru_cache
def get_settings() -> Settings:
    return Settings()
