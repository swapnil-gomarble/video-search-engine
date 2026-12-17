"""API-only settings (shared settings live in vsearch_common.config)."""

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict
from vsearch_common.config import REPO_ROOT

MiB = 1024 * 1024
GiB = 1024 * MiB


class ApiSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=REPO_ROOT / ".env", env_file_encoding="utf-8", extra="ignore"
    )

    cors_origins: list[str] = Field(default=["http://localhost:3000"], alias="API_CORS_ORIGINS")
    # Prepended to every S3 key the API creates (integration tests use "test/api/").
    s3_key_prefix: str = Field(default="", alias="API_S3_KEY_PREFIX")
    part_size: int = Field(default=16 * MiB, alias="API_UPLOAD_PART_SIZE")
    max_upload_bytes: int = Field(default=50 * GiB, alias="API_MAX_UPLOAD_BYTES")
    presign_ttl_sec: int = Field(default=3600, alias="API_PRESIGN_TTL_SEC")
    # How long the in-memory tag registry may be stale before it is reloaded
    # (the worker adds discovered tags and aliases while the API runs).
    tag_registry_ttl_sec: float = Field(default=30.0, alias="API_TAG_REGISTRY_TTL_SEC")


@lru_cache
def get_api_settings() -> ApiSettings:
    return ApiSettings()
