"""Redis list queue contract between the API (producer) and the worker (consumer).

The local Redis is shared with other apps, so every key carries REDIS_PREFIX.
Producer: LPUSH {prefix}jobs. Consumer: BRPOP {prefix}jobs. Jobs that exhaust their
attempts go to {prefix}jobs:failed.
"""

import json
from functools import lru_cache

import redis

from .config import get_settings
from .models import Job

BLOCKING_POP_MAX_SEC = 30


def jobs_key() -> str:
    return f"{get_settings().redis_prefix}jobs"


def failed_key() -> str:
    return f"{get_settings().redis_prefix}jobs:failed"


@lru_cache
def get_redis() -> redis.Redis:
    # The socket read timeout must exceed any BRPOP wait, or an idle blocking pop raises
    # TimeoutError instead of returning None.
    return redis.Redis.from_url(
        get_settings().redis_url,
        decode_responses=True,
        socket_timeout=BLOCKING_POP_MAX_SEC + 10,
        socket_connect_timeout=5,
        health_check_interval=30,
    )


def enqueue(job: Job, r: redis.Redis | None = None) -> None:
    (r or get_redis()).lpush(jobs_key(), job.model_dump_json(by_alias=True))


def dequeue(timeout_sec: int = 5, r: redis.Redis | None = None) -> Job | None:
    """Block up to timeout_sec (capped at BLOCKING_POP_MAX_SEC) for the next job; None on
    timeout."""
    timeout_sec = min(timeout_sec, BLOCKING_POP_MAX_SEC)
    item = (r or get_redis()).brpop([jobs_key()], timeout=timeout_sec)
    if item is None:
        return None
    _, payload = item
    return Job.model_validate_json(payload)


def dead_letter(job: Job, error: str, r: redis.Redis | None = None) -> None:
    body = job.model_dump(by_alias=True) | {"error": error[:2000]}
    (r or get_redis()).lpush(failed_key(), json.dumps(body))
