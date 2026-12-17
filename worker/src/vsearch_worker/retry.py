"""Exponential backoff for transient Vertex AI failures (429, 5xx, network timeouts)."""

import logging
import random
import time
from collections.abc import Callable
from typing import TypeVar

from google.genai import errors

T = TypeVar("T")
log = logging.getLogger(__name__)

RETRYABLE_CODES = {408, 429, 500, 502, 503, 504}


def is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, errors.APIError):
        return exc.code in RETRYABLE_CODES
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    # google-genai's HTTP layer (httpx2/httpcore) is an internal dependency: match its
    # transport/timeout errors by module and name rather than importing it.
    mod, name = type(exc).__module__, type(exc).__name__
    return mod.startswith(("httpx", "httpcore")) and (
        "Timeout" in name or "Connect" in name or "Network" in name or "Protocol" in name
    )


def with_retry[T](
    fn: Callable[[], T],
    what: str,
    attempts: int = 6,
    base: float = 2.0,
    retry_on: tuple[type[BaseException], ...] = (),
) -> T:
    """Call fn, retrying transient API errors and any exception type in `retry_on`."""
    for i in range(1, attempts + 1):
        try:
            return fn()
        except Exception as exc:
            if i == attempts or not (is_retryable(exc) or isinstance(exc, retry_on)):
                raise
            delay = min(60.0, base * 2 ** (i - 1)) * (0.5 + random.random())
            log.warning("%s failed (%s), retry %d/%d in %.1fs", what, exc, i, attempts - 1, delay)
            time.sleep(delay)
    raise AssertionError("unreachable")
