"""Free-text query -> facet tags + residual meaning, with one Gemini call (README 5)."""

import json
import logging
from dataclasses import dataclass, field
from functools import lru_cache

from google.genai import types
from vsearch_common.config import get_settings
from vsearch_common.gemini import caption_client
from vsearch_common.models import FACETS, Facet

log = logging.getLogger(__name__)

# Cap the vocabulary shown to the model so the prompt stays small as tags grow.
VOCAB_PER_FACET = 150

_SCHEMA = {
    "type": "object",
    "properties": {
        "environment": {"type": "array", "items": {"type": "string"}},
        "action": {"type": "array", "items": {"type": "string"}},
        "object": {"type": "array", "items": {"type": "string"}},
        "residual": {"type": "string"},
    },
    "required": ["environment", "action", "object", "residual"],
}

_PROMPT = """You turn a search query over first-person videos into structured filters.

Facets:
- environment: the place (e.g. kitchen, bedroom, garage, outdoor)
- action: what the hands/person are doing, as a verb in -ing form (e.g. folding, scrubbing)
- object: physical things being handled or prominent (e.g. clothes, grill grate)

Known tags (prefer these exact names when they mean the same thing):
{vocab}

Rules:
- Only extract a tag when the query clearly asks for it. Never invent tags.
- Use short lowercase tag names (1-3 words), singular nouns, -ing verbs.
- "residual": the rest of the query's meaning that the tags do not capture (style,
  manner, details, relations), as a short phrase. Empty string if nothing remains.
  Do not repeat words already turned into tags.

Query: {query}"""


@dataclass
class ParsedQuery:
    filters: dict[Facet, list[str]] = field(default_factory=dict)
    residual: str = ""


def _vocab_text(vocab: dict[Facet, list[str]]) -> str:
    return "\n".join(
        f"- {f.value}: {', '.join(vocab.get(f, [])[:VOCAB_PER_FACET]) or '(none yet)'}"
        for f in FACETS
    )


def parse_query(query: str, vocab: dict[Facet, list[str]]) -> ParsedQuery:
    """Never raises: if Gemini fails, the whole query is used as residual text so search
    still works (semantically), and the failure is logged."""
    vocab_key = json.dumps({f.value: sorted(vocab.get(f, [])) for f in FACETS})
    try:
        return _parse_cached(query.strip(), vocab_key)
    except Exception:
        log.exception("query parsing failed; falling back to plain semantic search")
        return ParsedQuery(residual=query.strip())


@lru_cache(maxsize=512)
def _parse_cached(query: str, vocab_key: str) -> ParsedQuery:
    vocab = {Facet(k): v for k, v in json.loads(vocab_key).items()}
    s = get_settings()
    resp = caption_client().models.generate_content(
        model=s.caption_model,
        contents=_PROMPT.format(vocab=_vocab_text(vocab), query=query),
        config=types.GenerateContentConfig(
            temperature=0,
            response_mime_type="application/json",
            response_json_schema=_SCHEMA,
        ),
    )
    data = json.loads(resp.text or "{}")
    return ParsedQuery(
        filters={
            f: [t.strip().lower() for t in data.get(f.value, []) if t and t.strip()] for f in FACETS
        },
        residual=str(data.get("residual", "")).strip(),
    )
