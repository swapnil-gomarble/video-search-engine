"""Tag registry: maps raw tag strings to canonical tags (README D8).

Order of matching for a raw tag within a facet:
  1. exact canonical name (after normalisation)
  2. a known alias
  3. nearest canonical tag by embedding, if cosine >= TAG_ALIAS_THRESHOLD
     (the raw string is then saved as a new alias)
  4. otherwise a new tag with status `discovered`

The worker uses `resolve` (creates tags). The API uses `lookup` / `nearest` (read-only).
"""

import re
import threading
from collections.abc import Callable, Iterable

import numpy as np
from bson import ObjectId
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from .config import get_settings
from .db import TAGS
from .models import Facet, Tag, TagStatus

_PUNCT = re.compile(r"[^a-z0-9 ]+")
_SPACE = re.compile(r"\s+")

EmbedFn = Callable[[list[str]], np.ndarray]


def normalize_tag(raw: str) -> str:
    s = raw.lower().replace("_", " ").replace("-", " ").replace("/", " ")
    s = _PUNCT.sub("", s)
    return _SPACE.sub(" ", s).strip()


def tag_embed_text(facet: Facet | str, name: str) -> str:
    return f"{Facet(facet).value}: {name}"


def best_match(vec: np.ndarray, matrix: np.ndarray) -> tuple[int, float] | None:
    """Index and cosine of the closest row (rows and vec are unit length)."""
    if matrix.shape[0] == 0:
        return None
    sims = matrix @ vec
    i = int(np.argmax(sims))
    return i, float(sims[i])


class TagRegistry:
    """In-memory view of the `tags` collection, kept in sync on writes."""

    def __init__(self, db: Database, embed_fn: EmbedFn, threshold: float | None = None):
        self.db = db
        self.embed_fn = embed_fn
        self.threshold = get_settings().tag_alias_threshold if threshold is None else threshold
        self._lock = threading.Lock()
        self._tags: dict[Facet, list[Tag]] = {f: [] for f in Facet}
        self._matrix: dict[Facet, np.ndarray] = {}
        self.reload()

    # ---- loading -------------------------------------------------------------------
    def reload(self) -> None:
        with self._lock:
            self._tags = {f: [] for f in Facet}
            for doc in self.db[TAGS].find({}):
                tag = Tag.model_validate(doc)
                self._tags[tag.facet].append(tag)
            for f in Facet:
                self._rebuild(f)

    def _rebuild(self, facet: Facet) -> None:
        tags = self._tags[facet]
        dim = get_settings().embed_dim
        self._matrix[facet] = (
            np.asarray([t.embedding for t in tags], dtype=np.float32)
            if tags
            else np.zeros((0, dim), dtype=np.float32)
        )

    # ---- read-only (API) -------------------------------------------------------------
    def all(self, facet: Facet | None = None) -> list[Tag]:
        facets = [facet] if facet else list(Facet)
        return [t for f in facets for t in self._tags[f]]

    def by_id(self, tag_id: ObjectId) -> Tag | None:
        return next((t for f in Facet for t in self._tags[f] if t.id == tag_id), None)

    def lookup(self, facet: Facet, raw: str) -> Tag | None:
        """Exact name or alias match only."""
        name = normalize_tag(raw)
        for t in self._tags[facet]:
            if t.name == name or name in t.aliases:
                return t
        return None

    def nearest(self, facet: Facet, raw: str, min_sim: float) -> list[tuple[Tag, float]]:
        """Tags in `facet` whose similarity to `raw` is >= min_sim, best first."""
        exact = self.lookup(facet, raw)
        if exact:
            return [(exact, 1.0)]
        if self._matrix[facet].shape[0] == 0:
            return []
        vec = self.embed_fn([tag_embed_text(facet, normalize_tag(raw))])[0]
        sims = self._matrix[facet] @ vec
        order = np.argsort(-sims)
        return [(self._tags[facet][i], float(sims[i])) for i in order if sims[i] >= min_sim]

    # ---- writes (worker) -----------------------------------------------------------
    def resolve(self, facet: Facet, raws: Iterable[str]) -> list[Tag]:
        """Map raw tags to canonical tags, creating aliases/discovered tags as needed."""
        names = list(dict.fromkeys(n for n in (normalize_tag(r) for r in raws) if n))
        out: list[Tag] = []
        pending: list[str] = []
        with self._lock:
            for n in names:
                t = self.lookup(facet, n)
                (out.append(t) if t else pending.append(n))
        if pending:
            vecs = self.embed_fn([tag_embed_text(facet, n) for n in pending])
            with self._lock:
                for n, v in zip(pending, vecs, strict=True):
                    out.append(self._attach_or_create(facet, n, v))
        # de-duplicate (two raw tags can resolve to the same canonical tag)
        return list({t.id: t for t in out}.values())

    def _attach_or_create(self, facet: Facet, name: str, vec: np.ndarray) -> Tag:
        # Another raw tag in this batch may already have created it.
        existing = self.lookup(facet, name)
        if existing:
            return existing
        match = best_match(vec, self._matrix[facet])
        if match and match[1] >= self.threshold:
            tag = self._tags[facet][match[0]]
            self.db[TAGS].update_one({"_id": tag.id}, {"$addToSet": {"aliases": name}})
            tag.aliases.append(name)
            return tag
        tag = Tag(facet=facet, name=name, embedding=vec.tolist(), status=TagStatus.discovered)
        try:
            self.db[TAGS].insert_one(tag.model_dump(by_alias=True))
        except DuplicateKeyError:
            # Another worker created it concurrently; use theirs.
            tag = Tag.model_validate(self.db[TAGS].find_one({"facet": facet, "name": name}))
        self._tags[facet].append(tag)
        self._rebuild(facet)
        return tag
