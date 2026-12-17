"""End-to-end worker test against real Atlas, Redis, S3 and Vertex AI.

Run: uv run pytest -m integration worker/tests/test_pipeline_integration.py -s
Isolation: DB video_search_test_worker, Redis prefix vsearch:test:worker:, S3 test/worker/.
"""

import importlib.util
import itertools
import json
import os
import time
from pathlib import Path

import numpy as np
import pytest
from bson import ObjectId

REPO = Path(__file__).resolve().parents[2]
SAMPLES = REPO / "assignment_videos"
TEST_ENV = {
    "VIDEO_DB": "video_search_test_worker",
    "REDIS_PREFIX": "vsearch:test:worker:",
    "MAX_JOB_ATTEMPTS": "2",
}
KEY_PREFIX = "test/worker/"

pytestmark = pytest.mark.integration


def _drop_collections(db):
    # The Atlas user may not drop databases, so drop the test DB's collections instead.
    for name in db.list_collection_names():
        db[name].drop()


def _load_ingest():
    spec = importlib.util.spec_from_file_location(
        "ingest_local", REPO / "worker" / "scripts" / "ingest_local.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.ingest


@pytest.fixture(scope="module")
def env():
    """Point settings at isolated test resources; tear everything down afterwards."""
    saved = {k: os.environ.get(k) for k in TEST_ENV}
    os.environ.update(TEST_ENV)
    from vsearch_common.config import get_settings

    get_settings.cache_clear()
    s = get_settings()
    assert s.video_db == TEST_ENV["VIDEO_DB"]  # never touch the real DB

    from vsearch_common import queue
    from vsearch_common.db import get_db
    from vsearch_common.s3 import get_s3
    from vsearch_common.setup_db import ensure_regular_indexes, seed_tags

    db = get_db()
    _drop_collections(db)
    r = queue.get_redis()
    for k in r.scan_iter(f"{s.redis_prefix}*"):
        r.delete(k)
    ensure_regular_indexes(db)
    seed_tags(db)

    yield {"db": db, "settings": s, "redis": r, "s3": get_s3(), "queue": queue}

    video_ids = [str(v["_id"]) for v in db.videos.find({}, {"_id": 1})]
    _drop_collections(db)
    for k in r.scan_iter(f"{s.redis_prefix}*"):
        r.delete(k)
    s3 = get_s3()
    prefixes = [KEY_PREFIX] + [f"thumbs/{vid}/" for vid in video_ids]
    for prefix in prefixes:
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=s.s3_bucket, Prefix=prefix):
            objs = [{"Key": o["Key"]} for o in page.get("Contents", [])]
            if objs:
                s3.delete_objects(Bucket=s.s3_bucket, Delete={"Objects": objs})
    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    get_settings.cache_clear()


def _drain():
    from vsearch_worker.main import run

    return run(once=True)


@pytest.fixture(scope="module")
def processed(env):
    """Ingest two sample videos and run the worker until the queue is empty."""
    ingest = _load_ingest()
    ids = {name: ingest(SAMPLES / name, key_prefix=KEY_PREFIX) for name in ("4.mp4", "2.mp4")}
    t0 = time.monotonic()
    handled = _drain()
    elapsed = time.monotonic() - t0
    total_min = (
        sum(env["db"].videos.find_one({"_id": ObjectId(i)})["durationSec"] for i in ids.values())
        / 60
    )
    print(
        f"\nprocessed {handled} jobs, {total_min:.2f} video-min in {elapsed:.1f}s "
        f"({elapsed / total_min:.1f}s per video-minute)"
    )
    return ids


def test_videos_ready_and_segments_cover_duration(env, processed):
    from vsearch_worker.media import probe, windows

    s, db = env["settings"], env["db"]
    for name, vid in processed.items():
        video = db.videos.find_one({"_id": ObjectId(vid)})
        assert video["status"] == "ready", video.get("error")
        assert video["pipelineVersion"] == s.pipeline_version

        info = probe(SAMPLES / name)
        assert video["durationSec"] == pytest.approx(info.duration, abs=0.01)
        expected = windows(info.duration, s.window_sec, s.stride_sec)

        segs = list(db.segments.find({"videoId": ObjectId(vid)}).sort("start", 1))
        assert video["segmentCount"] == len(segs) == len(expected)
        assert [(x["start"], x["end"]) for x in segs] == expected
        assert segs[0]["start"] == 0 and segs[-1]["end"] == pytest.approx(info.duration, abs=0.01)
        for a, b in itertools.pairwise(segs):
            assert b["start"] <= a["end"], "gap between segments"


def test_segment_content(env, processed):
    s, db = env["settings"], env["db"]
    tags_by_id = {t["_id"]: t for t in db.tags.find({})}
    segs = list(db.segments.find({"videoId": {"$in": [ObjectId(v) for v in processed.values()]}}))
    assert segs
    for seg in segs:
        where = f"{seg['videoId']}@{seg['start']}"
        assert seg["caption"].strip(), where
        assert seg["tags"]["environment"], where
        assert seg["tags"]["action"], where

        emb = np.asarray(seg["embedding"])
        assert emb.shape == (s.embed_dim,), where
        assert np.linalg.norm(emb) == pytest.approx(1.0, abs=1e-3), where

        # tagIds and the per-facet canonical names describe the same tags
        assert len(seg["tagIds"]) == len(set(seg["tagIds"])), where
        from_ids = {(tags_by_id[i]["facet"], tags_by_id[i]["name"]) for i in seg["tagIds"]}
        from_names = {(f, n) for f, names in seg["tags"].items() for n in names}
        assert from_ids == from_names, where


def test_thumbnails_exist(env, processed):
    s, db, s3 = env["settings"], env["db"], env["s3"]
    for seg in db.segments.find({}, {"thumbKey": 1}):
        head = s3.head_object(Bucket=s.s3_bucket, Key=seg["thumbKey"])
        assert head["ContentType"] == "image/jpeg" and head["ContentLength"] > 0


def test_tag_summary_and_tag_stats(env, processed):
    db = env["db"]
    for vid in processed.values():
        video = db.videos.find_one({"_id": ObjectId(vid)})
        summary = video["tagSummary"]
        assert summary["environment"] and summary["action"]
        for entries in summary.values():
            for e in entries:
                assert 0 < e["seconds"] <= video["durationSec"] + 1e-6
    used = db.segments.distinct("tagIds")
    for tag in db.tags.find({"_id": {"$in": used}}):
        assert tag["segmentSeconds"] > 0 and tag["videoCount"] >= 1, tag["name"]


def test_reprocessing_is_idempotent(env, processed):
    from vsearch_common.models import Job

    db, queue = env["db"], env["queue"]
    vid = processed["4.mp4"]
    before = db.segments.count_documents({"videoId": ObjectId(vid)})
    queue.enqueue(Job(video_id=vid))
    assert _drain() == 1
    after = db.segments.count_documents({"videoId": ObjectId(vid)})
    assert after == before
    assert db.videos.find_one({"_id": ObjectId(vid)})["status"] == "ready"


def test_corrupt_file_fails_and_is_dead_lettered(env, tmp_path):
    db, queue, s = env["db"], env["queue"], env["settings"]
    bad = tmp_path / "corrupt.mp4"
    bad.write_bytes(os.urandom(64 * 1024))
    vid = _load_ingest()(bad, key_prefix=KEY_PREFIX)

    assert _drain() == s.max_job_attempts  # first try + retries
    video = db.videos.find_one({"_id": ObjectId(vid)})
    assert video["status"] == "failed"
    assert "MediaError" in video["error"]
    assert video["attempts"] == s.max_job_attempts
    dead = [json.loads(x) for x in env["redis"].lrange(queue.failed_key(), 0, -1)]
    assert any(d["videoId"] == vid and "MediaError" in d["error"] for d in dead)
    assert db.segments.count_documents({"videoId": ObjectId(vid)}) == 0
