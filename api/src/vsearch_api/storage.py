"""S3 helpers for the API: multipart upload presigning and GET URLs."""

import math
import re

from vsearch_common.config import get_settings
from vsearch_common.s3 import get_s3, video_key

from .settings import get_api_settings

_UNSAFE = re.compile(r"[^A-Za-z0-9-]+")


def safe_filename(name: str) -> str:
    """S3-safe file name: 'my clip (1).MP4' -> 'my_clip_1.mp4'."""
    base = name.replace("\\", "/").rsplit("/", 1)[-1]
    stem, dot, ext = base.rpartition(".")
    if not dot:
        stem, ext = base, ""
    stem = _UNSAFE.sub("_", stem).strip("_")[:190] or "video"
    ext = _UNSAFE.sub("", ext).lower()[:10]
    return f"{stem}.{ext}" if ext else stem


def new_video_key(video_id: str, filename: str) -> str:
    return get_api_settings().s3_key_prefix + video_key(video_id, filename)


def presign_get(key: str) -> str:
    return get_s3().generate_presigned_url(
        "get_object",
        Params={"Bucket": get_settings().s3_bucket, "Key": key},
        ExpiresIn=get_api_settings().presign_ttl_sec,
    )


def start_multipart(key: str, content_type: str, size: int) -> tuple[str, int, list[dict]]:
    """Create the multipart upload and presign one PUT URL per part."""
    a = get_api_settings()
    bucket = get_settings().s3_bucket
    s3 = get_s3()
    upload_id = s3.create_multipart_upload(Bucket=bucket, Key=key, ContentType=content_type)[
        "UploadId"
    ]
    part_size = a.part_size
    count = max(1, math.ceil(size / part_size))
    parts = [
        {
            "partNumber": n,
            "url": s3.generate_presigned_url(
                "upload_part",
                Params={"Bucket": bucket, "Key": key, "UploadId": upload_id, "PartNumber": n},
                ExpiresIn=a.presign_ttl_sec,
            ),
        }
        for n in range(1, count + 1)
    ]
    return upload_id, part_size, parts


def complete_multipart(key: str, upload_id: str, parts: list[dict]) -> int:
    """Complete the upload and return the object size in bytes."""
    bucket = get_settings().s3_bucket
    s3 = get_s3()
    s3.complete_multipart_upload(
        Bucket=bucket,
        Key=key,
        UploadId=upload_id,
        MultipartUpload={
            "Parts": [
                {"PartNumber": p["partNumber"], "ETag": p["etag"]}
                for p in sorted(parts, key=lambda p: p["partNumber"])
            ]
        },
    )
    return s3.head_object(Bucket=bucket, Key=key)["ContentLength"]


def abort_multipart(key: str, upload_id: str) -> None:
    get_s3().abort_multipart_upload(Bucket=get_settings().s3_bucket, Key=key, UploadId=upload_id)
