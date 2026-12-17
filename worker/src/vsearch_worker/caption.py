"""One Gemini call per window: frames (+ transcript) -> caption and tags per facet."""

import json
from dataclasses import dataclass, field

from google.genai import types
from vsearch_common.config import get_settings
from vsearch_common.gemini import caption_client
from vsearch_common.models import FACETS, Facet

from .media import Frame
from .retry import with_retry

CAPTION_SCHEMA = {
    "type": "object",
    "properties": {
        "caption": {"type": "string"},
        # Every segment must be findable by environment and action filters.
        "environment": {"type": "array", "items": {"type": "string"}, "minItems": 1},
        "action": {"type": "array", "items": {"type": "string"}, "minItems": 1},
        "object": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["caption", "environment", "action", "object"],
}

# A stuck request is cut off and retried (observed: one call hanging ~2 min).
REQUEST_TIMEOUT_MS = 60_000

SYSTEM_PROMPT = """\
You index video for a search engine. You are given frames sampled from one short time \
window of a video (each labelled with its timestamp), and sometimes a transcript of speech \
in that window. Describe only what is visible or audible; do not guess beyond the evidence.

Return JSON with:
- caption: 1-3 factual sentences covering the setting, what the person or hands are doing, \
and the key objects being handled.
- environment: where this takes place (usually exactly 1 tag, e.g. "kitchen").
- action: what is being done, as -ing verbs (1-4 tags, e.g. "folding", "scrubbing").
- object: the main objects being handled or used (1-6 tags, e.g. "towel", "grill grate").

Tag rules: short, lowercase, singular nouns for objects, no adjectives unless they \
distinguish the thing ("cutting board"). Prefer a tag from the existing vocabulary below \
when it describes the content accurately; add a new tag only when none fits.
"""


@dataclass
class CaptionResult:
    caption: str
    tags: dict[Facet, list[str]] = field(default_factory=dict)


def _vocab_text(vocab: dict[Facet, list[str]]) -> str:
    return "\n".join(f"{f.value}: {', '.join(sorted(vocab.get(f, [])))}" for f in FACETS)


def _clean(values: object) -> list[str]:
    if not isinstance(values, list):
        return []
    out = [v.strip().lower() for v in values if isinstance(v, str) and v.strip()]
    return list(dict.fromkeys(out))


def parse_caption(text: str) -> CaptionResult:
    data = json.loads(text or "{}")
    return CaptionResult(
        caption=str(data.get("caption", "")).strip(),
        tags={f: _clean(data.get(f.value)) for f in FACETS},
    )


def caption_window(
    frames: list[Frame],
    start: float,
    end: float,
    transcript: str,
    vocab: dict[Facet, list[str]],
) -> CaptionResult:
    s = get_settings()
    parts: list[types.Part | str] = [
        f"Window {start:.1f}s - {end:.1f}s. Existing vocabulary:\n{_vocab_text(vocab)}"
    ]
    for f in frames:
        parts.append(f"Frame at t={f.t:.1f}s:")
        parts.append(types.Part.from_bytes(data=f.path.read_bytes(), mime_type="image/jpeg"))
    if transcript:
        parts.append(f"Transcript of speech in this window:\n{transcript}")

    config = types.GenerateContentConfig(
        system_instruction=SYSTEM_PROMPT,
        temperature=0.2,
        response_mime_type="application/json",
        response_json_schema=CAPTION_SCHEMA,
        thinking_config=types.ThinkingConfig(thinking_level=types.ThinkingLevel.LOW),
        http_options=types.HttpOptions(timeout=REQUEST_TIMEOUT_MS),
    )

    def call() -> CaptionResult:
        client = caption_client()  # keep a reference: a dropped Client closes its HTTP pool
        resp = client.models.generate_content(model=s.caption_model, contents=parts, config=config)
        result = parse_caption(resp.text or "")
        if not result.caption:
            raise ValueError("empty caption from model")
        if not result.tags[Facet.environment] or not result.tags[Facet.action]:
            raise ValueError("model returned no environment or action tag")
        return result

    # Malformed or empty JSON from the model is retried like a transient error.
    return with_retry(call, f"caption {start:.0f}-{end:.0f}s", retry_on=(ValueError,))
