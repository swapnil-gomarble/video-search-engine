# Integration test specification

Status: draft for review. Expands README section 8. Tests hit real Atlas, Redis, S3 and Vertex
and run with `uv run pytest -m integration`.

## 0. Principles

- **Two kinds of assertion.**
  - **Exact** where the system is deterministic: windowing, metadata, idempotency, the AND/OR
    filter rules, pagination and hours arithmetic. Search-logic tests use **hand-built fixture
    segments** written directly to Mongo, with no Gemini, so expected results are known exactly (section 4).
  - **Tolerant** where Gemini is involved: tags, captions and free-text ranking on the real
    samples. These check that an accepted value is present, rank-1 video, overlap with a
    labelled time range, and hours within a band (sections 3 and 5).
- **Process once per session.** A session fixture uploads and processes the 4 samples once
  (55 caption calls), and every test reads that snapshot. Gemini runs at temperature 0.
- **Isolation.** `VIDEO_DB=video_search_test`, `REDIS_PREFIX=vsearch:test:`, S3 prefix
  `test/<run-id>/`. Teardown deletes the run's documents, keys and objects. Keep the test DB
  between runs: building Atlas search indexes takes minutes.
- **Eventual consistency.** Atlas Search and Vector Search don't read your own writes. After
  any write, a helper `wait_search_synced(expected_count)` polls `$search` / `$vectorSearch`
  until it sees the new documents (timeout 60 s). Never `sleep`.
- **Independent recount.** Hours are checked against a second implementation in the test
  helpers (a per-second bitmap), not `vsearch_common.intervals`, so a bug in one doesn't hide the same bug in the other.

## 1. Ground truth: the sample videos

Facts measured with ffprobe and checked by looking at frame grids taken every 5 s
(2026-12-17). Time ranges are approximate (±5 s), fine for 15 s windows.

| Video | Duration (s) | Size | Setting | What happens |
|---|---|---|---|---|
| 1.mp4 | 148.77 | 640×360 | **bedroom**, indoor, home | Folding laundry on a bed, then spreading and smoothing a bedsheet, then arranging pillows |
| 2.mp4 | 79.07 | 640×360 | **factory / processing unit**, indoor | Workers picking and sorting small white items from water-filled steel troughs into bowls and baskets. The item looks like silkworm cocoons (not certain). |
| 3.mp4 | 267.43 | 480×360 | **outdoor grill** (0–8 s), then **kitchen sink** | Lifting a grill grate off a barbecue, then rinsing and scrubbing it in a sink with a brush and dish soap, then washing and drying hands |
| 4.mp4 | 51.47 | 640×360 | **construction site**, indoor, under a slab held up by bamboo props | Hoeing and mixing cement mortar on the floor, then scooping it into a metal pan |

Total footage: 546.74 s = **0.15187 h**. All four are continuous first-person shots with audio.

### Timeline labels (used by the golden queries)

| Video | Range (s) | Environment | Action | Objects |
|---|---|---|---|---|
| 1 | 0–65 | bedroom | folding | clothes, towel, bed, pillow |
| 1 | 65–80 | bedroom | folding | blanket, bed |
| 1 | 80–120 | bedroom | spreading, smoothing (making the bed) | bedsheet, bed |
| 1 | 120–149 | bedroom | placing, arranging | pillow, bed |
| 2 | 0–79 | factory | sorting, picking | cocoons (or similar), water trough, bowl, basket |
| 3 | 0–8 | outdoor | lifting, removing | grill, grill grate |
| 3 | 8–50 | kitchen | rinsing, washing | grill grate, sink, faucet, tongs |
| 3 | 50–245 | kitchen | scrubbing, alternating with rinsing | grill grate, brush, dish soap, sink, faucet, sponge |
| 3 | 245–267 | kitchen | washing hands, drying hands | towel, sink, faucet |
| 4 | 0–30 | construction site | mixing, hoeing, digging | cement / mortar, hoe |
| 4 | 30–51 | construction site | scooping, shoveling | mortar, metal pan, hoe, cement bags |

Speech: **not yet labelled.** Someone must listen before `hasSpeech` is asserted. 2.mp4
(factory, mean −19 dB) is the most likely to contain voices.

### Accepted canonical tags

Gemini's wording varies, so a test passes if **any** tag in the accepted set appears, after mapping:

```yaml
accepted:
  v1: {environment: [bedroom], action: [folding], object: [clothes, towel, bed, bedsheet, pillow]}
  v2: {environment: [factory, processing unit, workshop, industrial], action: [sorting, picking up]}
  v3: {environment: [kitchen], action: [scrubbing, washing, rinsing], object: [grill grate, sink, brush]}
  v4: {environment: [construction site, building site], action: [mixing, digging, shoveling]}
```

Environments for v2 and v4 aren't seed tags, so they are expected to show up as **discovered** tags (test P7).

## 2. Window rule and expected segments

Windows start every 10 s (`STRIDE_SEC`) and run 15 s (`WINDOW_SEC`); the last window ends at
the video's duration. **Proposed rule, to confirm in build step 3:** skip a window whose start
`s` satisfies `s + 5 ≥ duration`, because the previous window already reaches the end.

| Video | Window starts | Count | Last window |
|---|---|---|---|
| 1 | 0, 10 … 140 | 15 | 140–148.77 |
| 2 | 0, 10 … 70 | 8 | 70–79.07 |
| 3 | 0, 10 … 260 | 27 | 260–267.43 |
| 4 | 0, 10 … 40 (50 skipped) | 5 | 40–51.47 |
| **Total** | | **55** | |

## 3. Pipeline tests (worker, real samples)

| ID | Scenario | Expected |
|---|---|---|
| P1 | Upload and enqueue all 4; run the worker until the queue is empty | Every video has status `ready` within 10 min; `error` is null; `attempts` = 1 |
| P2 | Metadata | `durationSec` matches the table (±0.05 s); width and height match (3.mp4 is 480×360); `fps` ≈ 30; `hasAudio` = true |
| P3 | Segments | Counts match section 2 exactly; `segmentCount` on the video is the same number; `start` values exact; `end − start = duration`; union of intervals = `[0, durationSec]` |
| P4 | Content of every segment | `caption` not empty; ≥ 1 environment and ≥ 1 action tag; `rawTags` not empty; `embedding` has 1536 numbers with unit norm (±1e-3); `pipelineVersion` = current; `thumbKey` exists in S3 (HEAD returns 200, `image/jpeg`) |
| P5 | Tag integrity | Every `tagIds` entry exists in `tags`, and its facet and name match `tags.<facet>`; no duplicate ids in a segment |
| P6 | Tag stats | For each tag, `segmentSeconds` = recounted union of its segments' intervals; `videoCount` = recounted distinct videos; each video's `tagSummary.<facet>[].seconds` = recount and ≤ `durationSec` |
| P7 | Discovered tags | ≥ 1 environment tag with status `discovered` is referenced by segments of v2 or v4; no seed tag changed status |
| P8 | Content check (tolerant) | For each video, ≥ 70% of segments inside the labelled ranges carry an accepted environment tag; v3 has ≥ 1 caption mentioning "grill" or "grate"; v1 has ≥ 1 segment overlapping 0–65 tagged `folding` |
| P9 | Idempotency | Enqueue v3 again and run: segment count and `_id`s unchanged; `tags.videoCount` and `segmentSeconds` **unchanged** (catches double counting); no new tags |
| P10 | Corrupt file | Upload 1 MB of random bytes named `bad.mp4` and enqueue: after 3 attempts status `failed`, `error` set, one entry on `vsearch:test:jobs:failed`, zero segments |
| P11 | Two workers at once | Run 2 workers on v2 and v4 together: no `DuplicateKeyError` escapes; each (facet, name) appears once in `tags` |
| P12 | Concurrent resolve | Two workers resolve the same new raw tag at the same moment: one tag is created, and both segments point to the same id |

## 4. Search logic tests (fixture segments, exact)

Write these documents directly to `segments` with known tags. Use the real stored embedding of
a fixed sentence, or reuse one sample segment's embedding with each fixture's tag set. **No Gemini calls.**

```yaml
# video FA: 100 s, FB: 60 s, FC: 30 s
FA: [{0,15: [kitchen | scrubbing | sink]}, {10,25: [kitchen | scrubbing,rinsing | sink]},
     {20,35: [kitchen | rinsing | faucet]}, {60,75: [bedroom | folding | towel]}]
FB: [{0,15: [kitchen | washing | dishes]}, {40,55: [kitchen | folding | towel]}]
FC: [{0,15: [garage | sweeping | broom]}]
```

| ID | Request (filters only, no `q`) | Expected results | Expected metrics |
|---|---|---|---|
| S1 | env=[kitchen] | FA, FB | segmentHours = (35 + 15 + 15)/3600; videoCount = 2; videoHours = 160/3600 |
| S2 | env=[kitchen], action=[scrubbing] | FA only; segments 0–15 and 10–25 | segment seconds = 25 (overlap 10–15 counted once) |
| S3 | action=[scrubbing, washing] (OR within facet) | FA, FB | 25 + 15 = 40 s |
| S4 | env=[kitchen], action=[folding] | FB only (40–55). **Not FA**: in FA, kitchen and folding are never in the same segment | 15 s |
| S5 | env=[bedroom], object=[sink] | none, `total` = 0 | all metrics 0 |
| S6 | env=[kitchen], action=[scrubbing, rinsing], object=[faucet] | FA 20–35 only | 15 s |
| S7 | env=[kitchen], pageSize=1, pages 1, 2 and 3 | page 1 and page 2 each hold one different video; page 3 is empty; `total` = 2 | **identical metrics on every page** |
| S8 | Unknown tag: env=[nonexistent zzz] | no results, no error (empty result or a clear 400; pick one and fix it) | 0 |
| S9 | Merged tag (once re-tagging exists): merge `rinsing` into `washing`, then action=[washing] | FA (10–25, 20–35) and FB | 25 + 15 s; **zero Vertex calls** (count calls with a wrapped client) |

## 5. Golden queries (real samples, tolerant)

Pass criteria: `rank1` is the top video; `must_not` videos are absent from the results;
`top_segment_overlaps` means the top segment of the rank-1 video overlaps that range;
`hours` is a band for `metrics.segmentHours`.

```yaml
- id: G1  # environment filter only
  filters: {environment: [kitchen]}
  expect: {videos: [3], must_not: [1, 2, 4], hours: [0.050, 0.0743]}   # ≈ 8–267 s of 267

- id: G2
  filters: {environment: [bedroom]}
  expect: {videos: [1], must_not: [2, 3, 4], hours: [0.030, 0.0413]}

- id: G3  # AND across facets
  filters: {environment: [kitchen], action: [scrubbing]}
  expect: {videos: [3], must_not: [1, 2, 4], hours: [0.020, 0.0743]}

- id: G4  # co-occurrence must fail across videos
  filters: {environment: [bedroom], action: [scrubbing]}
  expect: {total: 0, hours: [0, 0]}

- id: G5
  filters: {action: [folding]}
  expect: {rank1: 1, must_not: [3, 4], top_segment_overlaps: [0, 80]}

- id: G6  # free text only
  q: "someone folding clothes on a bed"
  expect: {rank1: 1, top_segment_overlaps: [0, 80]}

- id: G7
  q: "cleaning a barbecue grill grate in a sink"
  expect: {rank1: 3, must_not: [1, 4]}

- id: G8
  q: "mixing cement at a construction site"
  expect: {rank1: 4, must_not: [1, 3]}

- id: G9
  q: "workers sorting items in water troughs in a factory"
  expect: {rank1: 2, must_not: [1, 3]}

- id: G10  # finds the right moment in a long video
  q: "drying hands with a towel"
  expect: {rank1: 3, top_segment_overlaps: [240, 268]}

- id: G11
  q: "spreading a bedsheet to make the bed"
  expect: {rank1: 1, top_segment_overlaps: [75, 125]}

- id: G12
  q: "taking the grate off an outdoor barbecue"
  expect: {rank1: 3, top_segment_overlaps: [0, 20]}

- id: G13  # filters + text together
  filters: {environment: [kitchen]}
  q: "rinsing under the running tap"
  expect: {videos: [3], must_not: [1, 2, 4]}

- id: G14  # the threshold must give an empty set
  q: "playing guitar on a stage"
  expect: {total: 0, hours: [0, 0]}

- id: G15  # query parsing turns words into tags
  q: "scrubbing in the kitchen"
  expect: {parsed_filters_include: {environment: [kitchen], action: [scrubbing]}, same_videos_as: G3}

- id: G16  # a typed tag not in the registry expands to the nearest one
  filters: {object: ["barbecue grate"]}
  expect: {rank1: 3, must_not: [1, 2, 4]}

- id: G17  # a broader word reaches narrower tags
  filters: {action: ["cleaning"]}
  expect: {videos_include: [3], must_not: [1, 4]}

- id: G18  # pagination on real data
  q: "first-person view of hands doing a task"
  pageSize: 2
  expect: {total_at_least: 3, pages_disjoint: true, metrics_equal_across_pages: true}
```

Reporting: besides pass or fail, print precision@1, precision@3 and the hours error for each
query to `golden_report.json`. Section 8 of the README says these must not get worse between
pipeline versions, so CI compares against the previous report.

## 6. API tests (HTTP, real infra)

| ID | Scenario | Expected |
|---|---|---|
| A1 | Multipart upload of 3.mp4 (24.5 MB, 5 MB parts) | presign returns 5 part URLs; PUT each; complete returns 200; S3 object size = file size; video status `uploaded`; a job for it is on `vsearch:test:jobs` |
| A2 | Complete with a wrong ETag | 4xx; video stays `uploading`; nothing enqueued |
| A3 | Same file uploaded twice | two separate videos (no dedup in v1); unique `s3Key`s |
| A4 | `GET /tags` | every tag with `segmentSeconds` > 0 is listed under its facet; hours equal the P6 recount; `merged` tags hidden (once they exist) |
| A5 | `GET /videos/{id}` | metadata, status, segments ordered by `start`, a presigned URL that works (GET returns 200 with `video/mp4`) |
| A6 | `POST /search` with a bad body (unknown facet, pageSize 0 or 500) | 422 with a field-level error |
| A7 | Search results | each `thumbUrl` and `video.url` works; `segments[].start/end` sit inside the video's duration |
| A8 | Search metrics vs an independent recount | for G1–G5, `segmentHours`, `videoHours` and `videoCount` equal the recount from Mongo with the bitmap helper (exact, since tag filters are deterministic over the stored snapshot) |

## 7. Re-tagging tests (when that work lands)

| ID | Scenario | Expected |
|---|---|---|
| R1 | Merge a discovered tag into another | search for the target returns the union at once (redirect); after the background rewrite no segment references the merged id; stats recounted; zero Vertex calls |
| R2 | Rename a tag | filters with the new name work; `rawTags` untouched; embeddings unchanged (byte-equal) |
| R3 | Backfill after a caption version change, scoped to v4 | only v4's segments get the new version; v1–v3 byte-equal; v4 segment count unchanged; golden queries G8 and G14 still pass |
| R4 | Re-run an interrupted backfill | finishes without redoing completed segments (count model calls) |

## 8. Open questions for review

1. Window tail rule (section 2): drop the final window when `s + 5 ≥ duration`? This decides v4's count (5 or 6).
2. Unknown tag with no close match (S8): empty result or 400?
3. Label `hasSpeech` per video after someone listens.
4. G17 depends on parent tags or embedding expansion. Which one ships in v1?
5. CI cost: one full run is about 55 caption calls and about 75 embedding calls. Run it on every PR, or nightly plus manual?
