"""Speech gate (webrtcvad) and Gemini transcription for a window's audio."""

import io
import json
import wave
from collections import Counter
from dataclasses import dataclass

import webrtcvad
from google.genai import types
from vsearch_common.config import get_settings
from vsearch_common.gemini import caption_client

from .caption import REQUEST_TIMEOUT_MS
from .media import SAMPLE_RATE
from .retry import with_retry

FRAME_MS = 30
FRAME_BYTES = SAMPLE_RATE * FRAME_MS // 1000 * 2  # 16-bit mono
VAD_MODE = 3  # most aggressive at rejecting non-speech
# A window "has speech" only if a meaningful share of it is voiced, not a single blip:
MIN_VOICED_RATIO = 0.3
MIN_VOICED_SEC = 2.0

_vad = webrtcvad.Vad(VAD_MODE)

TRANSCRIBE_PROMPT = (
    "Is there clearly intelligible human speech in this audio? Background chatter, crowd "
    "noise, TV, music, or sounds you cannot make out word-for-word do NOT count. "
    "If and only if there is, transcribe it verbatim, and give its language as an ISO 639-1 "
    "code and your confidence. Otherwise set speech_present=false and transcript to an "
    "empty string."
)
TRANSCRIPT_SCHEMA = {
    "type": "object",
    "properties": {
        "speech_present": {"type": "boolean"},
        "language": {"type": "string"},
        "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
        "transcript": {"type": "string"},
    },
    "required": ["speech_present", "language", "confidence", "transcript"],
}
# Share of a video's speech windows that must agree on one language for its transcripts to
# be trusted. Background chatter is "transcribed" as a different language almost every
# window (observed on the samples: Kannada, Tagalog, Korean, Malayalam in 4 windows).
MIN_LANGUAGE_AGREEMENT = 0.6


@dataclass(frozen=True)
class Transcript:
    text: str = ""
    language: str = ""

    def __bool__(self) -> bool:
        return bool(self.text)


def consistent_transcripts(items: list[Transcript]) -> list[Transcript]:
    """Keep transcripts only in the video's dominant language; drop all if none dominates."""
    langs = [t.language for t in items if t]
    if not langs:
        return [Transcript() for _ in items]
    top, count = Counter(langs).most_common(1)[0]
    if count / len(langs) < MIN_LANGUAGE_AGREEMENT:
        return [Transcript() for _ in items]
    return [t if t and t.language == top else Transcript() for t in items]


def voiced_stats(pcm: bytes) -> tuple[float, float]:
    """(voiced ratio, voiced seconds) over 30 ms frames."""
    n = len(pcm) // FRAME_BYTES
    if n == 0:
        return 0.0, 0.0
    voiced = sum(
        _vad.is_speech(pcm[i * FRAME_BYTES : (i + 1) * FRAME_BYTES], SAMPLE_RATE) for i in range(n)
    )
    return voiced / n, voiced * FRAME_MS / 1000


def has_speech(pcm: bytes) -> bool:
    ratio, secs = voiced_stats(pcm)
    return ratio >= MIN_VOICED_RATIO and secs >= MIN_VOICED_SEC


def _wav(pcm: bytes) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(pcm)
    return buf.getvalue()


def transcribe(pcm: bytes) -> Transcript:
    """Gemini speech check + transcript; empty unless speech is present with >= medium
    confidence."""
    s = get_settings()

    def call() -> Transcript:
        client = caption_client()  # keep a reference: a dropped Client closes its HTTP pool
        resp = client.models.generate_content(
            model=s.caption_model,
            contents=[
                types.Part.from_bytes(data=_wav(pcm), mime_type="audio/wav"),
                TRANSCRIBE_PROMPT,
            ],
            config=types.GenerateContentConfig(
                temperature=0.0,
                http_options=types.HttpOptions(timeout=REQUEST_TIMEOUT_MS),
                response_mime_type="application/json",
                response_json_schema=TRANSCRIPT_SCHEMA,
            ),
        )
        d = json.loads(resp.text or "{}")
        text = str(d.get("transcript", "")).strip()
        if not d.get("speech_present") or d.get("confidence") == "low" or not text:
            return Transcript()
        return Transcript(text=text, language=str(d.get("language", "")).strip().lower()[:2])

    return with_retry(call, "transcribe", retry_on=(ValueError,))
