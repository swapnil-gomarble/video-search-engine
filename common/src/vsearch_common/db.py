"""Mongo clients, collection names and index definitions (README section 3).

Run `uv run python -m vsearch_common.setup_db` once to create indexes and seed tags.
"""

from functools import lru_cache

from pymongo import ASCENDING, AsyncMongoClient, IndexModel, MongoClient
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.database import Database

from .config import get_settings

VIDEOS = "videos"
SEGMENTS = "segments"
TAGS = "tags"

VECTOR_INDEX = "segments_vector"
TEXT_INDEX = "segments_text"

APP_NAME = "video-search"


@lru_cache
def get_client() -> MongoClient:
    return MongoClient(get_settings().mongo_uri, appname=APP_NAME, tz_aware=True)


def get_db() -> Database:
    return get_client()[get_settings().video_db]


@lru_cache
def get_async_client() -> AsyncMongoClient:
    return AsyncMongoClient(get_settings().mongo_uri, appname=APP_NAME, tz_aware=True)


def get_async_db() -> AsyncDatabase:
    return get_async_client()[get_settings().video_db]


REGULAR_INDEXES: dict[str, list[IndexModel]] = {
    VIDEOS: [
        IndexModel([("status", ASCENDING), ("updatedAt", ASCENDING)]),
        IndexModel([("s3Key", ASCENDING)], unique=True),
    ],
    SEGMENTS: [
        # Unique so re-running a job upserts instead of duplicating.
        IndexModel([("videoId", ASCENDING), ("start", ASCENDING)], unique=True),
        IndexModel([("tagIds", ASCENDING)]),
        IndexModel([("pipelineVersion", ASCENDING)]),
    ],
    TAGS: [
        IndexModel([("facet", ASCENDING), ("name", ASCENDING)], unique=True),
        IndexModel([("facet", ASCENDING), ("aliases", ASCENDING)]),
    ],
}


def vector_index_definition(dim: int) -> dict:
    return {
        "fields": [
            {"type": "vector", "path": "embedding", "numDimensions": dim, "similarity": "cosine"},
            {"type": "filter", "path": "tagIds"},
            {"type": "filter", "path": "videoId"},
        ]
    }


TEXT_INDEX_DEFINITION: dict = {
    "mappings": {
        "dynamic": False,
        "fields": {
            "caption": {"type": "string", "analyzer": "lucene.english"},
            "transcript": {"type": "string", "analyzer": "lucene.english"},
            "tagIds": {"type": "objectId"},
            "videoId": {"type": "objectId"},
        },
    }
}
