"""S3 client using the configured profile/region (README section 2)."""

from functools import lru_cache

import boto3
from botocore.config import Config

from .config import get_settings


@lru_cache
def get_s3():
    s = get_settings()
    session = boto3.Session(profile_name=s.aws_profile, region_name=s.aws_region)
    # SigV4 + regional endpoint so presigned URLs work in ap-south-1.
    return session.client(
        "s3",
        config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}),
        endpoint_url=f"https://s3.{s.aws_region}.amazonaws.com",
    )


def video_key(video_id: str, filename: str) -> str:
    return f"videos/{video_id}/{filename}"


def thumb_key(video_id: str, start: float) -> str:
    return f"thumbs/{video_id}/{int(round(start * 1000)):010d}.jpg"
