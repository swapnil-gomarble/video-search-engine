# Video Search Engine

Search long videos by one or more tags (environments, actions, objects) combined with free text. Every query also reports how many **hours of matching footage** exist.

> Status: **design approved; prerequisites done (step 0); implementation starting.** This README is the working design doc. It records the problem statement, architecture, decisions (with reasons) and the build plan. Keep it in step with the code.

---

## 1. Problem statement

Users need to:

1. **Upload** videos, which can be very long, from a single-page web UI straight to S3.
2. **Search** videos by
   - one or more **tags** from fixed facets (e.g. `environment = kitchen` AND `action = scrubbing`), and
   - a **free-text** query (e.g. "someone folding clothes on a bed").
3. See results **ranked by relevance** and **paginated**, with the matching moments inside each video.
4. See **aggregate metrics** for every query: hours of matching footage, and hours and count of videos that contain it.

The tag vocabulary is **not closed**. New tags show up as more videos are processed, and the system has to handle that without a schema change.

### What the sample data tells us (`assignment_videos/`)

| File | Length | Video | Audio | Content |
|---|---|---|---|---|
| 1.mp4 | 2m29s | 640×360 h264 30fps | AAC | first-person, folding clothes on a bed |
| 2.mp4 | 1m19s | 640×360 h264 30fps | AAC | first-person, household task |
| 3.mp4 | 4m27s | 480×360 h264 30fps | AAC | first-person, scrubbing a grill grate in a kitchen sink |
| 4.mp4 | 0m51s | 640×360 h264 30fps | AAC | first-person, household task |

The design follows from these observations:

- **First-person video of hands doing tasks, filmed in one continuous shot.** This looks like data curation for embodied AI or robotics, which is why "hours available for a query" is the key metric.
- **No scene cuts**, so cut-based scene detection would return one segment per video. We use **fixed time windows** instead.
- **No subtitle tracks, and ambient audio with no narration.** Transcripts add little, so they are produced **only when speech is detected**. The visual content is the main signal.
- Production videos will be **much longer** (assumed up to about 2 h), so uploads must be multipart and processing must work per segment.

---

## 2. Architecture

```
┌──────────────────────┐   presign (multipart)   ┌──────────────────────┐
│  web/  (Next.js SPA) │ ──────────────────────▶ │  api/  (FastAPI)     │
│  - upload            │ ◀────────────────────── │  - /uploads/*        │
│  - search + filters  │      search / tags      │  - /search           │
│  - results + seek    │                         │  - /tags, /videos    │
└─────────┬────────────┘                         └───┬──────────┬───────┘
          │ PUT parts (presigned)                    │ LPUSH    │ query embed +
          ▼                                          ▼ job      │ query parsing
   ┌─────────────┐                            ┌────────────┐    ▼
   │  AWS S3     │ ◀──── GET video ────────── │ Redis queue│  Vertex AI (Gemini)
   │ ap-south-1  │ ──── PUT thumbs ─────────▶ │ (local)    │    ▲
   └─────────────┘                            └─────┬──────┘    │ caption, tags,
                                                    │ BRPOP     │ transcript, embed
                                              ┌─────▼──────────────┐
                                              │ worker/ (Python)   │
                                              │ ffprobe → windows →│
                                              │ frames → Gemini →  │
                                              │ tag mapping → embed│
                                              └─────┬──────────────┘
                                                    ▼
                                    ┌───────────────────────────────┐
                                    │ MongoDB Atlas (8.0)           │
                                    │ videos · segments · tags      │
                                    │ vector index + text index     │
                                    └───────────────────────────────┘
```

### Components

| Component | Tech | Responsibility |
|---|---|---|
| `web/` | Next.js (App Router), TypeScript | Single page. Upload with progress (multipart presigned PUTs), facet filters with hours per tag, free-text box, paginated results showing matched segments, player that jumps to the segment's timestamp, summary of hours. **UI only, no business logic.** |
| `api/` | Python, FastAPI | Upload presigning and completion, enqueueing jobs, the search endpoint (query parsing → filter → vector + text retrieval → fusion → grouping by video → hours), tag listing, video detail. |
| `worker/` | Python, ffmpeg, Redis consumer | The processing pipeline (section 4). One job per video; segments run concurrently inside a job. |
| Shared | `common/` Python package | Config, Mongo models and indexes, Gemini client, tag registry logic. Both `api` and `worker` use it, so the search side and the processing side can't drift apart. |

### Infrastructure and config

| Concern | Choice |
|---|---|
| Object storage | AWS S3 bucket `<s3-bucket>` (**ap-south-1**): private (all Block Public Access settings on), CORS allows GET/PUT/HEAD from `http://localhost:3000` and exposes `ETag` for multipart uploads. AWS profile `<aws-profile>` (SSO); the `default` profile's key is invalid. |
| AI | **Vertex AI**, GCP project `<gcp-project>`, gcloud Application Default Credentials. `gemini-3.5-flash` runs in **asia-south1**. `gemini-embedding-2` is **not served in asia-south1** (404, checked 2026-12-17), so embeddings use the **`global`** endpoint. Only caption text goes there; no frames. |
| Database | MongoDB Atlas 8.0, URI from `.env` (`DEV_RW_URL`). **Dedicated database `video_search`.** `DEV_DB` (`<shared-dev-db>`) is a shared dev database with more than 100 unrelated collections, so we don't write into it. |
| Queue | Local Redis 8.2 (`localhost:6379`). This instance is **shared** (other apps keep `chat:*` keys), so every key uses the `vsearch:` prefix. |

Environment variables (`.env`, never committed):

```
DEV_RW_URL=            # Atlas URI (existing)
VIDEO_DB=video_search  # dedicated DB for this project
AWS_REGION=ap-south-1
AWS_PROFILE=<aws-profile>
S3_BUCKET=<s3-bucket>
GCP_PROJECT=<gcp-project>
GEMINI_CAPTION_LOCATION=asia-south1
GEMINI_EMBED_LOCATION=global
GEMINI_CAPTION_MODEL=gemini-3.5-flash
GEMINI_EMBED_MODEL=gemini-embedding-2
EMBED_DIM=1536
REDIS_URL=redis://localhost:6379/0
REDIS_PREFIX=vsearch:
```

---

## 3. Data model (MongoDB)

### `videos`
```js
{ _id, filename, s3Key, sizeBytes, durationSec, width, height, fps, hasAudio,
  status: "uploading" | "uploaded" | "processing" | "ready" | "failed",
  error, segmentCount, pipelineVersion, createdAt, updatedAt,
  tagSummary: { environment: [{tagId, name, seconds}], action: [...], object: [...] } }
```

### `segments` (the unit of retrieval)
```js
{ _id, videoId, start, end, duration,            // seconds
  tags:   { environment: [..], action: [..], object: [..] },   // canonical names
  tagIds: [ObjectId],                            // flat list, used by the vector-index filter
  rawTags:{ environment: [..], action: [..], object: [..] },   // exactly what Gemini returned
  caption, transcript, hasSpeech,
  embedding: [1536 floats],                      // embedding of caption + tags + transcript
  thumbKey, pipelineVersion, createdAt }
```
Indexes:
- Atlas **vector index** on `embedding` (cosine), with filter fields `tagIds` and `videoId`.
- Atlas **Search (text) index** on `caption` and `transcript`.
- Ordinary indexes on `{videoId, start}` and `{tagIds}`.

### `tags` (registry: the vocabulary is open)
```js
{ _id, facet: "environment" | "action" | "object", name, aliases: [..],
  embedding, status: "seed" | "discovered", segmentSeconds, videoCount, createdAt }
```

---

## 4. Processing pipeline (worker)

One worker process takes one video at a time from the Redis queue and turns it into searchable 15 s segments. Code: `worker/src/vsearch_worker/` (`main.py` job loop, `pipeline.py` stages, `media.py` ffmpeg, `speech.py`, `caption.py`, `retry.py`).

```
Redis job → 0 job loop → 1 download + probe → 2 windows → 3 frames → 4 speech/transcripts
                                                                        │
          7 save ← 6 embed segments ← 5 caption + tags + thumbnail (8 windows in parallel)
```

| Stage | What happens | Gemini calls |
|---|---|---|
| **0. Job loop** | `BRPOP vsearch:jobs` → status `processing`, `attempts` + 1. On failure the job is re-queued (status back to `uploaded`, error kept); after 3 attempts: status `failed`, job copied to `vsearch:jobs:failed`. Ctrl-C/SIGTERM finishes the current video first. | none |
| **1. Download + probe** | Download the original from S3 to a temp dir; `ffprobe` for duration, size, fps, audio and subtitle streams. No video stream or no duration → `MediaError` → the job fails. | none |
| **2. Windows** | Fixed 15 s windows starting every 10 s (5 s overlap). Stops at the first window reaching the end, which is cut to the exact duration; a final piece under 1 s is merged into the previous window. 4.mp4 (51.5 s) → 0–15, 10–25, 20–35, 30–45, 40–51.5. No scene detection: first-person footage has no cuts. | none |
| **3. Frames** | One ffmpeg pass: a JPEG every 2 s, at most 512 px on the long side. Each window gets the 7–8 frames inside it. | none |
| **4. Speech and transcripts** (before any captioning) | Whole audio track → 16 kHz mono. Per window, webrtcvad checks for voice (≥ 30 % and ≥ 2 s voiced). Only those windows are transcribed; Gemini also confirms the speech is intelligible and gives its language. Transcripts are kept only if one language covers ≥ 60 % of the video's speech windows (background chatter comes back as a different language each time). A subtitle track, if present, is used instead. | 1 per window with speech |
| **5. Caption + tags + thumbnail** | One `gemini-3.5-flash` call per window with the frames, any transcript and the current vocabulary (top 150 tags per facet). Returns JSON `{caption, environment[≥1], action[≥1], object[]}`; missing fields are retried. Raw tags are mapped by the tag registry: exact name → alias → embedding similarity ≥ 0.92 (saved as an alias) → otherwise a new `discovered` tag. The frame nearest the window's middle is uploaded as the thumbnail. | 1 per window, plus 1 tag embedding call only for unseen tag words |
| **6. Embed segments** | One text per segment: caption, one line per facet with its tags, transcript. Embedded with `gemini-embedding-2` (1536 dims, 64 texts per call, normalised). | ≈ 1 per 64 segments |
| **7. Save** | Upsert segments by `(videoId, start)` (re-runs keep the same IDs), delete segments no longer produced, update the video (probe fields, `segmentCount`, `tagSummary`, `pipelineVersion`, status `ready`), recompute `segmentSeconds` and `videoCount` for every tag used now or before (always recomputed, never incremented). | none |

Gemini API failures (429, 5xx, timeouts; each call times out after 60 s) are retried up to 6 times with exponential backoff (`retry.py`).

**Example: 3.mp4, window 100–115 s**
- Frames at 100, 102 … 114 s. Speech check: 35 % voiced, 5.2 s, so the window is transcribed: "Voy a limpiar la segunda" (Spanish, kept because the video's speech is mostly Spanish).
- Caption call returns: *"A person rinses a black grill grate under the kitchen faucet. After turning off the water, they pick up a cleaning brush and a bottle of liquid soap."* with environment `kitchen`, action `rinses, picking up`, object `grill grate, faucet, brush, bottle`.
- Tag mapping: "rinses" isn't a known name, so it's embedded, matched to `rinsing` (≥ 0.92) and saved as an alias; the rest match exactly.
- Embedded text = caption + `environment: kitchen` / `action: picking up, rinsing` / `object: …` / `transcript: …`.
- Saved as one segment with `rawTags` (Gemini's words), `tags` and `tagIds` (canonical), the embedding and the thumbnail key.

**Cost:** 6 windows per video-minute → 6 caption calls, plus 1 transcription call per window with speech. Measured about 6 s of processing per video-minute; Gemini latency varies a lot.

**Known limits:** no checkpointing (a failure late in a long video redoes every window on retry); a video disappears from search while it is being reprocessed; the whole original file and its audio are loaded (see the downscaling item in section 7); a video with speech in only one window always passes the language check.

Every segment stores `pipelineVersion`, so a later backfill can find and redo segments made with an older model or prompt (see section 7).

---

## 5. Search and metrics

### Request
```
POST /search
{ "filters": { "environment": ["kitchen"], "action": ["scrubbing", "washing"] },
  "q": "grill grate", "page": 1, "pageSize": 10 }
```

### Step by step, with an example

Example: the **kitchen** chip plus the text **"rinsing under the running tap"**, run on the 4 samples. Code: `api/src/vsearch_api/search.py`, `query_parser.py`.

1. **Understand the request.**
   - The kitchen chip is a strict rule: only kitchen footage can match.
   - The text goes to Gemini once (`query_parser.py`), which spots known tags in it: `rinsing` and `faucet`. These are only ranking hints, never rules.
2. **Find searchable videos.** `db.videos.find({status: "ready"})` gives 1.mp4, 2.mp4, 3.mp4 and 4.mp4.
3. **Apply the chips.** The segment filter is
   ```js
   {$and: [{videoId: {$in: [ready ids]}}, {tagIds: {$in: [kitchenId]}}]}
   ```
   - Each chip facet adds one `tagIds` clause (OR inside a facet, AND across facets), all on the same segment.
   - 27 segments pass, all from 3.mp4.
4. **Check the meaning** (`$vectorSearch` on `segments_vector`, with the step 3 filter as its pre-filter).
   - The whole sentence is embedded and compared with each segment's embedding. Segments scoring ≥ 0.76 match.
   - 7 of the 27 match, e.g. 160–175 s (0.789) and 150–165 s (0.776); the lowest of the 27 scored 0.694.
   - These 7 are the matched set.
5. **Check the words** (`$search` on `segments_text`, same filter). A keyword (BM25) search over captions and transcripts finds 17 segments, which re-order the 7 matches. A second keyword search requires **every** query word (after stemming and stop words) and adds any segment it finds that step 4 missed; here it adds none.
6. **Order the matches.** Each match earns points from two ranked lists:
   - its rank by meaning (step 4) and its rank by words (step 5), combined with reciprocal-rank fusion: `1/(60+rank)` from each list, scaled so first place in both scores 1.0;
   - plus **0.3 × the share of the hint tags it carries**.

   | Segment | Rank by meaning | Rank by words (among the 7) | Fused points | Hint tags (rinsing, faucet) | **Final** |
   |---|---|---|---|---|---|
   | 150–165 s | 2 | 1 | 0.992 | both, +0.30 | **1.292** |
   | 210–225 s | 3 | 2 | 0.976 | both, +0.30 | 1.276 |
   | 100–115 s | 6 | 4 | 0.939 | both, +0.30 | 1.239 |
   | 130–145 s | 7 | 5 | 0.924 | both, +0.30 | 1.224 |
   | 160–175 s | **1** | 3 | 0.984 | neither, +0 | 0.984 |

   160–175 s had the closest meaning but carries neither hint tag, so it drops to fifth place. It stays in the results.
7. **Count the hours** over all 7 matches, merging overlaps so no second is counted twice:
   - 50–65 + 60–75 = 25 s; 100–115 = 15 s; 130–145 = 15 s; 150–165 + 160–175 = 25 s; 210–225 = 15 s
   - total **95 s of matching footage, in 1 video of 267 s**.
   - The same numbers are shown on every page.
8. **Group and show.**
   - Video score = best segment + 0.1 × the share of the video that matched: 1.292 + 0.1 × 95/267 = 1.327.
   - Videos are paginated. Each shows its top 5 segments (caption, tags, thumbnail, time range), fetched with one `db.segments.find({_id: {$in: […]}})`.
   - Video and thumbnail links are presigned S3 URLs, valid for 1 hour.

- **Chips only, no text:** steps 4–6 are replaced by `db.segments.find(<step 3 filter>)`. Every returned segment matches, its score is the share of the chip tags it carries, and the hours are exact (no cut-off, no cap).
- **Text only, no chips:** step 3 has only the ready-videos clause, so every segment of every video is checked by meaning.

### How a query is matched
There are two kinds of tags (D17):

| | Explicit filters (chips the user picks) | Tags read from the free text |
|---|---|---|
| Effect | **Hard filter:** segments without them are excluded | **Soft boost:** they only raise the ranking of segments that carry them |
| Rules | AND across facets, OR within a facet, all in the **same segment**. NOT is not supported in v1. | Never exclude anything |
| Why | The user chose them; hours must be exact and explainable | Gemini maps loosely to the vocabulary ("mixing" → "stirring"), and one wrong guess would hide the right video |

1. **Map filter names onto tags:** exact name or alias first, then the nearest registry tags (similarity ≥ 0.88, up to 3). A name with no close tag (a dynamic tag the registry has never seen) is searched semantically instead of being used as a filter.
2. **Parse the free text:** one Gemini call (temperature 0, JSON schema, cached) turns `q` into facet tags, which become boosts, and a short leftover phrase, shown to the user.
3. **Matched set:**
   - **No free text:** every segment of a ready video that passes the explicit filters.
   - **With free text:** the **full query** is embedded. Leftover fragments embed poorly on their own: "laundry" alone scores 0.65 against the right caption. A segment matches if it passes the explicit filters (a `$vectorSearch` pre-filter) and its vector score is **≥ 0.76**. Atlas reports cosine as (1+cos)/2, so this is cos ≈ 0.52.
   - The cut-off is what gives semantic search a defined matched set, which makes the hours figure exact. It was chosen on hand-written captions (calibrating it is future work, section 7).
   - **Plus every segment whose caption or transcript contains every query word** (Atlas Search `matchCriteria: "all"`, `lucene.english`, same pre-filter, at most 5,000). Short queries embed weakly: "yellow sponge" scored 0.752 against a caption containing exactly those words, just under the cut-off (D19). These segments count in the hours like any other match.
4. **Result cap:** free-text queries consider at most **5,000 segments** (`$vectorSearch` limit; `numCandidates` 10,000, the Atlas maximum). **Hours for a free-text query therefore count at most 5,000 segments,** about 14 h of footage at a 10 s stride. Broader queries undercount. Tag-only queries have no cap.

### Ranking
- **Segment score:** reciprocal-rank fusion (k = 60) of the vector rank and the text (BM25 on caption and transcript) rank, over the matched set. A segment added only by the every-word keyword match has no vector rank, so it scores from its text rank alone and sits below segments that match by meaning too. Then **+0.3 × the share of the free-text tags the segment carries**. Fusion is computed in the API, which avoids depending on `$rankFusion` server support.
- **Tag-only queries:** segment score = share of the requested tags the segment carries.
- **Video score:** best segment score + 0.1 × the share of the video that matches.
- Paginated by video. Each video card lists its top matching segments with timestamps.

### Metrics (whole matched set, not the current page)
- **Matching segment hours:** union of matched segment intervals per video (overlapping windows merged, so nothing is double-counted), summed.
- **Matching video hours:** count and total length of distinct videos with at least one matched segment.
- `GET /tags` returns segment hours per tag for the filter sidebar.

### Response
```json
{ "metrics": { "segmentHours": 1.42, "videoHours": 6.10, "videoCount": 4 },
  "page": 1, "pageSize": 10, "total": 4,
  "interpreted": { "filters": { "environment": ["kitchen"], "action": [], "object": [] },
                   "boosts":  { "environment": [], "action": ["rinsing"], "object": ["faucet"] },
                   "residual": "under the running tap" },
  "results": [ { "video": { "id": "...", "filename": "3.mp4", "durationSec": 267, "url": "<presigned>" },
                 "score": 0.83,
                 "segments": [ { "start": 30, "end": 45, "score": 0.91, "caption": "...", "tags": {...}, "thumbUrl": "..." } ] } ] }
```

---

## 6. Decisions log

| # | Decision | Why | Alternatives rejected |
|---|---|---|---|
| D1 | **Segments are the unit of retrieval**, not whole videos | Long videos match a query for only part of their length. Video-level tags make both ranking and hours wrong. | Video-level tags and embeddings |
| D2 | **Hours = merged matching segment time + matching video time** | Segment time is the real amount of footage. Video time shows how many sources it comes from. Both are needed for curation. | Only one of the two |
| D3 | **Tags must co-occur in the same segment**; AND across facets, OR within a facet | "kitchen + scrubbing" should mean scrubbing *in* a kitchen | Anywhere in the video |
| D4 | **Fixed facets** (`environment`, `action`, `object`) with an **open vocabulary** inside each | Fixed facets keep filters predictable. Open values handle new content. | Free-form tags with no facets |
| D5 | **Caption first, then text embedding** (`gemini-3.5-flash` → `gemini-embedding-2`) | Text queries match captions well; tags come out of the same call; results are explainable; cost is controlled | Native video embeddings (harder to explain, no tags). Can be added later in the same vector space because Embedding 2 is multimodal. |
| D6 | **Fixed windows** (15 s / 5 s stride) rather than scene detection | First-person footage has no cuts | PySceneDetect |
| D7 | **Transcript only when speech is detected** | Sample audio is ambient; avoids wasted model calls | Always transcribe |
| D8 | **Tag registry with alias and embedding matching** | Keeps "washing", "cleaning" and "scrubbing" from splitting the filters and the hours | Store raw model tags |
| D9 | **FastAPI owns search; Next.js is UI only** | One language for all Gemini, Mongo and tag logic, shared with the worker | Next.js API routes duplicating the Python logic |
| D10 | **Local Redis list queue** (BRPOP, retries, failed list) | Simple and enough for v1. The workflow engine is deferred. | S3 events → SQS; Temporal / Step Functions |
| D11 | **Dedicated `video_search` DB; `vsearch:` Redis prefix** | Both the Atlas dev DB and local Redis are shared with other apps | Writing into `<shared-dev-db>` |
| D12 | **Multipart presigned upload** | Single PUT caps at 5 GB and can't resume | Single presigned PUT |
| D13 | **Fusion done in the app (RRF)** | Keeps us independent of `$rankFusion` availability on the cluster | `$rankFusion` |
| D14 | **Vertex AI in project `<gcp-project>`, APAC regions** | Your decision; keeps data in region | AI Studio API key |
| D15 | **Each model has its own location setting; embeddings on `global`** | `gemini-embedding-2` isn't served in asia-south1. Only text is sent to `global`. Keeps the multimodal upgrade path (D5). | `gemini-embedding-001` in asia-south1 (text-only; adding frame embeddings later would mean re-embedding everything) |
| D16 | **New dedicated private S3 bucket** | Keeps project videos apart from company buckets; CORS limited to the local web origin | Reusing `<existing-shared-bucket>` under a prefix |
| D17 | **Explicit filters are hard, tags read from free text are soft boosts** | Gemini maps query words to the nearest known tag ("mixing" → "stirring"). Used as a filter, one wrong guess removed the right video ("mixing cement at a construction site" returned nothing). As a boost it can only help ranking. | Parsed tags as hard filters (v0) |
| D18 | **Free-text result cap 5,000 segments** | Bounds query cost. Hours for very broad free-text queries undercount beyond about 14 h of footage; tag-only queries are exact. | 1,000 (too low: about 3 h); paging through all vector results |
| D19 | **Free-text matched set = vector score ≥ 0.76 OR every query word in the caption/transcript** | Short queries embed weakly: "yellow sponge" (0.752) and "white bowl" (0.744) missed the cut-off and returned nothing although a caption contained exactly those words. Requiring every word keeps keyword hits precise. | Lowering the cut-off to about 0.73 (adds loosely related segments to every query); exact phrase match (misses reordered words) |

---

## 7. Future work (designed for, not built in v1)

### Search quality
- **Calibrate the vector cut-off on labelled data.** 0.76 was picked on 8 hand-written captions; there is no labelled real data yet. Needs a labelled set (time ranges per query, like `docs/integration-test-spec.md` section 1, at a larger scale), then pick the cut-off that maximises F1 over the labelled ranges. Re-tune whenever `pipelineVersion` changes, and consider an adaptive cut-off (an absolute floor plus a margin below the best score), since short queries score lower.
- **Opt-in "include related tags" for filter chips.** When switched on, a chip also brings in its neighbouring tags in the vocabulary (tag-to-tag embedding similarity around 0.85, e.g. "washing" also brings in "rinsing"), and the UI lists what was added ("also includes: rinsing"). Matching stays exact on that expanded tag list, so hours stay exact and explainable. Chips are deliberately not matched against segments by embedding similarity: that would make filter hours depend on an uncalibrated cut-off.
- **Send Gemini only the relevant tags.** Both prompts (query parsing and captioning) list known tags, capped at 150 per facet. Past that cap some tags are never offered: today the query parser takes the first 150 in database order, so newer tags are the ones dropped. Instead, first find the ~30 tags per facet closest in meaning to the query (or to the window's draft caption), using the tag embeddings already stored in `tags`, and send only those. The prompt stays short however many tags exist, and every tag stays reachable.
- **Hierarchical tags** (cleaning → scrubbing, washing, rinsing), so a broad word reaches its narrower tags without lowering the alias threshold.
- **Second-stage reranker** (a cross-encoder or Gemini judging the top segments), and server-side `$rankFusion` once the cluster supports it.
- **Lift the 5,000-segment cap** for free-text hours: page through vector results, or count exact hours offline for saved queries.
- NOT filters and filtering on video-level attributes (duration, upload date, resolution).

### Processing cost, size and speed
- **Downscale and pre-process right after upload**, before analysis:
  - transcode an **analysis copy** (e.g. 360p, low bitrate, H.264) plus **16 kHz mono audio**; the worker downloads and reads only these, never the original
  - transcode a **web playback copy** (720p H.264 with `faststart`, or HLS) plus a poster frame, so browsers can play any upload codec (e.g. HEVC) and stream quickly
  - move originals to a cheaper S3 storage class (Infrequent Access or Glacier) after processing
  - expected savings: transfer and storage size, ffmpeg time, and Gemini image tokens (also send frames at low `media_resolution`)
- **Skip near-duplicate frames** (static scenes) and merge windows whose frames barely change, to cut caption calls.
- **Gemini Batch API** for non-urgent backfills, which is cheaper, and context caching for the shared prompt.
- **Adaptive segmentation:** place window boundaries at content changes (change-points in frame embeddings) instead of every 10 s, and merge neighbouring windows with the same tags into longer "moments" for display.
- **Workflow engine** (Temporal, Step Functions or similar) to scale each step (pre-process, windowing, transcription, captioning, embedding) separately, with per-step monitoring, retries and cost per video-hour.

### Tags
- **Re-tagging and new-tag workflow.** v1 already stores what this needs: `rawTags`, `pipelineVersion`, and the `discovered` tag status (see `docs/retagging-brainstorm.md`). Later work:
  - review and promote discovered tags, and merge duplicates
  - a backfill job that re-tags segments with an old `pipelineVersion`
  - re-mapping raw tags whenever a tag is merged or renamed
- **Native visual embeddings** (frames embedded with `gemini-embedding-2` into the same vector space) alongside caption embeddings.
- **Speech:** a per-video speech label and better single-window false positives; translate non-English transcripts so English queries can find them.

### Product and operations
- **Dataset export:** export the matched set of a query as a clip manifest (video, start, end, tags), and save queries as dataset snapshots with frozen hours. This is the main use for the hours metric.
- Auth, multiple tenants, deleting videos, a re-processing UI.
- **S3 cleanup of unfinished multipart uploads:** add a bucket lifecycle rule (`AbortIncompleteMultipartUpload` after about 1 day). If the browser closes mid-upload and never calls `/abort`, the uploaded parts otherwise stay in the bucket, invisible and still billed. A sweep for videos stuck in `uploading` should mark them `failed` too.
- **Observability:** queue depth, per-step latency, Gemini error rates and cost per processed hour.

---

## 8. Test strategy

**Principle:** few unit tests, and only on core logic. Most of the effort goes into **integration tests against real infrastructure** (Atlas, Redis, S3, Vertex).

| Level | What | How |
|---|---|---|
| Unit (only core logic) | Interval merging for hours, tag registry matching, ranking fusion and grouping, window maths | `pytest`, no network |
| Integration: pipeline | Enqueue the 4 sample videos → worker processes them → assert on the stored data | Every video reaches `ready`; segment count and duration match ffprobe; segments have caption, tags and embedding; thumbnails exist in S3; re-running a job doesn't create duplicates; a corrupt file ends up `failed` and on the failed list |
| Integration: API | Real HTTP calls to the FastAPI app against the processed samples | Presign → upload → complete → video queued; `/tags` hours add up; `/search` filters (AND/OR, same segment), free text and pagination; metrics match an independent recount |
| Retrieval quality | About 8 hand-labelled **golden queries** over the samples with expected videos and time ranges | Report precision@k and hours error; must not get worse between pipeline versions |
| UI | Upload → processing → search → seek | Manual browser run |

Integration tests use a separate database (`VIDEO_DB=video_search_test`), a separate Redis prefix (`vsearch:test:`) and a `test/` prefix in S3, and they clean up afterwards. Run them with `uv run pytest -m integration`.

## 9. Build plan

- [x] **0. Prerequisites:** bucket created with CORS; Vertex models checked (see D15); ADC login done; env vars added; `git init` with `.gitignore`.
- [ ] **1. Scaffold:** `api/`, `worker/`, `common/`, `web/`, `.env.example`, `.gitignore`, uv workspace.
- [ ] **2. Mongo:** collections, ordinary indexes, Atlas vector and Search index definitions, script to seed the starter tag list.
- [ ] **3. Worker media:** ffprobe, windowing, frame sampling, thumbnails (unit-tested).
- [ ] **4. Worker AI:** speech gate and transcript, Gemini caption and tags with a response schema, tag mapping, embeddings.
- [ ] **5. Worker runtime:** Redis consumer, status changes, retries and failed list. Run on the 4 samples.
- [ ] **6. API:** multipart presign and complete, `/tags`, `/search` with hours, `/videos/{id}`. Golden-query tests.
- [ ] **7. Web:** upload flow, filters and free text, results with segments and seek, hours summary.
- [ ] **8. Verify and document:** end-to-end run, golden-query report, update this README.

## 10. Open items

- **Video length:** assumed up to about 2 h. Revisit the upload part size and worker concurrency if videos are much longer.
- **CORS origin:** only `http://localhost:3000` today. Add any deployed origin when there is one.
