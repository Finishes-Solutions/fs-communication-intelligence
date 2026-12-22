"""Fireflies speaker measurements. No transcript text is stored in this metadata."""

import math
import re
from collections import defaultdict
from typing import Any

from ci_fireflies.capture import ordered_sentences, segments

Row = dict[str, Any]


def _number(value: Any) -> float | None:
    try:
        n = float(value)
    except TypeError, ValueError, OverflowError:
        return None
    return n if math.isfinite(n) and 0 <= n < 1e9 else None


def _speech(intervals: list[tuple[int, int]]) -> int:
    """Union intervals within a speaker. Do not double count overlapping captions."""
    total = last = 0
    for start, end in sorted(intervals):
        total += max(0, end - max(start, last))
        last = max(last, end)
    return total


def _duration(row: Row, observed: int, words: int, wpm: float | None) -> int:
    # The published schema says seconds. Some accounts return minutes (for
    # example 964 words at 173 WPM in 5.57 units). Check against independent data.
    raw = _number(row.get("duration"))
    expected = words * 60000 / wpm if wpm and words else observed
    if not raw or not expected:
        return observed
    best = min((raw * 1000, raw * 60000), key=lambda v: abs(v - expected))
    return round(best) if 0.65 * expected <= best <= 1.35 * expected else observed


def measurements(meeting: Row) -> Row:
    """Offsets and speaker IDs use the same sentence ordering as the indexed text."""
    native = {
        s["speaker_id"]: s
        for s in (meeting.get("analytics") or {}).get("speakers") or []
        if s and s.get("speaker_id") is not None
    }
    indexes: dict[tuple[str, Any], int] = {}
    intervals: dict[int, list[tuple[int, int]]] = defaultdict(list)
    counts: dict[int, int] = defaultdict(int)
    timed: dict[int, int] = defaultdict(int)
    offsets = []
    for (_, sentence), (_, name, start, end, text) in zip(
        ordered_sentences(meeting), segments(meeting), strict=True
    ):
        sid = sentence.get("speaker_id")
        key = ("id", sid) if isinstance(sid, int) else ("name", (name or "").strip().casefold())
        idx = indexes.setdefault(key, len(indexes))
        offsets.append([idx, start, end, bool(name)])
        words = len(re.findall(r"\w+(?:['\u2019\-]\w+)*", text))
        counts[idx] += words
        if start is not None and end is not None and 0 <= start < end:
            intervals[idx].append((start, end))
            timed[idx] += words
    speakers: list[Row] = []
    for (kind, ident), idx in indexes.items():
        row = native.get(ident, {}) if kind == "id" else {}
        words = int(_number(row.get("word_count")) or counts[idx])
        rate = _number(row.get("words_per_minute"))
        observed = _speech(intervals[idx])
        ms = _duration(row, observed, words, rate)
        if not rate and ms and (ms != observed or timed[idx]):
            rate = (words if ms != observed else timed[idx]) * 60000 / ms
        pct = _number(row.get("duration_pct"))
        speakers.append(
            {
                "id": idx,
                "speech_ms": ms or None,
                "words": words,
                "wpm": round(rate) if rate else None,
                "share": pct if pct is not None and pct <= 100 else None,
                "estimated": not (row.get("words_per_minute") and pct is not None),
            }
        )
    total = sum(s["speech_ms"] or 0 for s in speakers)
    # Fireflies generally normalizes percentages over total speaking time.
    # Do not mix percentages with a different denominator or invent a missing share.
    if (
        any(s["share"] is None for s in speakers)
        or abs(sum(s["share"] for s in speakers) - 100) > 1
    ):
        for s in speakers:
            s["share"] = 100 * s["speech_ms"] / total if total and s["speech_ms"] else None
            s["estimated"] = True
    duration = _number(meeting.get("duration"))
    return {
        "duration_ms": round(duration * 60000) if duration else None,
        "meeting_timing": {"speakers": speakers, "offsets": offsets},
    }
