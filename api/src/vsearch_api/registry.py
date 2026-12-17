"""TagRegistry shared by requests, reloaded when older than API_TAG_REGISTRY_TTL_SEC
(the worker keeps adding discovered tags and aliases)."""

import asyncio
import time

from vsearch_common.db import get_db
from vsearch_common.gemini import embed_tags
from vsearch_common.tags import TagRegistry

from .settings import get_api_settings


class RegistryHolder:
    def __init__(self) -> None:
        self._registry: TagRegistry | None = None
        self._loaded_at = 0.0
        self._lock = asyncio.Lock()

    async def get(self) -> TagRegistry:
        ttl = get_api_settings().tag_registry_ttl_sec
        if self._registry is None or time.monotonic() - self._loaded_at > ttl:
            async with self._lock:
                if self._registry is None:
                    self._registry = await asyncio.to_thread(TagRegistry, get_db(), embed_tags)
                elif time.monotonic() - self._loaded_at > ttl:
                    await asyncio.to_thread(self._registry.reload)
                self._loaded_at = time.monotonic()
        return self._registry
