"""Document shapes for the three collections (README section 3) and the queue job.

Mongo documents use camelCase field names; these models mirror them exactly so that
`model_dump(by_alias=True)` produces what is stored.
"""

from datetime import UTC, datetime
from enum import StrEnum

from bson import ObjectId
from pydantic import BaseModel, ConfigDict, Field


def utcnow() -> datetime:
    return datetime.now(UTC)


class Facet(StrEnum):
    environment = "environment"
    action = "action"
    object = "object"


FACETS: tuple[Facet, ...] = tuple(Facet)


class VideoStatus(StrEnum):
    uploading = "uploading"
    uploaded = "uploaded"
    processing = "processing"
    ready = "ready"
    failed = "failed"


class TagStatus(StrEnum):
    seed = "seed"
    discovered = "discovered"


class _Doc(BaseModel):
    model_config = ConfigDict(populate_by_name=True, arbitrary_types_allowed=True)


class FacetTags(_Doc):
    environment: list[str] = Field(default_factory=list)
    action: list[str] = Field(default_factory=list)
    object: list[str] = Field(default_factory=list)


class TagSeconds(_Doc):
    tag_id: ObjectId = Field(alias="tagId")
    name: str
    seconds: float


class TagSummary(_Doc):
    environment: list[TagSeconds] = Field(default_factory=list)
    action: list[TagSeconds] = Field(default_factory=list)
    object: list[TagSeconds] = Field(default_factory=list)


class Video(_Doc):
    id: ObjectId = Field(default_factory=ObjectId, alias="_id")
    filename: str
    s3_key: str = Field(alias="s3Key")
    size_bytes: int | None = Field(default=None, alias="sizeBytes")
    content_type: str | None = Field(default=None, alias="contentType")
    duration_sec: float | None = Field(default=None, alias="durationSec")
    width: int | None = None
    height: int | None = None
    fps: float | None = None
    has_audio: bool | None = Field(default=None, alias="hasAudio")
    status: VideoStatus = VideoStatus.uploading
    error: str | None = None
    attempts: int = 0
    segment_count: int = Field(default=0, alias="segmentCount")
    pipeline_version: str | None = Field(default=None, alias="pipelineVersion")
    tag_summary: TagSummary = Field(default_factory=TagSummary, alias="tagSummary")
    created_at: datetime = Field(default_factory=utcnow, alias="createdAt")
    updated_at: datetime = Field(default_factory=utcnow, alias="updatedAt")


class Segment(_Doc):
    id: ObjectId = Field(default_factory=ObjectId, alias="_id")
    video_id: ObjectId = Field(alias="videoId")
    start: float
    end: float
    duration: float
    tags: FacetTags = Field(default_factory=FacetTags)  # canonical names
    tag_ids: list[ObjectId] = Field(default_factory=list, alias="tagIds")
    raw_tags: FacetTags = Field(default_factory=FacetTags, alias="rawTags")  # model output
    caption: str = ""
    transcript: str = ""
    has_speech: bool = Field(default=False, alias="hasSpeech")
    embedding: list[float] = Field(default_factory=list)
    thumb_key: str | None = Field(default=None, alias="thumbKey")
    pipeline_version: str = Field(alias="pipelineVersion")
    created_at: datetime = Field(default_factory=utcnow, alias="createdAt")


class Tag(_Doc):
    id: ObjectId = Field(default_factory=ObjectId, alias="_id")
    facet: Facet
    name: str  # normalised canonical name
    aliases: list[str] = Field(default_factory=list)  # normalised
    embedding: list[float] = Field(default_factory=list)
    status: TagStatus = TagStatus.discovered
    segment_seconds: float = Field(default=0.0, alias="segmentSeconds")
    video_count: int = Field(default=0, alias="videoCount")
    created_at: datetime = Field(default_factory=utcnow, alias="createdAt")


class Job(BaseModel):
    """Message on the Redis jobs list."""

    video_id: str = Field(alias="videoId")
    attempt: int = 1
    model_config = ConfigDict(populate_by_name=True)
