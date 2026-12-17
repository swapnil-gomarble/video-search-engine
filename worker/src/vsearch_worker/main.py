"""Queue consumer: BRPOP jobs, process videos, retry, dead-letter (README section 4)."""

import argparse
import logging
import signal
import threading

from bson import ObjectId
from pymongo.database import Database
from vsearch_common import queue
from vsearch_common.config import get_settings
from vsearch_common.db import VIDEOS, get_db
from vsearch_common.models import Job, VideoStatus, utcnow

from .pipeline import process_video

log = logging.getLogger("vsearch_worker")


def handle_job(job: Job, db: Database) -> bool:
    """Process one job. Returns True on success. Failures are re-queued or dead-lettered."""
    s = get_settings()
    vid = ObjectId(job.video_id)
    db[VIDEOS].update_one(
        {"_id": vid},
        {
            "$set": {"status": VideoStatus.processing.value, "updatedAt": utcnow()},
            "$inc": {"attempts": 1},
        },
    )
    try:
        process_video(vid, db)
        return True
    except Exception as exc:  # noqa: BLE001 - job boundary: any failure is retried/dead-lettered
        error = f"{type(exc).__name__}: {exc}"
        if job.attempt < s.max_job_attempts:
            log.warning("video %s attempt %d failed, re-queueing: %s", vid, job.attempt, error)
            db[VIDEOS].update_one(
                {"_id": vid},
                {
                    "$set": {
                        "status": VideoStatus.uploaded.value,
                        "error": error,
                        "updatedAt": utcnow(),
                    }
                },
            )
            queue.enqueue(Job(video_id=job.video_id, attempt=job.attempt + 1))
        else:
            log.error("video %s failed after %d attempts: %s", vid, job.attempt, error)
            db[VIDEOS].update_one(
                {"_id": vid},
                {
                    "$set": {
                        "status": VideoStatus.failed.value,
                        "error": error,
                        "updatedAt": utcnow(),
                    }
                },
            )
            queue.dead_letter(job, error)
        return False


def run(once: bool = False, stop: threading.Event | None = None) -> int:
    """Consume jobs until stopped. With once=True, return when the queue is empty.

    Returns the number of jobs handled.
    """
    stop = stop or threading.Event()
    db = get_db()
    handled = 0
    log.info("worker listening on %s", queue.jobs_key())
    while not stop.is_set():
        job = queue.dequeue(timeout_sec=1 if once else 5)
        if job is None:
            if once:
                break
            continue
        log.info("job: video %s (attempt %d)", job.video_id, job.attempt)
        handle_job(job, db)
        handled += 1
    return handled


def main() -> None:
    parser = argparse.ArgumentParser(description="Video processing worker")
    parser.add_argument("--once", action="store_true", help="drain the queue, then exit")
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    for noisy in ("httpx", "httpx2", "google_genai", "botocore", "boto3", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    stop = threading.Event()

    def _stop(signum, _frame):
        log.info("signal %s: finishing current job, then exiting", signum)
        stop.set()

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)
    n = run(once=args.once, stop=stop)
    log.info("worker exiting after %d jobs", n)


if __name__ == "__main__":
    main()
