# Re-tagging and the new-tag workflow: brainstorm

Status: brainstorm, not approved. Covers README section 7, "Re-tagging and new-tag workflow".

## 1. The main point: "reprocess" means several different jobs

The pipeline has five stages, each feeding the next:

```
decode → frames → caption + raw tags (Gemini, frames) → map raw→canonical (registry) → embed (text)
```

A change only needs to re-run the stage it touches and the stages after it. Today there is one
`pipelineVersion`, so every change looks like "re-run everything", the most expensive option.
Grouped by what triggers them:

| Change | Must re-run | Model calls | Cost at 10k h of footage (~3.6M segments) |
|---|---|---|---|
| Merge, rename or promote a tag; edit aliases | mapping only | **none** | seconds to minutes (one server-side `updateMany`) |
| Change the alias threshold τ, or re-cluster tags | mapping, over **distinct raw tags** | none if raw-tag embeddings are cached | minutes |
| Add a new tag and want old footage to have it | retro-tag (section 4) | text-only, on candidates only | minutes, cheap |
| New embedding model or dimension | embed | text batch embeddings | hours, cheap, no frames |
| New caption prompt or caption model | caption → map → embed | Gemini with frames | the expensive case (section 5) |
| New window size or stride | everything | everything | full rerun; cached frames still help if the frame rate is unchanged |

**So the biggest speed-up is to avoid reprocessing at all.** Most tag work (merge, rename,
promote, synonyms) is a mapping change. If the data is shaped for it, it needs no Gemini calls.

## 2. Make vocabulary changes free (mapping only)

### 2a. Work on distinct raw tags, not segments
Segments vastly outnumber distinct raw tag strings: millions of segments, but only thousands of
distinct raw tags per facet. Add a small collection:

```js
raw_tags { _id, facet, raw, embedding, canonicalId, segmentCount, firstSeenVersion }
```

and keep `rawTagIds` on each segment next to `tagIds`. A remap then:
1. recomputes `canonicalId` for the raw tags affected (thousands of rows, embeddings already cached),
2. runs one `updateMany` per changed raw tag on `segments` (server-side, no documents pulled into Python),
3. recomputes `segmentSeconds`, `videoCount` and `tagSummary` with an aggregation, **only for the tags affected**.

This also fixes a problem in today's `TagRegistry.resolve`: aliases are attached greedily, in
whatever order videos arrive. The first raw tag that lands near a seed becomes its alias for
good. With `raw_tags` the mapping can be recomputed offline at any time, and the result no
longer depends on arrival order.

### 2b. Merge = a redirect plus a background rewrite
```js
tags: { ..., status: "seed" | "discovered" | "approved" | "merged", mergedInto: ObjectId | null, parentId }
```
- **Instant:** set `A.status = merged, A.mergedInto = B`. When the API resolves a filter on B it
  also includes every tag with `mergedInto: B`. Search is correct as soon as the redirect is written.
- **Background:** one pipeline `updateMany({tagIds: A}, [{$set: {tagIds: {$setUnion: [{$setDifference: ["$tagIds", [A]]}, [B]]}}}])`,
  plus the same for the canonical names in `tags.<facet>`. Then recompute stats for A and B.
- The redirect also covers the catch-up window: Atlas Search and Vector Search indexes are only
  **eventually consistent** (they sync from change streams and don't read your own writes), so
  for a short while the vector filter on `tagIds` can still see the old value.

### 2c. Keep canonical tags out of the embedding text (worth changing now)
The README embeds `caption + tags + transcript`. If `tags` means canonical names, every
rename or merge changes the text that was embedded, so strictly you'd have to re-embed.
Embed `caption + rawTags + transcript` instead. Raw tags never change, so the embedding
doesn't depend on the vocabulary, and **a remap never needs a re-embed.** This costs nothing
to change before the worker is written, and a lot to change afterwards.

### 2d. Prefer parent tags to merges where meaning differs
"washing", "scrubbing" and "rinsing" are different actions (the τ = 0.92 comment in `config.py`
keeps them apart on purpose), but a user searching for "cleaning" wants all three. Merging
loses information. A `parentId` (cleaning → {washing, scrubbing, rinsing, wiping}) expanded at
query time gives broad search **and** keeps narrow labels. Only true duplicates
("scrub", "scrubbing", "scrubbed") should be merged.

## 3. Reviewing discovered tags

1. **Cluster** discovered tags per facet on the cached embeddings (agglomerative, cosine around 0.85).
   Each cluster becomes a proposal: "merge {construction site, building site, worksite} → construction site".
2. **LLM pass** on each proposal (text only, cheap): label it duplicate, child-of or distinct, and pick a canonical name.
3. **Show evidence:** `segmentSeconds`, `videoCount` and 3 thumbnails per tag, so the reviewer judges real footage, not strings.
4. **Auto-promote rule** to cut review load: a discovered tag seen in ≥ N videos and ≥ M minutes,
   with no seed tag nearby, goes to `approved`. Everything else waits for review.
5. Every decision is written to `tag_events` (who, what, when). The remap job reads this log,
   so decisions can be replayed or undone.

## 4. Adding a new tag to old footage without re-captioning

Example: "cocoon" becomes an object tag after 10k hours are indexed.

1. **Candidates from vectors:** search `segments.embedding` with the tag's query embedding, plus
   BM25 on `caption`. This takes milliseconds over the existing indexes.
2. **Verify candidates with text only:** batch Gemini call, "does this caption show <tag>? yes/no",
   on the candidates only. No frames, roughly 100× cheaper than a caption call.
3. **Frames only when unsure:** low-confidence candidates get a frame-level check using the stored frames (section 5a).
4. Store where each tag came from: `tagSources: {<tagId>: "model" | "retro" | "human"}`,
   so retro tags can be audited and re-run.

**Limit:** this only finds what the caption *mentioned*. If no caption said "cocoon", text
cannot find it. Two cheap ways to raise the ceiling, both done at ingest:
- **Write fuller captions now.** Ask the caption prompt for every visible object, the setting and
  the materials, not one sentence. Captions are the asset that gets reused, so over-describe.
- **Store a frame embedding now** (D5 already plans this). `gemini-embedding-2` is multimodal,
  so you can embed the thumbnail or middle frame once per segment. A new tag can then be found
  *visually* (text → image similarity) without re-captioning.

## 4b. Covering *all* footage for a new tag

Section 4 verifies only candidates. When a new tag must be checked against every video,
keep two costs apart: **scoring** every segment is cheap; having **Gemini look at** every
segment is what costs money.

**Scoring everything is ~free.** Use `$vectorSearch` with `exact: true` (brute force, not the
approximate search and its candidate limit), or export the embeddings and do one matrix
multiply offline. Every segment gets a score for the new tag with no model calls. The catch is
the one from section 4: this only finds things the captions mention.

### Ladder for a full run (cheapest first)

| Step | Runs on | What it catches | Relative cost |
|---|---|---|---|
| 1. Exact vector scan, text against caption embeddings | all segments | things the captions mention | ~free |
| 2. Text-only yes/no on every caption, in batch, with ~50 captions per request | all segments | the same, judged more precisely than a threshold | low (~200 tokens a segment, shared prefix cached) |
| 3. **Video first, then segments:** check a few frames per video; only positive videos get a segment-level check | all videos, then the positive ones | visual-only things | medium. For a rare tag most videos are negative, so most segments are skipped |
| 4. Small classifier on frame embeddings: label ~2k segments with Gemini, train logistic regression, score everything, verify the borderline ones | all segments | visual-only things | low, but only if frame embeddings are stored |
| 5. Full frame check on every segment (a re-caption in all but name) | all segments | everything | high (~10× step 2: several frames at a few hundred tokens each) |

### Ways to cut the cost of step 5
- **Never run it for one tag.** Collect pending tags and do one sweep for all of them, so the cost is per sweep, not per tag.
- **Make each call smaller:** 1–2 frames instead of 8, low media resolution, and answers as a list of booleans only (almost no output tokens).
- **Skip overlapping work:** with 15 s windows every 10 s, neighbouring windows in continuous
  footage look almost the same. Check every other window and only look at the ones in between when a neighbour is positive.
- **Fold it into the next re-caption** if a prompt change is coming anyway: add the tag to the vocabulary and pay once.
- Run it as a Vertex batch job (section 5b), on the low-priority `vsearch:backfill` queue.

### How do you know whether the cheap pass was enough?
Measure recall instead of guessing. Take a random sample of ~500 segments that the cheap passes
marked negative and run the full frame check on them. If it finds almost none of the tag,
steps 1–2 were enough. If it finds a meaningful share, go up the ladder. This turns
"do we need to run on all videos?" into a number.

### Two things to store so "all" is trustworthy
1. **Coverage per tag:** record which segments were checked for which tag, by which method, at which version:
   ```js
   tag_checks { tagId, segmentId, method: "vector" | "text" | "video" | "frames" | "probe", result, confidence, version, checkedAt }
   ```
   A sweep can then resume after a crash and never repeats work. You can also report coverage
   next to the hours, e.g. "cocoon: 3.2 h, checked on 100% of footage (text) / 18% (frames)".
   Without it, a tag added late looks rarer than it is, and the hours are quietly wrong.
2. **New uploads need no sweep:** if the caption prompt includes the current tag vocabulary,
   videos processed after the tag exists get it automatically. The sweep is a one-time backfill for each batch of new tags.

This strengthens two items in section 6: **store frame embeddings** (they make steps 3–4 cheap
and give visual coverage without re-captioning) and **keep sampled frames in S3** (step 5 then never touches ffmpeg).

## 5. When a full re-caption is unavoidable: making it fast and cheap

### 5a. Decode once
Keep the sampled frames (already 512 px, one every 2 s) in S3 as `frames/{videoId}/{start}.jpg`
strips. That is about 8 × 30 KB per segment. A re-caption then skips the video download and
ffmpeg entirely and becomes a pure model-call job.

### 5b. Use Vertex AI batch inference for backfills, not the online API
- Input is a JSONL file in Cloud Storage (or BigQuery), one request per line, **up to 1M rows per job**.
  Batch jobs don't use the online per-minute quota, and batch pricing is discounted (check the
  current pricing page for the rate).
- **Implicit caching** gives a 90% discount on cached input tokens. On Gemini 3+ it **stacks**
  with the batch discount, for 95% on cached tokens. Put the long, static part (instructions,
  response schema, current tag vocabulary) **first** in every request so it forms a shared,
  cacheable prefix. The prefix must be at least about 2,048 tokens.
- `gemini-embedding-2` also supports batch inference (Preview), with its own input schema.
- Catch: the frames would need to be in GCS (or inlined as base64). Either write frames to a GCS
  bucket in asia-south1 as well as S3, or copy only for the backfill.

### 5c. Re-run only what changed
- Replace the single `pipelineVersion` with **per-stage versions**:
  `versions: {frames: "f1", caption: "c3", map: "m7", embed: "e2"}`.
  A backfill selects exactly what's stale, e.g. `{"versions.caption": {$ne: "c4"}}`.
- **Memoise by content:** key each stage's output by `hash(inputs + model + prompt version)`.
  Unchanged inputs are skipped, and a re-run after a crash is free (the pattern Bazel or DVC use).
- **Split caption from tag extraction** if tag prompts change more often than caption prompts.
  Deriving tags from stored caption text is a text-only call. Trade-off: two calls at ingest
  instead of one, and tags that only frames could reveal get missed.

### 5d. Roll out without a half-migrated index
- **Shadow-write:** the new version writes `captionNext`, `rawTagsNext` and `embeddingNext`, with a second vector index on `embeddingNext`.
- Run the golden queries (`docs/integration-test-spec.md`) against both versions. Switch over
  (copy fields, or point the API at the new index name) only if quality doesn't drop.
- **Order the backfill by demand:** segments behind the most-used tags and queries first; serve old versions meanwhile.
- Put backfill jobs on a separate low-priority queue (`vsearch:backfill`) so new uploads are never stuck behind them.

## 6. Recommendation

**Change now (cheap before the worker exists, costly later):**
1. Embed `caption + rawTags + transcript`, not canonical tags (2c).
2. Add `raw_tags` with cached embeddings, and `rawTagIds` on segments (2a).
3. Add `mergedInto`, `parentId` and the `approved` / `merged` statuses to `tags` (2b, 2d).
4. Per-stage `versions` instead of one `pipelineVersion` (5c).
5. Keep sampled frames in S3 (5a). Ask the caption prompt to list all visible objects (4).
6. Store a frame embedding per segment (4, 4b): this makes full-footage sweeps for new tags cheap.

**Build later (v2):** the review UI with clustering proposals (3), the remap job, retro-tagging
(4), the full-footage tag sweep with `tag_checks` coverage (4b), and the batch backfill runner with shadow-write and switch-over (5b, 5d). Optional: a frame embedding per segment.

With 1 to 4 in place, merges, renames and promotions become sub-minute metadata jobs, new tags
reach old footage in minutes for a few dollars, and only prompt or model changes pay for Gemini on frames.

## Sources
- Vertex AI, batch inference with Gemini (row limits, caching discounts, embedding batch support): https://docs.cloud.google.com/vertex-ai/generative-ai/docs/multimodal/batch-prediction-gemini
- Vertex AI, batch inference from Cloud Storage (JSONL input): https://docs.cloud.google.com/vertex-ai/generative-ai/docs/multimodal/batch-prediction-from-cloud-storage
- Vertex AI, context cache overview (implicit caching, minimum tokens): https://docs.cloud.google.com/vertex-ai/generative-ai/docs/context-cache/context-cache-overview
- MongoDB forums, Atlas Search index consistency (eventual, via change streams): https://www.mongodb.com/community/forums/t/delay-of-atlas-search-index-update-when-documents-are-updated/182013
- MongoDB forums, are vector indexes updated in the background: https://mongodb.com/community/forums/t/are-atlas-search-vector-indexes-updated-in-the-background/272676
