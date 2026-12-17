"""ffmpeg/ffprobe helpers: probing, windowing, frame sampling and audio extraction."""

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path

MIN_WINDOW_SEC = 1.0


class MediaError(RuntimeError):
    """The file is not a usable video."""


@dataclass(frozen=True)
class ProbeInfo:
    duration: float
    width: int
    height: int
    fps: float
    has_audio: bool
    has_subtitles: bool


@dataclass(frozen=True)
class Frame:
    t: float  # seconds from video start
    path: Path


def _run(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


def _fps(rate: str | None) -> float:
    try:
        num, den = (rate or "0/1").split("/")
        return float(num) / float(den) if float(den) else 0.0
    except ValueError:
        return 0.0


def probe(path: Path) -> ProbeInfo:
    res = _run(
        [
            "ffprobe",
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(path),
        ]
    )
    if res.returncode != 0:
        raise MediaError(f"ffprobe failed: {res.stderr.strip()[:500] or 'unknown error'}")
    data = json.loads(res.stdout or "{}")
    streams = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    if video is None:
        raise MediaError("no video stream found")
    duration = float(data.get("format", {}).get("duration") or video.get("duration") or 0)
    if duration <= 0:
        raise MediaError("video has no duration")
    return ProbeInfo(
        duration=duration,
        width=int(video.get("width") or 0),
        height=int(video.get("height") or 0),
        fps=_fps(video.get("avg_frame_rate") or video.get("r_frame_rate")),
        has_audio=any(s.get("codec_type") == "audio" for s in streams),
        has_subtitles=any(s.get("codec_type") == "subtitle" for s in streams),
    )


def windows(duration: float, window_sec: float, stride_sec: float) -> list[tuple[float, float]]:
    """Fixed overlapping windows covering [0, duration].

    Windows start every `stride_sec`; the final window is clipped to `duration`. A trailing
    window shorter than MIN_WINDOW_SEC is folded into the previous one (its end is extended
    to `duration`), so coverage stays complete without a sliver segment.
    """
    if duration <= 0 or window_sec <= 0 or stride_sec <= 0:
        return []
    out: list[tuple[float, float]] = []
    k = 0
    while True:
        start = k * stride_sec
        # The last window ends exactly at `duration` (not rounded past it), so summed
        # coverage can never exceed the video length.
        end = duration if start + window_sec >= duration else round(start + window_sec, 3)
        out.append((round(start, 3), end))
        if end >= duration:
            break
        k += 1
    if len(out) > 1 and out[-1][1] - out[-1][0] < MIN_WINDOW_SEC:
        last_end = out.pop()[1]
        out[-1] = (out[-1][0], last_end)
    return out


def extract_frames(path: Path, out_dir: Path, every_sec: float, max_side: int) -> list[Frame]:
    """One ffmpeg pass: a JPEG every `every_sec`, longest side scaled to `max_side`.

    Frame i is sampled at t = i * every_sec (fps filter with start_time=0 takes the frame
    nearest each tick).
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    scale = f"scale='if(gt(iw,ih),min({max_side},iw),-2)':'if(gt(iw,ih),-2,min({max_side},ih))'"
    res = _run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-i",
            str(path),
            "-vf",
            f"fps=1/{every_sec}:start_time=0,{scale}",
            "-q:v",
            "4",
            str(out_dir / "f_%06d.jpg"),
        ]
    )
    if res.returncode != 0:
        raise MediaError(f"frame extraction failed: {res.stderr.strip()[:500]}")
    files = sorted(out_dir.glob("f_*.jpg"))
    if not files:
        raise MediaError("no frames could be decoded")
    return [Frame(t=round(i * every_sec, 3), path=p) for i, p in enumerate(files)]


def frames_for_window(frames: list[Frame], start: float, end: float) -> list[Frame]:
    """Frames with start <= t < end; falls back to the frame nearest the window middle."""
    inside = [f for f in frames if start <= f.t < end]
    if inside or not frames:
        return inside
    mid = (start + end) / 2
    return [min(frames, key=lambda f: abs(f.t - mid))]


def nearest_frame(frames: list[Frame], t: float) -> Frame:
    return min(frames, key=lambda f: abs(f.t - t))


SAMPLE_RATE = 16_000


def extract_audio_pcm(path: Path) -> bytes:
    """Whole audio track as 16 kHz mono signed 16-bit little-endian PCM."""
    res = subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(path),
            "-vn",
            "-ac",
            "1",
            "-ar",
            str(SAMPLE_RATE),
            "-f",
            "s16le",
            "-",
        ],
        capture_output=True,
        check=False,
    )
    if res.returncode != 0:
        raise MediaError(f"audio extraction failed: {res.stderr.decode()[:500]}")
    return res.stdout


def pcm_slice(pcm: bytes, start: float, end: float) -> bytes:
    a = int(start * SAMPLE_RATE) * 2
    b = int(end * SAMPLE_RATE) * 2
    return pcm[a:b]


def extract_subtitles(path: Path) -> list[tuple[float, float, str]]:
    """First subtitle stream as (start, end, text) cues; empty if none can be read."""
    res = _run(["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:s:0", "-f", "webvtt", "-"])
    if res.returncode != 0:
        return []
    cues: list[tuple[float, float, str]] = []
    block: list[str] = []
    for line in (res.stdout + "\n\n").splitlines():
        if line.strip():
            block.append(line)
            continue
        timing = next((b for b in block if "-->" in b), None)
        if timing:
            a, b = (x.strip().split(" ")[0] for x in timing.split("-->"))
            text = " ".join(block[block.index(timing) + 1 :]).strip()
            if text:
                cues.append((_vtt_seconds(a), _vtt_seconds(b), text))
        block = []
    return cues


def _vtt_seconds(ts: str) -> float:
    parts = [float(p) for p in ts.replace(",", ".").split(":")]
    while len(parts) < 3:
        parts.insert(0, 0.0)
    h, m, s = parts
    return h * 3600 + m * 60 + s
