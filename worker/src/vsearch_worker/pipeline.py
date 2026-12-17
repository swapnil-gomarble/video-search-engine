"""process_video: S3 video -> segments with captions, canonical tags and embeddings."""

import logging
import tempfile
import threading
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from bson import ObjectId
from pymongo import UpdateOne
from pymongo.database import Database
from vsearch_common.config import get_settings
from vsearch_common.db import SEGMENTS, TAGS, VIDEOS, get_db
from vsearch_common.gemini import embed_documents, embed_tags
from vsearch_common.intervals import covered_seconds
from vsearch_common.models import FACETS, Facet, FacetTags, Segment, Tag, VideoStatus, utcnow
from vsearch_common.s3 import get_s3, thumb_key
from vsearch_common.tags import TagRegistry

from . import media, speech
from .caption import caption_window
from .retry import with_retry

log = logging.getLogger(__name__)

WINDOW_WORKERS = 8
VOCAB_PER_FACET = 150  # cap the vocabulary sent in each caption prompt


@dataclass
class WindowResult:
    start: float
    end: float
    caption: str
    raw: dict[Facet, list[str]]
    canonical: dict[Facet, list[Tag]]
    transcript: str
    has_speech: bool
    thumb_key: str


def embedding_text(caption: str, tags: dict[Facet, list[str]], transcript: str) -> str:
    lines = [caption] + [f"{f.value}: {', '.join(tags.get(f, []))}" for f in FACETS]
    if transcript:
        lines.append(f"transcript: {transcript}")
    return "\n".join(lines)


def _vocab(registry: TagRegistry) -> dict[Facet, list[str]]:
    out: dict[Facet, list[str]] = {}
    for f in FACETS:
        tags = sorted(registry.all(f), key=lambda t: -t.segment_seconds)[:VOCAB_PER_FACET]
        out[f] = [t.name for t in tags]
    return out


def _subtitle_text(cues: list[tuple[float, float, str]], start: float, end: float) -> str:
    return " ".join(text for a, b, text in cues if a < end and b > start)


def process_video(video_id: str | ObjectId, db: Database | None = None) -> int:
    """Process one video end to end. Returns the number of segments written.

    Idempotent: segments are upserted by (videoId, start) and stale ones are removed.
    Status transitions to `processing`/`failed` are owned by the caller (main loop); this
    function sets `ready` on success.
    """
    s = get_settings()
    db = get_db() if db is None else db
    vid = ObjectId(video_id)
    video = db[VIDEOS].find_one({"_id": vid})
    if video is None:
        raise LookupError(f"video {vid} not found")

    with tempfile.TemporaryDirectory(prefix=f"vsearch-{vid}-") as tmp:
        tmpdir = Path(tmp)
        src = tmpdir / ("source" + Path(video["s3Key"]).suffix)
        get_s3().download_file(s.s3_bucket, video["s3Key"], str(src))

        info = media.probe(src)
        wins = media.windows(info.duration, s.window_sec, s.stride_sec)
        frames = media.extract_frames(src, tmpdir / "frames", s.frame_every_sec, s.frame_max_side)
        pcm = b""
        if info.has_audio:
            try:
                pcm = media.extract_audio_pcm(src)
            except media.MediaError as exc:
                log.warning("video %s: audio unreadable, treating as silent (%s)", vid, exc)
        cues = media.extract_subtitles(src) if info.has_subtitles else []

        registry = TagRegistry(
            db, lambda texts: with_retry(lambda: embed_tags(texts), "embed tags")
        )
        vocab = _vocab(registry)
        log.info(
            "video %s: %.1fs, %d windows, %d frames", vid, info.duration, len(wins), len(frames)
        )

        done = 0
        done_lock = threading.Lock()

        def window_transcript(start: float, end: float) -> speech.Transcript:
            window_pcm = media.pcm_slice(pcm, start, end)
            if window_pcm and speech.has_speech(window_pcm):
                return speech.transcribe(window_pcm)
            return speech.Transcript()

        # Stage 1: transcripts. Subtitle tracks are trusted as-is; model transcripts are
        # filtered for language consistency across the whole video before any of them is
        # shown to the captioner, so made-up speech cannot steer captions or tags.
        if cues:
            transcripts = [_subtitle_text(cues, a, b) for a, b in wins]
        else:
            with ThreadPoolExecutor(max_workers=WINDOW_WORKERS) as pool:
                raw = list(pool.map(lambda w: window_transcript(*w), wins))
            transcripts = [t.text for t in speech.consistent_transcripts(raw)]
            log.info(
                "video %s: speech in %d windows, %d kept after language check",
                vid,
                sum(map(bool, raw)),
                sum(map(bool, transcripts)),
            )

        def run_window(start: float, end: float, transcript: str) -> WindowResult:
            nonlocal done
            win_frames = media.frames_for_window(frames, start, end)
            cap = caption_window(win_frames, start, end, transcript, vocab)
            canonical = {f: registry.resolve(f, cap.tags.get(f, [])) for f in FACETS}

            key = thumb_key(str(vid), start)
            thumb = media.nearest_frame(win_frames, (start + end) / 2)
            get_s3().upload_file(
                str(thumb.path), s.s3_bucket, key, ExtraArgs={"ContentType": "image/jpeg"}
            )
            with done_lock:
                done += 1
                log.info("video %s: window %d/%d done", vid, done, len(wins))
            # has_speech means words were actually recovered, not just that VAD fired on
            # ambient noise.
            return WindowResult(
                start, end, cap.caption, cap.tags, canonical, transcript, bool(transcript), key
            )

        results: list[WindowResult] = []
        with ThreadPoolExecutor(max_workers=WINDOW_WORKERS) as pool:
            futures = [
                pool.submit(run_window, a, b, t)
                for (a, b), t in zip(wins, transcripts, strict=True)
            ]
            for fut in as_completed(futures):
                results.append(fut.result())  # first failure aborts the job (retried by caller)
        results.sort(key=lambda r: r.start)

    names = [{f: [t.name for t in r.canonical[f]] for f in FACETS} for r in results]
    texts = [
        embedding_text(r.caption, n, r.transcript) for r, n in zip(results, names, strict=True)
    ]
    vectors: np.ndarray = with_retry(lambda: embed_documents(texts), "embed segments")

    previous_tag_ids = set(db[SEGMENTS].distinct("tagIds", {"videoId": vid}))
    ops = []
    for r, n, vec in zip(results, names, vectors, strict=True):
        seg = Segment(
            video_id=vid,
            start=r.start,
            end=r.end,
            duration=r.end - r.start,
            tags=FacetTags(**{f.value: n[f] for f in FACETS}),
            tag_ids=list(dict.fromkeys(t.id for f in FACETS for t in r.canonical[f])),
            raw_tags=FacetTags(**{f.value: r.raw.get(f, []) for f in FACETS}),
            caption=r.caption,
            transcript=r.transcript,
            has_speech=r.has_speech,
            embedding=vec.tolist(),
            thumb_key=r.thumb_key,
            pipeline_version=s.pipeline_version,
        ).model_dump(by_alias=True)
        insert_only = {"_id": seg.pop("_id"), "createdAt": seg.pop("createdAt")}
        ops.append(
            UpdateOne(
                {"videoId": vid, "start": r.start},
                {"$set": seg, "$setOnInsert": insert_only},
                upsert=True,
            )
        )
    if ops:
        db[SEGMENTS].bulk_write(ops, ordered=False)
    db[SEGMENTS].delete_many({"videoId": vid, "start": {"$nin": [r.start for r in results]}})

    db[VIDEOS].update_one(
        {"_id": vid},
        {
            "$set": {
                "durationSec": info.duration,
                "width": info.width,
                "height": info.height,
                "fps": info.fps,
                "hasAudio": info.has_audio,
                "segmentCount": len(results),
                "tagSummary": tag_summary(results),
                "pipelineVersion": s.pipeline_version,
                "status": VideoStatus.ready.value,
                "error": None,
                "updatedAt": utcnow(),
            }
        },
    )
    touched = previous_tag_ids | {t.id for r in results for f in FACETS for t in r.canonical[f]}
    refresh_tag_stats(db, touched)
    log.info("video %s: ready, %d segments", vid, len(results))
    return len(results)


def tag_summary(results: list[WindowResult]) -> dict:
    """Per facet: [{tagId, name, seconds}] with overlapping windows merged, longest first."""
    spans: dict[tuple[Facet, ObjectId, str], list[tuple[float, float]]] = defaultdict(list)
    for r in results:
        for f in FACETS:
            for t in r.canonical[f]:
                spans[(f, t.id, t.name)].append((r.start, r.end))
    out: dict[str, list[dict]] = {f.value: [] for f in FACETS}
    for (f, tid, name), iv in spans.items():
        out[f.value].append({"tagId": tid, "name": name, "seconds": covered_seconds(iv)})
    for entries in out.values():
        entries.sort(key=lambda x: -x["seconds"])
    return out


def refresh_tag_stats(db: Database, tag_ids: set[ObjectId]) -> None:
    """Recompute segmentSeconds / videoCount for the given tags from `segments`."""
    if not tag_ids:
        return
    ids = list(tag_ids)
    spans: dict[ObjectId, dict[ObjectId, list[tuple[float, float]]]] = defaultdict(
        lambda: defaultdict(list)
    )
    cursor = db[SEGMENTS].aggregate(
        [
            {"$match": {"tagIds": {"$in": ids}}},
            {"$project": {"videoId": 1, "start": 1, "end": 1, "tagIds": 1}},
            {"$unwind": "$tagIds"},
            {"$match": {"tagIds": {"$in": ids}}},
        ]
    )
    for d in cursor:
        spans[d["tagIds"]][d["videoId"]].append((d["start"], d["end"]))
    ops = []
    for tid in ids:
        per_video = spans.get(tid, {})
        seconds = sum(covered_seconds(iv) for iv in per_video.values())
        ops.append(
            UpdateOne(
                {"_id": tid},
                {"$set": {"segmentSeconds": seconds, "videoCount": len(per_video)}},
            )
        )
    db[TAGS].bulk_write(ops, ordered=False)
