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

The pipeline is triggered when the API pushes `{videoId}` onto `vsearch:jobs`. The worker pops jobs with BRPOP. A failed job is retried up to 3 times, then moved to `vsearch:jobs:failed` and the video is set to `failed` with the error.

1. **Probe:** `ffprobe` for duration, streams and audio. Rejects unsupported files.
2. **Window:** split into **15 s windows with a 5 s stride overlap** (configurable). Scene detection is not used because this footage has no cuts (see section 1).
3. **Frames:** take 1 frame every 2 s per window, scaled to 512 px on the long side. The middle frame becomes the segment thumbnail and is uploaded to S3.
4. **Speech gate and transcript:** run voice-activity detection on the window's audio. Only if speech is found, Gemini transcribes it. If the container already has a subtitle track, use that instead.
5. **Caption and tags:** `gemini-3.5-flash` gets the window's frames plus any transcript. It returns structured JSON (enforced by a response schema): `{caption, environment[], action[], object[]}`.
6. **Tag mapping:** map each raw tag to a canonical name, trying in order: exact name, then alias, then nearest tag-registry embedding in the same facet if similarity is at least τ. Anything still unmatched becomes a new `discovered` tag. Both the raw and the canonical tags are stored.
7. **Embed:** `gemini-embedding-2` embeds `caption + tags + transcript` at `EMBED_DIM`.
8. **Persist:** bulk-upsert segments (keyed by `videoId + start`, so re-running a job is safe), update `tags` stats, write `tagSummary`, set status to `ready`.

Every segment stores `pipelineVersion`, so a later backfill can find and redo segments made with an older model or prompt (see section 7).

---

## 5. Search and metrics

### Request
```
POST /search
{ "filters": { "environment": ["kitchen"], "action": ["scrubbing", "washing"] },
  "q": "grill grate", "page": 1, "pageSize": 10 }
```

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
4. **Result cap:** free-text queries consider at most **5,000 segments** (`$vectorSearch` limit; `numCandidates` 10,000, the Atlas maximum). **Hours for a free-text query therefore count at most 5,000 segments,** about 14 h of footage at a 10 s stride. Broader queries undercount. Tag-only queries have no cap.

### Ranking
- **Segment score:** reciprocal-rank fusion (k = 60) of the vector rank and the text (BM25 on caption and transcript) rank. Text matches only re-order the vector-matched set; they never add segments. Then **+0.3 × the share of the free-text tags the segment carries**. Fusion is computed in the API, which avoids depending on `$rankFusion` server support.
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

---

## 7. Future work (designed for, not built in v1)

### Search quality
- **Calibrate the vector cut-off on labelled data.** 0.76 was picked on 8 hand-written captions; there is no labelled real data yet. Needs a labelled set (time ranges per query, like `docs/integration-test-spec.md` section 1, at a larger scale), then pick the cut-off that maximises F1 over the labelled ranges. Re-tune whenever `pipelineVersion` changes, and consider an adaptive cut-off (an absolute floor plus a margin below the best score), since short queries score lower.
- **Opt-in "include related tags" for filter chips.** When switched on, a chip also brings in its neighbouring tags in the vocabulary (tag-to-tag embedding similarity around 0.85, e.g. "washing" also brings in "rinsing"), and the UI lists what was added ("also includes: rinsing"). Matching stays exact on that expanded tag list, so hours stay exact and explainable. Chips are deliberately not matched against segments by embedding similarity: that would make filter hours depend on an uncalibrated cut-off.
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
