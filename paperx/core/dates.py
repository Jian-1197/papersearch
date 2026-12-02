"""Unified publication date parsing, precision preservation, and sort keys."""

from __future__ import annotations

import re
from datetime import date, datetime, timezone
from typing import Any, Optional, Sequence, Union

DateValue = Optional[Union[date, datetime, str]]

_DATE_PREFIX_RE = re.compile(r"^(\d{4})(?:-(\d{1,2})(?:-(\d{1,2}))?)?")
_YEAR_RE = re.compile(r"\b(19\d{2}|20\d{2})\b")


def iso_date(value: DateValue) -> str:
    """Convert a DateValue to ISO-8601 string or ''."""
    if not value:
        return ""
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return str(value)


def extract_year_from_text(text: str) -> Optional[int]:
    """Return the first plausible 19xx/20xx year found in ``text``, or None."""
    if not text:
        return None
    match = _YEAR_RE.search(text)
    return int(match.group(1)) if match else None


def parse_ymd(
    year: Any,
    month: Any = None,
    day: Any = None,
) -> tuple[Optional[datetime], str]:
    """Build ``(datetime, precision_str)`` from separate numeric components."""
    if isinstance(year, bool) or year in (None, ""):
        return None, ""
    try:
        y_int = int(str(year).strip())
    except (TypeError, ValueError):
        return None, ""
    if not 1 <= y_int <= 9999:
        return None, ""

    has_month = not isinstance(month, bool) and month not in (None, "")
    has_day = has_month and not isinstance(day, bool) and day not in (None, "")
    try:
        m_int = int(str(month).strip()) if has_month else 1
        d_int = int(str(day).strip()) if has_day else 1
        dt = datetime(y_int, m_int, d_int)
    except (TypeError, ValueError):
        try:
            return datetime(y_int, 1, 1), f"{y_int:04d}"
        except ValueError:
            return None, ""

    if has_month and has_day:
        return dt, f"{y_int:04d}-{m_int:02d}-{d_int:02d}"
    if has_month:
        return dt, f"{y_int:04d}-{m_int:02d}"
    return dt, f"{y_int:04d}"


def parse_date_parts(date_parts: Any) -> tuple[Optional[datetime], str]:
    """Parse Crossref-style ``[[YYYY, MM, DD]]`` date-parts."""
    if not isinstance(date_parts, Sequence) or not date_parts:
        return None, ""
    first = date_parts[0]
    if not isinstance(first, Sequence) or isinstance(first, (str, bytes)) or not first:
        return None, ""
    year = first[0] if len(first) > 0 else None
    month = first[1] if len(first) > 1 else None
    day = first[2] if len(first) > 2 else None
    return parse_ymd(year, month, day)


def parse_epoch_ms(value: Any) -> Optional[datetime]:
    """Convert a millisecond Unix timestamp (OpenReview) to UTC datetime."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return datetime.fromtimestamp(value / 1000.0, timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None


def parse_publication_date(
    raw: Any = None,
    *,
    year_hint: Any = None,
) -> tuple[Optional[datetime], str]:
    """Parse an ISO timestamp, date prefix, or year fallback with precision string."""
    if isinstance(raw, datetime):
        return raw, raw.strftime("%Y-%m-%d")
    if isinstance(raw, date):
        return datetime(raw.year, raw.month, raw.day), raw.strftime("%Y-%m-%d")

    if raw is not None and not isinstance(raw, bool):
        text = str(raw).strip()
        if text:
            if "T" in text:
                try:
                    dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
                    return dt, dt.strftime("%Y-%m-%d")
                except ValueError:
                    pass
            match = _DATE_PREFIX_RE.match(text)
            if match:
                dt, prec = parse_ymd(match.group(1), match.group(2), match.group(3))
                if dt is not None:
                    return dt, prec

    if year_hint is not None:
        return parse_ymd(year_hint)
    return None, ""


def date_sort_key(value: DateValue) -> tuple[int, int, int, int, int, int, int]:
    """Normalize dates/datetimes/strings into a comparable UTC tuple."""
    if not value:
        return (0, 0, 0, 0, 0, 0, 0)
    if isinstance(value, datetime):
        dt = value.astimezone(timezone.utc) if value.tzinfo is not None else value
        return (1, dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second)
    if isinstance(value, date):
        return (1, value.year, value.month, value.day, 0, 0, 0)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return (0, 0, 0, 0, 0, 0, 0)
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            match = _DATE_PREFIX_RE.match(text)
            if match:
                year = int(match.group(1))
                month = int(match.group(2)) if match.group(2) else 1
                day = int(match.group(3)) if match.group(3) else 1
                return (1, year, month, day, 0, 0, 0)
            return (0, 0, 0, 0, 0, 0, 0)
        dt = parsed.astimezone(timezone.utc) if parsed.tzinfo is not None else parsed
        return (1, dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second)
    return (0, 0, 0, 0, 0, 0, 0)


__all__ = [
    "DateValue",
    "date_sort_key",
    "extract_year_from_text",
    "iso_date",
    "parse_date_parts",
    "parse_epoch_ms",
    "parse_publication_date",
    "parse_ymd",
]
