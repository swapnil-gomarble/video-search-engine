"""Search: query interpretation, matched-set retrieval, fusion, grouping and metrics.

README section 5. The pure helpers (filter building, RRF, scoring, grouping, metrics)
are separated from `run_search`, which talks to Mongo and Gemini.

Two kinds of tags
  * explicit filters (chips the user picked) are HARD: AND across facets, OR within a
    facet, all in the same segment.
  * tags Gemini extracts from the free text are SOFT: they never exclude a segment, they
    only boost the ranking of segments that carry them (a wrong guess such as
    "mixing" -> "stirring" must not hide the right video).

Matched set
  * no free text      -> every segment of a ready video passing the explicit filters
  * with free text    -> the above, further limited to segments whose vector score for
                         the full query is >= VECTOR_MIN_SCORE (at most VECTOR_LIMIT)
Metrics are computed over the whole matched set; ranking/pagination are by video.
"""

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any

from bson import ObjectId
from pymongo.asynchronous.database import AsyncDatabase
from vsearch_common.db import SEGMENTS, TEXT_INDEX, VECTOR_INDEX, VIDEOS
from vsearch_common.gemini import embed_query
from vsearch_common.intervals import covered_seconds
from vsearch_common.models import FACETS, Facet, VideoStatus
from vsearch_common.tags import TagRegistry

from .query_parser import ParsedQuery, parse_query

log = logging.getLogger(__name__)

# Similarity (SEMANTIC_SIMILARITY embeddings, raw cosine) needed to expand a tag name
# the registry does not know (e.g. "scrub") to an existing tag ("scrubbing").
# Measured: scrub~scrubbing 0.95, cleaning~scrubbing 0.85 -> 0.88 expands near-duplicate
# word forms only, never sibling actions.
TAG_EXPAND_MIN_SIM = 0.88
TAG_EXPAND_MAX = 3

# Atlas reports cosine vectorSearch scores as (1 + cos) / 2.
# Calibrated 2026-12-17 on gemini-embedding-2 (RETRIEVAL_QUERY vs RETRIEVAL_DOCUMENT,
# 1536 dims), 7 queries x 8 handwritten first-person captions: relevant pairs scored
# 0.74-0.87, unrelated 0.57-0.77 (one-word queries are the noisiest). 0.76 keeps every
# relevant multi-word pair and drops nearly all unrelated ones. Re-tune on the golden
# queries once real segments exist (real segment text also includes tags/transcript).
VECTOR_MIN_SCORE = 0.76
# Hours for free-text queries count at most VECTOR_LIMIT segments (README section 5).
# Atlas caps numCandidates at 10000.
VECTOR_LIMIT = 5000
VECTOR_NUM_CANDIDATES = 10000
TEXT_LIMIT = 5000

# Weight of soft (query-derived) tag matches added to the fused 0..1 score.
SOFT_TAG_BOOST = 0.3

RRF_K = 60
COVERAGE_WEIGHT = 0.1
SEGMENTS_PER_VIDEO = 5

_SEG_FIELDS = {"_id": 1, "videoId": 1, "start": 1, "end": 1, "tagIds": 1}

TagFilter = dict[Facet, list[ObjectId]]


# ---------------------------------------------------------------------------------
# Data holders
# ---------------------------------------------------------------------------------
@dataclass
class Interpretation:
    filters: dict[Facet, list[str]] = field(default_factory=dict)  # hard, canonical names
    boosts: dict[Facet, list[str]] = field(default_factory=dict)  # soft, from free text
    residual: str = ""
    unmatched: list[str] = field(default_factory=list)  # explicit names with no close tag

    def to_json(self) -> dict:
        return {
            "filters": {f.value: self.filters.get(f, []) for f in FACETS},
            "boosts": {f.value: self.boosts.get(f, []) for f in FACETS},
            "residual": self.residual,
        }


@dataclass
class MatchedSeg:
    id: ObjectId
    video_id: ObjectId
    start: float
    end: float
    score: float = 0.0
    tag_ids: list[ObjectId] = field(default_factory=list)


@dataclass
class VideoHit:
    video_id: ObjectId
    score: float
    segments: list[MatchedSeg]  # best first


# ---------------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------------
def build_segment_filter(ready_ids: list[ObjectId], tag_filter: TagFilter) -> dict:
    """Mongo filter (also valid as a $vectorSearch pre-filter). AND across facets, OR
    within a facet; every condition applies to the same segment document."""
    clauses: list[dict] = [{"videoId": {"$in": ready_ids}}]
    for facet in FACETS:
        ids = tag_filter.get(facet)
        if ids:
            clauses.append({"tagIds": {"$in": ids}})
    return clauses[0] if len(clauses) == 1 else {"$and": clauses}


def build_text_search(residual: str, ready_ids: list[ObjectId], tag_filter: TagFilter) -> dict:
    """$search stage on the Atlas Search index with the same pre-filter as above."""
    filters: list[dict] = [{"in": {"path": "videoId", "value": ready_ids}}]
    for facet in FACETS:
        ids = tag_filter.get(facet)
        if ids:
            filters.append({"in": {"path": "tagIds", "value": ids}})
    return {
        "$search": {
            "index": TEXT_INDEX,
            "compound": {
                "filter": filters,
                "should": [{"text": {"query": residual, "path": ["caption", "transcript"]}}],
                "minimumShouldMatch": 1,
            },
        }
    }


def rrf(rankings: list[list[ObjectId]], k: int = RRF_K) -> dict[ObjectId, float]:
    """Reciprocal-rank fusion, normalised so rank 1 in every list scores 1.0."""
    scores: dict[ObjectId, float] = {}
    for ranking in rankings:
        for rank, sid in enumerate(ranking, start=1):
            scores[sid] = scores.get(sid, 0.0) + 1.0 / (k + rank)
    best = len(rankings) / (k + 1)
    return {sid: s / best for sid, s in scores.items()} if rankings else {}


def tag_coverage(seg_tag_ids: list[ObjectId], tag_filter: TagFilter) -> float:
    """Share of the requested (expanded) tags present in the segment, 0..1. A segment
    matching two of the OR'ed actions outranks one matching only one."""
    wanted = {tid for ids in tag_filter.values() for tid in ids}
    if not wanted:
        return 0.0
    return len(wanted.intersection(seg_tag_ids)) / len(wanted)


def group_by_video(segs: list[MatchedSeg], durations: dict[ObjectId, float]) -> list[VideoHit]:
    """Video score = best segment score + COVERAGE_WEIGHT * matched share of the video."""
    by_video: dict[ObjectId, list[MatchedSeg]] = {}
    for s in segs:
        by_video.setdefault(s.video_id, []).append(s)
    hits: list[VideoHit] = []
    for vid, vsegs in by_video.items():
        vsegs.sort(key=lambda s: (-s.score, s.start))
        dur = durations.get(vid) or 0.0
        share = covered_seconds((s.start, s.end) for s in vsegs) / dur if dur > 0 else 0.0
        hits.append(VideoHit(vid, vsegs[0].score + COVERAGE_WEIGHT * min(share, 1.0), vsegs))
    hits.sort(key=lambda h: (-h.score, str(h.video_id)))
    return hits


def compute_metrics(segs: list[MatchedSeg], durations: dict[ObjectId, float]) -> dict:
    by_video: dict[ObjectId, list[tuple[float, float]]] = {}
    for s in segs:
        by_video.setdefault(s.video_id, []).append((s.start, s.end))
    seg_seconds = sum(covered_seconds(iv) for iv in by_video.values())
    video_seconds = sum(durations.get(v) or 0.0 for v in by_video)
    return {
        "segmentHours": round(seg_seconds / 3600, 6),
        "videoHours": round(video_seconds / 3600, 6),
        "videoCount": len(by_video),
    }


# ---------------------------------------------------------------------------------
# Interpretation (tag names -> tag ids)
# ---------------------------------------------------------------------------------
def resolve_names(
    registry: TagRegistry, facet: Facet, names: list[str]
) -> tuple[list[tuple[ObjectId, str]], list[str]]:
    """Map names to (tag id, canonical name); names with no close tag are returned as
    unmapped so they can join the residual text."""
    found: list[tuple[ObjectId, str]] = []
    unmapped: list[str] = []
    for name in names:
        hits = registry.nearest(facet, name, min_sim=TAG_EXPAND_MIN_SIM)[:TAG_EXPAND_MAX]
        if hits:
            found.extend((t.id, t.name) for t, _ in hits)
        elif name.strip():
            unmapped.append(name.strip())
    return list(dict.fromkeys(found)), unmapped


def interpret(
    registry: TagRegistry,
    explicit: dict[Facet, list[str]],
    parsed: ParsedQuery | None,
) -> tuple[TagFilter, TagFilter, Interpretation]:
    """Returns (hard filter from explicit chips, soft boost from the free text, summary).

    An explicit name with no close tag joins the residual text, so a dynamic tag the
    registry has never seen is still searched semantically. Unmapped words from the free
    text need no such handling: the full query is embedded anyway."""
    hard: TagFilter = {}
    soft: TagFilter = {}
    interp = Interpretation()
    residual_parts: list[str] = []
    if parsed and parsed.residual.strip():
        residual_parts.append(parsed.residual.strip())

    for f in FACETS:
        names = explicit.get(f, [])
        if names:
            found, unmapped = resolve_names(registry, f, names)
            if found:
                hard[f] = [tid for tid, _ in found]
                interp.filters[f] = list(dict.fromkeys(n for _, n in found))
            residual_parts.extend(unmapped)
            interp.unmatched.extend(unmapped)
        parsed_names = parsed.filters.get(f, []) if parsed else []
        if parsed_names:
            found, _ = resolve_names(registry, f, parsed_names)
            if found:
                soft[f] = [tid for tid, _ in found]
                interp.boosts[f] = list(dict.fromkeys(n for _, n in found))
    interp.residual = " ".join(dict.fromkeys(residual_parts))
    return hard, soft, interp


# ---------------------------------------------------------------------------------
# Executor
# ---------------------------------------------------------------------------------
async def _ready_videos(db: AsyncDatabase) -> dict[ObjectId, dict]:
    cursor = db[VIDEOS].find(
        {"status": VideoStatus.ready.value},
        {"_id": 1, "filename": 1, "durationSec": 1, "s3Key": 1, "createdAt": 1},
    )
    return {v["_id"]: v async for v in cursor}


async def _vector_matches(db: AsyncDatabase, residual: str, seg_filter: dict) -> list[MatchedSeg]:
    qvec = await asyncio.to_thread(embed_query, residual)
    pipeline = [
        {
            "$vectorSearch": {
                "index": VECTOR_INDEX,
                "path": "embedding",
                "queryVector": qvec.tolist(),
                "numCandidates": VECTOR_NUM_CANDIDATES,
                "limit": VECTOR_LIMIT,
                "filter": seg_filter,
            }
        },
        {"$project": _SEG_FIELDS | {"score": {"$meta": "vectorSearchScore"}}},
        {"$match": {"score": {"$gte": VECTOR_MIN_SCORE}}},
    ]
    out = []
    async for d in await db[SEGMENTS].aggregate(pipeline):
        out.append(
            MatchedSeg(
                d["_id"], d["videoId"], d["start"], d["end"], d["score"], d.get("tagIds", [])
            )
        )
    return out


async def _text_ranking(
    db: AsyncDatabase, text: str, ready_ids: list[ObjectId], tag_filter: TagFilter
) -> list[ObjectId]:
    pipeline = [
        build_text_search(text, ready_ids, tag_filter),
        {"$limit": TEXT_LIMIT},
        {"$project": {"_id": 1}},
    ]
    return [d["_id"] async for d in await db[SEGMENTS].aggregate(pipeline)]


async def _tag_matches(
    db: AsyncDatabase, seg_filter: dict, tag_filter: TagFilter
) -> list[MatchedSeg]:
    out = []
    async for d in db[SEGMENTS].find(seg_filter, _SEG_FIELDS):
        out.append(
            MatchedSeg(
                d["_id"],
                d["videoId"],
                d["start"],
                d["end"],
                tag_coverage(d.get("tagIds", []), tag_filter),
            )
        )
    return out


async def run_search(
    db: AsyncDatabase,
    registry: TagRegistry,
    *,
    filters: dict[Facet, list[str]],
    q: str | None,
    page: int,
    page_size: int,
    presign,  # callable(key) -> url
) -> dict[str, Any]:
    q = (q or "").strip()
    parsed: ParsedQuery | None = None
    if q:
        vocab = {f: [t.name for t in registry.all(f)] for f in FACETS}
        parsed = await asyncio.to_thread(parse_query, q, vocab)
    tag_filter, boost, interp = await asyncio.to_thread(interpret, registry, filters, parsed)

    ready = await _ready_videos(db)
    ready_ids = list(ready)
    durations = {vid: float(v.get("durationSec") or 0.0) for vid, v in ready.items()}
    seg_filter = build_segment_filter(ready_ids, tag_filter)
    # The full query plus any explicit filter names that matched no tag (dynamic tags the
    # registry has never seen), which are searched semantically instead of filtered.
    semantic_text = " ".join(dict.fromkeys(p for p in [q, *interp.unmatched] if p))
    browse_all = not tag_filter and not semantic_text

    if not ready_ids:
        matched: list[MatchedSeg] = []
    elif semantic_text:
        # Embed the full query: leftover fragments ("laundry") embed poorly on their own.
        vec, text_rank = await asyncio.gather(
            _vector_matches(db, semantic_text, seg_filter),
            _text_ranking(db, semantic_text, ready_ids, tag_filter),
        )
        vec_rank = [s.id for s in sorted(vec, key=lambda s: -s.score)]
        allowed = set(vec_rank)
        fused = rrf([vec_rank, [sid for sid in text_rank if sid in allowed]])
        for s in vec:
            s.score = fused.get(s.id, 0.0) + SOFT_TAG_BOOST * tag_coverage(s.tag_ids, boost)
        matched = vec
    else:
        matched = await _tag_matches(db, seg_filter, tag_filter)

    metrics = compute_metrics(matched, durations)

    if browse_all:
        # Every ready video, newest first; show its first segments.
        order = sorted(ready.values(), key=lambda v: v.get("createdAt") or 0, reverse=True)
        by_video: dict[ObjectId, list[MatchedSeg]] = {}
        for s in sorted(matched, key=lambda s: s.start):
            by_video.setdefault(s.video_id, []).append(s)
        hits = [VideoHit(v["_id"], 0.0, by_video.get(v["_id"], [])) for v in order]
        metrics["videoCount"] = len(ready)
        metrics["videoHours"] = round(sum(durations.values()) / 3600, 6)
    else:
        hits = group_by_video(matched, durations)

    total = len(hits)
    page_hits = hits[(page - 1) * page_size : page * page_size]
    results = await _render(db, page_hits, ready, presign)
    return {
        "metrics": metrics,
        "page": page,
        "pageSize": page_size,
        "total": total,
        "interpreted": interp.to_json(),
        "results": results,
    }


async def _render(db: AsyncDatabase, hits: list[VideoHit], ready: dict, presign) -> list[dict]:
    seg_ids = [s.id for h in hits for s in h.segments[:SEGMENTS_PER_VIDEO]]
    docs = {
        d["_id"]: d
        async for d in db[SEGMENTS].find(
            {"_id": {"$in": seg_ids}},
            {"caption": 1, "tags": 1, "thumbKey": 1},
        )
    }
    results = []
    for h in hits:
        v = ready[h.video_id]
        segments = []
        for s in h.segments[:SEGMENTS_PER_VIDEO]:
            d = docs.get(s.id, {})
            segments.append(
                {
                    "start": s.start,
                    "end": s.end,
                    "score": round(s.score, 4),
                    "caption": d.get("caption", ""),
                    "tags": {f.value: (d.get("tags") or {}).get(f.value, []) for f in FACETS},
                    "thumbUrl": presign(d["thumbKey"]) if d.get("thumbKey") else None,
                }
            )
        results.append(
            {
                "video": {
                    "id": str(h.video_id),
                    "filename": v.get("filename"),
                    "durationSec": v.get("durationSec"),
                    "url": presign(v["s3Key"]),
                },
                "score": round(h.score, 4),
                "segments": segments,
            }
        )
    return results
