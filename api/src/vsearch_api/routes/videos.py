from fastapi import APIRouter, HTTPException, Query
from vsearch_common.db import SEGMENTS, VIDEOS, get_async_db
from vsearch_common.models import FACETS, VideoStatus

from ..storage import presign_get
from .common import parse_oid

router = APIRouter(prefix="/videos", tags=["videos"])

_LIST_FIELDS = {
    "filename": 1,
    "status": 1,
    "error": 1,
    "durationSec": 1,
    "segmentCount": 1,
    "createdAt": 1,
}
_SEG_FIELDS = {"start": 1, "end": 1, "caption": 1, "tags": 1, "thumbKey": 1}


def _item(v: dict) -> dict:
    return {
        "id": str(v["_id"]),
        "filename": v.get("filename"),
        "status": v.get("status"),
        "error": v.get("error"),
        "durationSec": v.get("durationSec"),
        "segmentCount": v.get("segmentCount", 0),
        "createdAt": v.get("createdAt"),
    }


@router.get("")
async def list_videos(
    ids: str | None = None,
    page: int = Query(1, ge=1),
    pageSize: int = Query(20, ge=1, le=100),
) -> dict:
    coll = get_async_db()[VIDEOS]
    if ids:
        oids = [parse_oid(i.strip()) for i in ids.split(",") if i.strip()]
        items = [_item(v) async for v in coll.find({"_id": {"$in": oids}}, _LIST_FIELDS)]
        return {"total": len(items), "items": items}
    total = await coll.count_documents({})
    cursor = (
        coll.find({}, _LIST_FIELDS)
        .sort([("createdAt", -1), ("_id", -1)])
        .skip((page - 1) * pageSize)
        .limit(pageSize)
    )
    return {"total": total, "items": [_item(v) async for v in cursor]}


@router.get("/{video_id}")
async def get_video(video_id: str) -> dict:
    db = get_async_db()
    v = await db[VIDEOS].find_one({"_id": parse_oid(video_id)}, {"tagSummary": 0})
    if not v:
        raise HTTPException(404, "video not found")
    cursor = db[SEGMENTS].find({"videoId": v["_id"]}, _SEG_FIELDS).sort("start", 1)
    segments = [
        {
            "start": s["start"],
            "end": s["end"],
            "caption": s.get("caption", ""),
            "tags": {f.value: (s.get("tags") or {}).get(f.value, []) for f in FACETS},
            "thumbUrl": presign_get(s["thumbKey"]) if s.get("thumbKey") else None,
        }
        async for s in cursor
    ]
    playable = v.get("status") not in (VideoStatus.uploading, VideoStatus.failed)
    return _item(v) | {
        "width": v.get("width"),
        "height": v.get("height"),
        "url": presign_get(v["s3Key"]) if playable else None,
        "segments": segments,
    }
