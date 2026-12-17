"""Upload local video files to S3, register them and enqueue processing.

Usage: uv run python worker/scripts/ingest_local.py assignment_videos/*.mp4
"""

import argparse
import mimetypes
from pathlib import Path

from vsearch_common import queue
from vsearch_common.config import get_settings
from vsearch_common.db import VIDEOS, get_db
from vsearch_common.models import Job, Video, VideoStatus
from vsearch_common.s3 import get_s3, video_key


def ingest(path: Path, key_prefix: str = "") -> str:
    """Upload `path`, insert its video doc (status `uploaded`) and enqueue it. Returns id."""
    s = get_settings()
    video = Video(filename=path.name, s3_key="pending", status=VideoStatus.uploading)
    video.s3_key = key_prefix + video_key(str(video.id), path.name)
    video.size_bytes = path.stat().st_size
    video.content_type = mimetypes.guess_type(path.name)[0] or "video/mp4"
    get_db()[VIDEOS].insert_one(video.model_dump(by_alias=True))
    get_s3().upload_file(
        str(path), s.s3_bucket, video.s3_key, ExtraArgs={"ContentType": video.content_type}
    )
    get_db()[VIDEOS].update_one({"_id": video.id}, {"$set": {"status": VideoStatus.uploaded.value}})
    queue.enqueue(Job(video_id=str(video.id)))
    return str(video.id)


def main() -> None:
    parser = argparse.ArgumentParser(description="Upload, register and enqueue local videos")
    parser.add_argument("files", nargs="+", type=Path)
    args = parser.parse_args()
    for f in args.files:
        print(f"{f}: video {ingest(f)} queued")


if __name__ == "__main__":
    main()
