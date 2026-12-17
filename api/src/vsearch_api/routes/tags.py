"""Facet tags with hours of matching footage (merged per video, ready videos only)."""

from fastapi import APIRouter, Request
from vsearch_common.db import SEGMENTS, VIDEOS, get_async_db
from vsearch_common.intervals import covered_seconds
from vsearch_common.models import FACETS, TagStatus, VideoStatus

router = APIRouter(tags=["tags"])


@router.get("/tags")
async def list_tags(request: Request) -> dict:
    registry = await request.app.state.registry.get()
    db = get_async_db()
    ready = [v["_id"] async for v in db[VIDEOS].find({"status": VideoStatus.ready}, {"_id": 1})]

    # tagId -> videoId -> [(start, end)]
    spans: dict = {}
    cursor = db[SEGMENTS].find(
        {"videoId": {"$in": ready}}, {"videoId": 1, "start": 1, "end": 1, "tagIds": 1}
    )
    async for s in cursor:
        for tid in s.get("tagIds", []):
            spans.setdefault(tid, {}).setdefault(s["videoId"], []).append((s["start"], s["end"]))

    facets: dict[str, list[dict]] = {}
    for f in FACETS:
        rows = []
        for t in registry.all(f):
            by_video = spans.get(t.id, {})
            seconds = sum(covered_seconds(iv) for iv in by_video.values())
            if t.status == TagStatus.discovered and seconds <= 0:
                continue
            rows.append(
                {
                    "id": str(t.id),
                    "name": t.name,
                    "status": t.status.value,
                    "segmentHours": round(seconds / 3600, 6),
                    "videoCount": len(by_video),
                }
            )
        rows.sort(key=lambda r: (-r["segmentHours"], r["name"]))
        facets[f.value] = rows
    return {"facets": facets}
