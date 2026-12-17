"""API integration tests against real Atlas, Redis, S3 and Vertex.

Runs the real FastAPI app in a uvicorn server thread and talks to it over HTTP.
Isolation: DB `video_search_test_api` (override: API_IT_DB), Redis prefix `vsearch:test:api:`, S3 keys under
`test/api/`. Everything created is removed afterwards.

    uv run pytest -m integration api/tests/test_api_integration.py -v
"""

import json
import os
import socket
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import urllib3
from bson import ObjectId
from vsearch_api.search import COVERAGE_WEIGHT, SOFT_TAG_BOOST

pytestmark = pytest.mark.integration

REPO = Path(__file__).resolve().parents[2]
SAMPLE = REPO / "assignment_videos" / "2.mp4"  # 7.4 MB -> 2 parts of 5 MiB

# The Atlas cluster caps collections at 500; set API_IT_DB to a database that already
# exists (never the real `video_search`) if a new one cannot be created.
TEST_DB = os.environ.get("API_IT_DB", "video_search_test_api")
assert TEST_DB != "video_search", "integration tests must not run on the real database"

TEST_ENV = {
    "VIDEO_DB": TEST_DB,
    "REDIS_PREFIX": "vsearch:test:api:",
    "API_S3_KEY_PREFIX": "test/api/",
    "API_UPLOAD_PART_SIZE": str(5 * 1024 * 1024),  # S3 minimum, so a small file has 2 parts
    "API_TAG_REGISTRY_TTL_SEC": "0",  # always see freshly seeded tags
}

# ---------------------------------------------------------------------------------
# Seed data. Each segment: (start, end, caption, {facet: [canonical tag names]})
# Window layout mimics the worker (15 s windows, 10 s stride -> overlaps).
# ---------------------------------------------------------------------------------
SEED = {
    "A": {  # kitchen: scrubbing a grill grate in the sink
        "duration": 60.0,
        "status": "ready",
        "segments": [
            (
                0,
                15,
                "Hands scrub a black grill grate with a brush in a kitchen sink.",
                {
                    "environment": ["kitchen"],
                    "action": ["scrubbing"],
                    "object": ["grill grate", "brush", "sink"],
                },
            ),
            (
                10,
                25,
                "Hands scrub the grill grate in the kitchen sink with dish soap.",
                {
                    "environment": ["kitchen"],
                    "action": ["scrubbing"],
                    "object": ["grill grate", "brush", "sink"],
                },
            ),
            (
                30,
                45,
                "Rinsing the cleaned grill grate under the kitchen faucet.",
                {
                    "environment": ["kitchen"],
                    "action": ["rinsing"],
                    "object": ["grill grate", "faucet", "sink"],
                },
            ),
        ],
    },
    "B": {  # bedroom: folding clothes on the bed
        "duration": 90.0,
        "status": "ready",
        "segments": [
            (
                0,
                15,
                "Hands fold a shirt on a bed in a bedroom.",
                {"environment": ["bedroom"], "action": ["folding"], "object": ["clothes", "bed"]},
            ),
            (
                10,
                25,
                "Folding a towel neatly on the bed.",
                {"environment": ["bedroom"], "action": ["folding"], "object": ["towel", "bed"]},
            ),
            (
                40,
                55,
                "Placing pillows at the head of the bed.",
                {"environment": ["bedroom"], "action": ["placing"], "object": ["pillow", "bed"]},
            ),
        ],
    },
    "C": {  # kitchen in one segment, scrubbing in ANOTHER (outdoors): must not match AND
        "duration": 120.0,
        "status": "ready",
        "segments": [
            (
                0,
                15,
                "Cutting vegetables with a knife on a cutting board in a kitchen.",
                {
                    "environment": ["kitchen"],
                    "action": ["cutting"],
                    "object": ["knife", "cutting board"],
                },
            ),
            (
                60,
                75,
                "Scrubbing a grill grate with a wire brush on an outdoor patio.",
                {
                    "environment": ["outdoor"],
                    "action": ["scrubbing"],
                    "object": ["grill grate", "brush"],
                },
            ),
        ],
    },
    "D": {  # still processing: must never appear anywhere
        "duration": 30.0,
        "status": "processing",
        "segments": [
            (
                0,
                15,
                "Scrubbing a grill grate in a kitchen sink.",
                {"environment": ["kitchen"], "action": ["scrubbing"], "object": ["grill grate"]},
            ),
        ],
    },
}


# ---------------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------------
def _clear_caches() -> None:
    from vsearch_api.settings import get_api_settings
    from vsearch_common.config import get_settings
    from vsearch_common.db import get_async_client, get_client
    from vsearch_common.queue import get_redis
    from vsearch_common.s3 import get_s3

    for fn in (get_settings, get_api_settings, get_client, get_async_client, get_redis, get_s3):
        fn.cache_clear()


@pytest.fixture(scope="module")
def env():
    saved = {k: os.environ.get(k) for k in TEST_ENV}
    os.environ.update(TEST_ENV)
    _clear_caches()
    yield
    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    _clear_caches()


def _create_search_indexes_when_slots_free(db, timeout_sec: int = 300) -> None:
    """The shared cluster caps search indexes per instance and deletes them asynchronously,
    so a run right after the previous teardown can briefly find no free slot. Retry."""
    from pymongo.errors import OperationFailure
    from vsearch_common import setup_db

    deadline = time.time() + timeout_sec
    while True:
        try:
            setup_db.ensure_search_indexes(db)
            return
        except OperationFailure as e:
            if "maximum number of FTS indexes" not in str(e) or time.time() > deadline:
                raise
            time.sleep(10)


@pytest.fixture(scope="module")
def seeded(env):
    """Fresh test DB with indexes, seed tags and the SEED videos/segments."""
    from vsearch_common import setup_db
    from vsearch_common.db import SEGMENTS, TAGS, VIDEOS, get_db
    from vsearch_common.gemini import embed_documents

    db = get_db()
    assert db.name == TEST_DB
    _reset(db)  # the Atlas user may not dropDatabase; collections are enough
    setup_db.ensure_regular_indexes(db)
    setup_db.seed_tags(db)
    _create_search_indexes_when_slots_free(db)
    setup_db.wait_for_search_indexes(db, timeout_sec=600)

    tag_ids = {
        (t["facet"], t["name"]): t["_id"] for t in db[TAGS].find({}, {"facet": 1, "name": 1})
    }
    now = datetime.now(UTC)
    ids: dict[str, ObjectId] = {}
    seg_docs = []
    texts = []
    for i, (name, v) in enumerate(SEED.items()):
        vid = ObjectId()
        ids[name] = vid
        db[VIDEOS].insert_one(
            {
                "_id": vid,
                "filename": f"{name}.mp4",
                "s3Key": f"test/api/seed/{name}.mp4",
                "status": v["status"],
                "durationSec": v["duration"],
                "segmentCount": len(v["segments"]),
                "createdAt": now + timedelta(seconds=i),  # A oldest ... D newest
                "updatedAt": now,
            }
        )
        for start, end, caption, tags in v["segments"]:
            seg_docs.append(
                {
                    "_id": ObjectId(),
                    "videoId": vid,
                    "start": float(start),
                    "end": float(end),
                    "duration": float(end - start),
                    "tags": tags,
                    "tagIds": [tag_ids[(f, n)] for f, names in tags.items() for n in names],
                    "rawTags": tags,
                    "caption": caption,
                    "transcript": "",
                    "hasSpeech": False,
                    "pipelineVersion": "test",
                }
            )
            texts.append(caption + " Tags: " + ", ".join(n for ns in tags.values() for n in ns))
    for doc, vec in zip(seg_docs, embed_documents(texts), strict=True):
        doc["embedding"] = vec.tolist()
    db[SEGMENTS].insert_many(seg_docs)
    _wait_until_searchable(db, len(seg_docs))
    yield ids
    for coll in (VIDEOS, SEGMENTS, TAGS):
        db.drop_collection(coll)  # also removes the search indexes; DB disappears when empty


def _reset(db) -> None:
    """Clear leftovers of an interrupted run but keep collections (and their search
    indexes, which take minutes to build)."""
    from vsearch_common.db import SEGMENTS, TAGS, VIDEOS

    for coll in (VIDEOS, SEGMENTS, TAGS):
        db[coll].delete_many({})


def _wait_until_searchable(db, n: int, timeout: float = 180) -> None:
    """Search indexes are eventually consistent: wait until both see every segment."""
    from vsearch_common.db import SEGMENTS, TEXT_INDEX, VECTOR_INDEX

    deadline = time.time() + timeout
    vec, txt = 0, 0
    while time.time() < deadline:
        probe = db[SEGMENTS].find_one({}, {"embedding": 1})["embedding"]
        vec = len(
            list(
                db[SEGMENTS].aggregate(
                    [
                        {
                            "$vectorSearch": {
                                "index": VECTOR_INDEX,
                                "path": "embedding",
                                "queryVector": probe,
                                "numCandidates": 200,
                                "limit": 100,
                            }
                        },
                        {"$project": {"_id": 1}},
                    ]
                )
            )
        )
        txt = len(
            list(
                db[SEGMENTS].aggregate(
                    [
                        {"$search": {"index": TEXT_INDEX, "exists": {"path": "caption"}}},
                        {"$project": {"_id": 1}},
                    ]
                )
            )
        )
        if vec == n and txt == n:
            return
        time.sleep(3)
    raise TimeoutError(f"search indexes see vector={vec} text={txt} of {n} segments")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def api(env):
    """Real uvicorn server running the app; yields a small HTTP client."""
    import uvicorn
    from vsearch_api.main import create_app

    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(create_app(), host="127.0.0.1", port=port, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    client = Client(f"http://127.0.0.1:{port}")
    deadline = time.time() + 30
    while time.time() < deadline:
        try:
            if client.get("/health") == {"ok": True}:
                break
        except urllib3.exceptions.HTTPError:
            time.sleep(0.2)
    else:
        raise RuntimeError("API did not start")
    yield client
    server.should_exit = True
    thread.join(timeout=10)


@pytest.fixture(scope="module")
def cleanup_external(env):
    """Remove S3 objects / multipart uploads under test/api/ and the test Redis keys."""
    yield
    from vsearch_common.config import get_settings
    from vsearch_common.queue import get_redis
    from vsearch_common.s3 import get_s3

    s3, bucket = get_s3(), get_settings().s3_bucket
    for up in s3.list_multipart_uploads(Bucket=bucket, Prefix="test/api/").get("Uploads", []):
        s3.abort_multipart_upload(Bucket=bucket, Key=up["Key"], UploadId=up["UploadId"])
    objs = s3.list_objects_v2(Bucket=bucket, Prefix="test/api/").get("Contents", [])
    if objs:
        s3.delete_objects(Bucket=bucket, Delete={"Objects": [{"Key": o["Key"]} for o in objs]})
    r = get_redis()
    for key in r.scan_iter(match="vsearch:test:api:*"):
        r.delete(key)


class Client:
    def __init__(self, base: str):
        self.base = base
        self.http = urllib3.PoolManager()

    def _req(self, method: str, path: str, body=None, expect: int = 200):
        r = self.http.request(
            method,
            self.base + path,
            body=json.dumps(body) if body is not None else None,
            headers={"Content-Type": "application/json"} if body is not None else None,
        )
        assert r.status == expect, f"{method} {path} -> {r.status}: {r.data[:500]!r}"
        return json.loads(r.data) if r.data else None

    def get(self, path, expect=200):
        return self._req("GET", path, expect=expect)

    def post(self, path, body, expect=200):
        return self._req("POST", path, body, expect=expect)


# ---------------------------------------------------------------------------------
# Independent recount helpers (deliberately not using vsearch_common.intervals)
# ---------------------------------------------------------------------------------
def recount(selected: dict[str, list[tuple[int, int]]]) -> tuple[float, float, int]:
    """(segment seconds, video seconds, video count) via a per-second tick set."""
    seg = sum(len({t for s, e in spans for t in range(s, e)}) for spans in selected.values())
    vids = [v for v, spans in selected.items() if spans]
    return seg, sum(SEED[v]["duration"] for v in vids), len(vids)


def spans_where(pred) -> dict[str, list[tuple[int, int]]]:
    out: dict[str, list[tuple[int, int]]] = {}
    for name, v in SEED.items():
        if v["status"] != "ready":
            continue
        hits = [(s, e) for s, e, _, tags in v["segments"] if pred(tags)]
        if hits:
            out[name] = hits
    return out


def assert_metrics(res: dict, expected: dict[str, list[tuple[int, int]]]) -> None:
    seg, vid, count = recount(expected)
    m = res["metrics"]
    assert m["videoCount"] == count
    assert abs(m["segmentHours"] * 3600 - seg) < 0.05, (m, seg)
    assert abs(m["videoHours"] * 3600 - vid) < 0.05, (m, vid)


def video_names(res: dict, ids: dict[str, ObjectId]) -> list[str]:
    by_id = {str(v): k for k, v in ids.items()}
    return [by_id[r["video"]["id"]] for r in res["results"]]


# ---------------------------------------------------------------------------------
# Upload flow
# ---------------------------------------------------------------------------------
def test_upload_multipart_complete_enqueues_job(api, seeded, cleanup_external):
    from vsearch_common.config import get_settings
    from vsearch_common.queue import get_redis, jobs_key
    from vsearch_common.s3 import get_s3

    data = SAMPLE.read_bytes()
    init = api.post(
        "/uploads/init",
        {
            "filename": "my clip (1).mp4",
            "sizeBytes": len(data),
            "contentType": "video/mp4",
        },
    )
    assert init["key"].startswith("test/api/videos/") and init["key"].endswith("my_clip_1.mp4")
    assert len(init["parts"]) == 2

    http = urllib3.PoolManager()
    etags = []
    for p in init["parts"]:
        n = p["partNumber"]
        chunk = data[(n - 1) * init["partSize"] : n * init["partSize"]]
        r = http.request("PUT", p["url"], body=chunk)
        assert r.status == 200, r.data[:300]
        etags.append({"partNumber": n, "etag": r.headers["ETag"]})

    # still uploading: visible via polling endpoint
    polled = api.get(f"/videos?ids={init['videoId']}")
    assert polled["items"][0]["status"] == "uploading"

    done = api.post(
        f"/uploads/{init['videoId']}/complete", {"uploadId": init["uploadId"], "parts": etags}
    )
    assert done == {"videoId": init["videoId"], "status": "uploaded"}

    head = get_s3().head_object(Bucket=get_settings().s3_bucket, Key=init["key"])
    assert head["ContentLength"] == len(data)
    assert api.get(f"/videos?ids={init['videoId']}")["items"][0]["status"] == "uploaded"
    jobs = [json.loads(j) for j in get_redis().lrange(jobs_key(), 0, -1)]
    assert {"videoId": init["videoId"], "attempt": 1} in jobs

    # completing twice is rejected
    api.post(
        f"/uploads/{init['videoId']}/complete",
        {"uploadId": init["uploadId"], "parts": etags},
        expect=409,
    )


def test_upload_abort_and_validation(api, seeded, cleanup_external):
    from vsearch_common.config import get_settings
    from vsearch_common.s3 import get_s3

    init = api.post(
        "/uploads/init", {"filename": "x.mp4", "sizeBytes": 1000, "contentType": "video/mp4"}
    )
    assert len(init["parts"]) == 1
    res = api.post(f"/uploads/{init['videoId']}/abort", {"uploadId": init["uploadId"]})
    assert res["status"] == "failed"
    live = get_s3().list_multipart_uploads(Bucket=get_settings().s3_bucket, Prefix=init["key"])
    assert all(u["UploadId"] != init["uploadId"] for u in live.get("Uploads", []))
    item = api.get(f"/videos?ids={init['videoId']}")["items"][0]
    assert (item["status"], item["error"]) == ("failed", "upload aborted")

    api.post(
        "/uploads/init",
        {"filename": "a.txt", "sizeBytes": 10, "contentType": "text/plain"},
        expect=400,
    )
    api.post(
        "/uploads/init",
        {"filename": "big.mp4", "sizeBytes": 51 * 1024**3, "contentType": "video/mp4"},
        expect=413,
    )


# ---------------------------------------------------------------------------------
# Videos and tags
# ---------------------------------------------------------------------------------
def test_video_detail_lists_segments_in_order(api, seeded):
    v = api.get(f"/videos/{seeded['A']}")
    assert v["status"] == "ready" and v["url"].startswith("https://")
    assert [s["start"] for s in v["segments"]] == [0, 10, 30]
    assert v["segments"][0]["tags"]["action"] == ["scrubbing"]
    api.get(f"/videos/{ObjectId()}", expect=404)
    api.get("/videos/not-an-id", expect=404)


def test_tags_report_merged_hours_for_ready_videos(api, seeded):
    facets = api.get("/tags")["facets"]
    rows = {(f, r["name"]): r for f, rs in facets.items() for r in rs}

    for facet, name in [
        ("environment", "kitchen"),
        ("action", "scrubbing"),
        ("action", "folding"),
        ("object", "grill grate"),
    ]:
        expected = spans_where(lambda t, f=facet, n=name: n in t.get(f, []))
        seg, _, count = recount(expected)
        row = rows[(facet, name)]
        assert abs(row["segmentHours"] * 3600 - seg) < 0.05, (name, row, seg)
        assert row["videoCount"] == count, (name, row)

    # D (processing) is excluded: kitchen = A[0,25)+[30,45) + C[0,15) = 55 s, 2 videos
    assert abs(rows[("environment", "kitchen")]["segmentHours"] * 3600 - 55) < 0.05
    # sorted by hours desc; unused seed tags are still listed (status seed, 0 h)
    env_hours = [r["segmentHours"] for r in facets["environment"]]
    assert env_hours == sorted(env_hours, reverse=True)
    assert rows[("environment", "garage")]["segmentHours"] == 0


# ---------------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------------
def test_and_across_facets_requires_same_segment(api, seeded):
    res = api.post("/search", {"filters": {"environment": ["kitchen"], "action": ["scrubbing"]}})
    # C has kitchen and scrubbing but in different segments; D is not ready
    assert video_names(res, seeded) == ["A"]
    assert res["interpreted"]["filters"]["environment"] == ["kitchen"]
    assert_metrics(
        res, spans_where(lambda t: "kitchen" in t["environment"] and "scrubbing" in t["action"])
    )
    assert {s["start"] for s in res["results"][0]["segments"]} == {0, 10}


def test_or_within_facet(api, seeded):
    res = api.post("/search", {"filters": {"action": ["folding", "cutting"]}})
    assert set(video_names(res, seeded)) == {"B", "C"}
    assert_metrics(res, spans_where(lambda t: {"folding", "cutting"} & set(t["action"])))


def test_unknown_tag_name_expands_to_nearest_tag(api, seeded):
    res = api.post("/search", {"filters": {"action": ["scrub"]}})
    assert res["interpreted"]["filters"]["action"] == ["scrubbing"]
    assert set(video_names(res, seeded)) == {"A", "C"}
    assert_metrics(res, spans_where(lambda t: "scrubbing" in t["action"]))


def test_free_text_ranks_relevant_video_first(api, seeded):
    res = api.post("/search", {"q": "someone folding laundry"})
    assert video_names(res, seeded)[0] == "B"
    interp = res["interpreted"]
    # Tags read from free text only boost ranking; they are never hard filters (D17).
    assert interp["filters"]["action"] == [], interp
    assert "folding" in interp["boosts"]["action"], interp
    top = res["results"][0]["segments"][0]
    assert top["start"] in (0, 10) and top["caption"]
    # fused rank score <= 1, plus soft tag boost and the video coverage bonus
    assert 0 < res["results"][0]["score"] <= 1 + SOFT_TAG_BOOST + COVERAGE_WEIGHT


def test_free_text_combined_with_filter(api, seeded):
    res = api.post(
        "/search",
        {"filters": {"environment": ["kitchen"]}, "q": "rinsing the grate under running water"},
    )
    names = video_names(res, seeded)
    assert names and names[0] == "A" and "B" not in names
    assert res["results"][0]["segments"][0]["start"] == 30


def test_browse_all_paginates_newest_first(api, seeded):
    p1 = api.post("/search", {"page": 1, "pageSize": 2})
    p2 = api.post("/search", {"page": 2, "pageSize": 2})
    p3 = api.post("/search", {"page": 3, "pageSize": 2})
    assert p1["total"] == p2["total"] == 3
    assert video_names(p1, seeded) == ["C", "B"] and video_names(p2, seeded) == ["A"]
    assert p3["results"] == []
    assert_metrics(p1, spans_where(lambda t: True))


def test_filtered_pagination_is_consistent(api, seeded):
    body = {"filters": {"object": ["grill grate", "bed"]}}
    full = api.post("/search", body | {"pageSize": 50})
    pages = [api.post("/search", body | {"page": n, "pageSize": 1}) for n in (1, 2, 3, 4)]
    assert full["total"] == 3 and all(p["total"] == 3 for p in pages)
    assert [video_names(p, seeded) for p in pages] == [[n] for n in video_names(full, seeded)] + [
        []
    ]
    assert all(p["metrics"] == full["metrics"] for p in pages)
