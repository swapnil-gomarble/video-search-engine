"""Unit tests for the core windowing logic (no network, no ffmpeg)."""

from pathlib import Path

from vsearch_common.intervals import covered_seconds
from vsearch_worker.media import Frame, frames_for_window, windows


def test_windows_cover_duration_with_overlap():
    w = windows(51.467, window_sec=15, stride_sec=10)
    assert w == [(0, 15), (10, 25), (20, 35), (30, 45), (40, 51.467)]
    assert covered_seconds(w) == 51.467


def test_short_video_is_one_window_and_sliver_is_folded():
    assert windows(8.0, 15, 10) == [(0, 8.0)]
    # non-overlapping config would leave a 0.5 s sliver: folded into the previous window
    assert windows(30.5, 15, 15) == [(0, 15), (15, 30.5)]
    assert windows(0, 15, 10) == []


def test_frames_for_window_half_open_and_fallback():
    frames = [Frame(t=float(t), path=Path(f"{t}.jpg")) for t in range(0, 20, 2)]
    assert [f.t for f in frames_for_window(frames, 10, 15)] == [10, 12, 14]
    # a window with no sampled frame still gets the nearest one
    assert [f.t for f in frames_for_window(frames, 30, 31)] == [18]


def test_transcripts_kept_only_in_dominant_language():
    from vsearch_worker.speech import Transcript, consistent_transcripts

    none = Transcript()
    # background chatter: a different "language" every window -> all dropped
    chatter = [Transcript("a", "kn"), Transcript("b", "tl"), Transcript("c", "ko"), none]
    assert not any(consistent_transcripts(chatter))
    # real speech: one language dominates -> the odd one out is dropped, order kept
    real = [Transcript("x", "es"), none, Transcript("y", "es"), Transcript("z", "en")]
    assert [t.text for t in consistent_transcripts(real)] == ["x", "", "y", ""]
