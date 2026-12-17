"""Interval maths for hours metrics: overlapping windows must not be double-counted."""

from collections.abc import Iterable


def merge(intervals: Iterable[tuple[float, float]]) -> list[tuple[float, float]]:
    """Union of [start, end) intervals, sorted. Touching intervals are joined."""
    out: list[tuple[float, float]] = []
    for s, e in sorted((s, e) for s, e in intervals if e > s):
        if out and s <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], e))
        else:
            out.append((s, e))
    return out


def covered_seconds(intervals: Iterable[tuple[float, float]]) -> float:
    return sum(e - s for s, e in merge(intervals))
