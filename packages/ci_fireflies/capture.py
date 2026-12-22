"""Normalize provider metadata and sentence time offsets for the shared worker."""

from datetime import UTC, datetime
from typing import Any


def _address(value: Any) -> str | None:
    text = str(value or "").strip().lower()
    return text if "@" in text else None


def occurred_at(transcript: dict[str, Any]) -> datetime:
    return datetime.fromtimestamp(float(transcript["date"]) / 1000, UTC)


def listed_addresses(transcript: dict[str, Any]) -> list[str]:
    """Every address the listing names: organizer, host and invited participants."""
    values = [transcript.get("organizer_email"), transcript.get("host_email")]
    values += list(transcript.get("participants") or [])
    values += [a.get("email") for a in transcript.get("meeting_attendees") or [] if a]
    return sorted({a for a in map(_address, values) if a})


def notes(transcript: dict[str, Any]) -> tuple[str, ...]:
    """Keep provider notes separate from what was said and from each other."""
    summary = transcript.get("summary") or {}
    seen: set[str] = set()
    out = []
    for key, label in (
        ("overview", "Overview"),
        ("short_summary", "Summary"),
        ("action_items", "Action items"),
        ("keywords", "Keywords"),
    ):
        raw = summary.get(key)
        if isinstance(raw, list):
            raw = ", ".join(sorted({x.strip() for x in raw if isinstance(x, str) and x.strip()}))
        if not isinstance(raw, str):
            continue
        text = raw.replace("\x00", "").strip()
        key_text = " ".join(text.split())
        if key_text and key_text not in seen:
            out.append(f"{label}\n{text}")
            seen.add(key_text)
    return tuple(out)


def ordered_sentences(transcript: dict[str, Any]) -> list[tuple[int, dict[str, Any]]]:
    rows = []
    for i, sentence in enumerate(transcript.get("sentences") or []):
        if not sentence or not str(sentence.get("text") or "").replace("\x00", "").strip():
            continue
        seq = sentence.get("index")
        rows.append((seq if isinstance(seq, int) else i, sentence))
    return sorted(rows, key=lambda row: row[0])


def segments(
    transcript: dict[str, Any],
) -> list[tuple[int, str | None, int | None, int | None, str]]:
    """(seq, speaker label, start ms, end ms, text) per sentence, in order."""
    rows = []
    for seq, sentence in ordered_sentences(transcript):
        text = str(sentence.get("text") or "").replace("\x00", "").strip()
        start, end = _ms(sentence.get("start_time")), _ms(sentence.get("end_time"))
        if start is not None and end is not None and end < start:
            end = None
        rows.append((seq, sentence.get("speaker_name") or None, start, end, text))
    # Sequence numbers must be unique; renumber if the provider repeats an index.
    if len({r[0] for r in rows}) != len(rows):
        rows = [(i, *r[1:]) for i, r in enumerate(rows)]
    return rows


def _ms(seconds: Any) -> int | None:
    try:
        return (
            None
            if seconds is None or not 0 <= float(seconds) <= 2147483
            else round(float(seconds) * 1000)
        )
    except TypeError, ValueError, OverflowError:
        return None
