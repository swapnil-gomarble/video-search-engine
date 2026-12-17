"""Settings shared by the API and the worker, loaded from the repo-root .env."""

from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[3]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=REPO_ROOT / ".env", env_file_encoding="utf-8", extra="ignore"
    )

    # MongoDB Atlas. DEV_DB (<shared-dev-db>) is a shared DB and is deliberately not used.
    mongo_uri: str = Field(alias="DEV_RW_URL")
    video_db: str = Field(default="video_search", alias="VIDEO_DB")

    # AWS
    aws_region: str = Field(default="ap-south-1", alias="AWS_REGION")
    aws_profile: str | None = Field(default=None, alias="AWS_PROFILE")
    s3_bucket: str = Field(alias="S3_BUCKET")

    # Vertex AI / Gemini
    gcp_project: str = Field(alias="GCP_PROJECT")
    caption_location: str = Field(default="asia-south1", alias="GEMINI_CAPTION_LOCATION")
    embed_location: str = Field(default="global", alias="GEMINI_EMBED_LOCATION")
    caption_model: str = Field(default="gemini-3.5-flash", alias="GEMINI_CAPTION_MODEL")
    embed_model: str = Field(default="gemini-embedding-2", alias="GEMINI_EMBED_MODEL")
    embed_dim: int = Field(default=1536, alias="EMBED_DIM")

    # Redis (shared local instance: every key is prefixed)
    redis_url: str = Field(default="redis://localhost:6379/0", alias="REDIS_URL")
    redis_prefix: str = Field(default="vsearch:", alias="REDIS_PREFIX")

    # Pipeline tuning
    window_sec: float = Field(default=15.0, alias="WINDOW_SEC")
    stride_sec: float = Field(default=10.0, alias="STRIDE_SEC")  # 15s windows, 5s overlap
    frame_every_sec: float = Field(default=2.0, alias="FRAME_EVERY_SEC")
    frame_max_side: int = Field(default=512, alias="FRAME_MAX_SIDE")
    max_job_attempts: int = Field(default=3, alias="MAX_JOB_ATTEMPTS")

    # Tag registry: cosine similarity needed to treat a new raw tag as an alias of an
    # existing canonical tag. Measured on gemini-embedding-2: scrub~scrubbing 0.95,
    # cleaning~scrubbing 0.85, washing~scrubbing 0.83, so 0.92 keeps those distinct.
    tag_alias_threshold: float = Field(default=0.92, alias="TAG_ALIAS_THRESHOLD")

    # Bump whenever prompts, models or windowing change, so old segments can be found.
    pipeline_version: str = Field(default="v1", alias="PIPELINE_VERSION")


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
