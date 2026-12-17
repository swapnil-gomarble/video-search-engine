"""Multipart presigned upload flow: init -> PUT parts to S3 -> complete (enqueue)."""

import asyncio

from botocore.exceptions import ClientError
from bson import ObjectId
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from vsearch_common.db import VIDEOS, get_async_db
from vsearch_common.models import Job, Video, VideoStatus, utcnow
from vsearch_common.queue import enqueue

from ..settings import get_api_settings
from ..storage import (
    abort_multipart,
    complete_multipart,
    new_video_key,
    safe_filename,
    start_multipart,
)
from .common import parse_oid

router = APIRouter(prefix="/uploads", tags=["uploads"])


class InitRequest(BaseModel):
    filename: str = Field(min_length=1, max_length=500)
    sizeBytes: int = Field(gt=0)
    contentType: str = Field(min_length=1, max_length=200)


class PartETag(BaseModel):
    partNumber: int = Field(ge=1, le=10000)
    etag: str = Field(min_length=1)


class CompleteRequest(BaseModel):
    uploadId: str
    parts: list[PartETag] = Field(min_length=1)


class AbortRequest(BaseModel):
    uploadId: str


@router.post("/init")
async def init_upload(req: InitRequest) -> dict:
    if not req.contentType.lower().startswith("video/"):
        raise HTTPException(400, f"not a video content type: {req.contentType}")
    if req.sizeBytes > get_api_settings().max_upload_bytes:
        raise HTTPException(413, "file too large (max 50 GB)")

    video_id = ObjectId()
    filename = safe_filename(req.filename)
    key = new_video_key(str(video_id), filename)
    upload_id, part_size, parts = await asyncio.to_thread(
        start_multipart, key, req.contentType, req.sizeBytes
    )
    video = Video(
        _id=video_id,
        filename=filename,
        s3Key=key,
        sizeBytes=req.sizeBytes,
        contentType=req.contentType,
        status=VideoStatus.uploading,
    )
    await get_async_db()[VIDEOS].insert_one(
        video.model_dump(by_alias=True) | {"uploadId": upload_id}
    )
    return {
        "videoId": str(video_id),
        "uploadId": upload_id,
        "key": key,
        "partSize": part_size,
        "parts": parts,
    }


async def _uploading_video(video_id: str, upload_id: str) -> dict:
    video = await get_async_db()[VIDEOS].find_one({"_id": parse_oid(video_id)})
    if not video:
        raise HTTPException(404, "video not found")
    if video.get("status") != VideoStatus.uploading or video.get("uploadId") != upload_id:
        raise HTTPException(409, f"video is not uploading (status: {video.get('status')})")
    return video


@router.post("/{video_id}/complete")
async def complete_upload(video_id: str, req: CompleteRequest) -> dict:
    video = await _uploading_video(video_id, req.uploadId)
    try:
        size = await asyncio.to_thread(
            complete_multipart,
            video["s3Key"],
            req.uploadId,
            [p.model_dump() for p in req.parts],
        )
    except ClientError as e:
        raise HTTPException(400, f"S3 rejected the upload: {e.response['Error']['Message']}") from e
    await get_async_db()[VIDEOS].update_one(
        {"_id": video["_id"]},
        {
            "$set": {"status": VideoStatus.uploaded, "sizeBytes": size, "updatedAt": utcnow()},
            "$unset": {"uploadId": ""},
        },
    )
    await asyncio.to_thread(enqueue, Job(videoId=str(video["_id"])))
    return {"videoId": str(video["_id"]), "status": VideoStatus.uploaded.value}


@router.post("/{video_id}/abort")
async def abort_upload(video_id: str, req: AbortRequest) -> dict:
    video = await _uploading_video(video_id, req.uploadId)
    try:
        await asyncio.to_thread(abort_multipart, video["s3Key"], req.uploadId)
    except ClientError as e:
        raise HTTPException(400, f"S3 rejected the abort: {e.response['Error']['Message']}") from e
    await get_async_db()[VIDEOS].update_one(
        {"_id": video["_id"]},
        {
            "$set": {
                "status": VideoStatus.failed,
                "error": "upload aborted",
                "updatedAt": utcnow(),
            },
            "$unset": {"uploadId": ""},
        },
    )
    return {"videoId": str(video["_id"]), "status": VideoStatus.failed.value}
