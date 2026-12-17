"""Vertex AI Gemini clients. Captioning and embedding run in different locations (D15):
gemini-embedding-2 is not served in asia-south1, so embeddings use `global`."""

from functools import lru_cache

import numpy as np
from google import genai
from google.genai import types

from .config import get_settings

# gemini-embedding-2 accepts several texts per call; keep batches modest.
EMBED_BATCH = 64


@lru_cache
def caption_client() -> genai.Client:
    s = get_settings()
    return genai.Client(vertexai=True, project=s.gcp_project, location=s.caption_location)


@lru_cache
def embed_client() -> genai.Client:
    s = get_settings()
    return genai.Client(vertexai=True, project=s.gcp_project, location=s.embed_location)


def _embed(texts: list[str], task_type: str) -> np.ndarray:
    """Return an (n, dim) float32 array of L2-normalised embeddings."""
    s = get_settings()
    if not texts:
        return np.zeros((0, s.embed_dim), dtype=np.float32)
    out: list[list[float]] = []
    for i in range(0, len(texts), EMBED_BATCH):
        batch = texts[i : i + EMBED_BATCH]
        resp = embed_client().models.embed_content(
            model=s.embed_model,
            # gemini-embedding-2 is multimodal: a plain list of strings is treated as the
            # parts of ONE input and returns a single embedding. Wrap each text in its own
            # Content to get one embedding per text.
            contents=[types.Content(parts=[types.Part(text=t)]) for t in batch],
            config=types.EmbedContentConfig(
                output_dimensionality=s.embed_dim, task_type=task_type
            ),
        )
        if len(resp.embeddings) != len(batch):
            raise RuntimeError(
                f"embedding count mismatch: sent {len(batch)}, got {len(resp.embeddings)}"
            )
        out.extend(e.values for e in resp.embeddings)
    arr = np.asarray(out, dtype=np.float32)
    # Truncated (non-3072) outputs are not unit length; normalise for cosine maths.
    return arr / np.linalg.norm(arr, axis=1, keepdims=True)


def embed_documents(texts: list[str]) -> np.ndarray:
    """Segment text (caption + tags + transcript) to be stored and searched."""
    return _embed(texts, "RETRIEVAL_DOCUMENT")


def embed_query(text: str) -> np.ndarray:
    """A user's free-text query (or its leftover meaning after tag extraction)."""
    return _embed([text], "RETRIEVAL_QUERY")[0]


def embed_tags(texts: list[str]) -> np.ndarray:
    """Tag names, compared with each other to find aliases. Pass `facet: name` strings."""
    return _embed(texts, "SEMANTIC_SIMILARITY")
