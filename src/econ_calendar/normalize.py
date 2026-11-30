"""Deterministic normalization: timezones, periods, event identity, title mapping.

Timezone rule: canonical internal time is UTC; the market timezone is
America/New_York resolved through zoneinfo (never a fixed UTC-5/UTC-4).
"""

from __future__ import annotations

import re
from datetime import date, datetime, time, timezone
from typing import Any
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
UTC = timezone.utc

MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august",
     "september", "october", "november", "december"], start=1)}
MONTH_ABBR = {k[:3]: v for k, v in MONTHS.items()}
ORDINAL_Q = {"1st": 1, "2nd": 2, "3rd": 3, "4th": 4, "first": 1, "second": 2, "third": 3, "fourth": 4}


# ------------------------------------------------------------------ time
def et_to_utc(d: date, t: time) -> datetime:
    """Interpret a wall-clock Eastern date/time and return aware UTC."""
    local = datetime.combine(d, t).replace(tzinfo=ET)
    # Round-trip check: a nonexistent local time (spring-forward gap) would
    # silently shift. Government releases are never scheduled at 02:xx, so a
    # mismatch indicates bad input and must fail closed.
    back = local.astimezone(UTC).astimezone(ET)
    if back.replace(tzinfo=None) != local.replace(tzinfo=None):
        raise ValueError(f"nonexistent Eastern wall time {local.isoformat()}")
    return local.astimezone(UTC)


def utc_to_et(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        raise ValueError("naive datetime")
    return dt.astimezone(ET)


def iso_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def iso_et(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(ET).isoformat(timespec="seconds")


def parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def now_utc() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


_TIME_RE = re.compile(r"(\d{1,2})(?::(\d{2}))?\s*([ap])\.?\s*m\.?", re.I)


def parse_clock(text: str) -> time | None:
    """'8:30 AM', '2:00 p.m.', '10 a.m.' -> time. None if absent/unparseable."""
    m = _TIME_RE.search(text or "")
    if not m:
        return None
    h, mnt, ap = int(m.group(1)), int(m.group(2) or 0), m.group(3).lower()
    if not (1 <= h <= 12 and 0 <= mnt < 60):
        return None
    if ap == "p" and h != 12:
        h += 12
    if ap == "a" and h == 12:
        h = 0
    return time(h, mnt)


# ---------------------------------------------------------------- periods
def month_period(year: int, month: int) -> str:
    return f"{year:04d}-{month:02d}"


def quarter_period(year: int, q: int) -> str:
    return f"{year:04d}-Q{q}"


_MONTH_YEAR_RE = re.compile(
    r"\b(january|february|march|april|may|june|july|august|september|october|november|december)\s+(\d{4})\b", re.I)
_MONTH_AND_MONTH_YEAR_RE = re.compile(
    r"\b(january|february|march|april|may|june|july|august|september|october|november|december)\s+and\s+"
    r"(january|february|march|april|may|june|july|august|september|october|november|december)\s+(\d{4})\b", re.I)
_MONTH_AND_ANNUAL_RE = re.compile(
    r"\b(january|february|march|april|may|june|july|august|september|october|november|december)\s+and\s+annual\s+"
    r"(\d{4})\b", re.I)
_QUARTER_RE = re.compile(r"\b(1st|2nd|3rd|4th|first|second|third|fourth)\s+quarter(?:\s+(?:and\s+year\s+)?|\s+of\s+)?(\d{4})", re.I)
_QUARTER_ALT_RE = re.compile(r"\b(\d{4})\s*:?\s*Q([1-4])\b", re.I)
_YEAR_RE = re.compile(r"\b(19|20)\d{2}\b")


def extract_period(text: str, period_type: str) -> tuple[str | None, dict[str, Any]]:
    """Return (period, notes) as stated in an official title/description.

    Never infers. If the text covers two months ("September and October 2026")
    the later month is the period and notes["combined_months"] records both.
    """
    notes: dict[str, Any] = {}
    if period_type == "quarter":
        m = _QUARTER_RE.search(text)
        if m:
            return quarter_period(int(m.group(2)), ORDINAL_Q[m.group(1).lower()]), notes
        m = _QUARTER_ALT_RE.search(text)
        if m:
            return quarter_period(int(m.group(1)), int(m.group(2))), notes
        return None, notes
    if period_type == "month":
        m = _MONTH_AND_ANNUAL_RE.search(text)
        if m:
            notes["includes_annual"] = int(m.group(2))
            return month_period(int(m.group(2)), MONTHS[m.group(1).lower()]), notes
        m = _MONTH_AND_MONTH_YEAR_RE.search(text)
        if m:
            y = int(m.group(3))
            a, b = MONTHS[m.group(1).lower()], MONTHS[m.group(2).lower()]
            notes["combined_months"] = [month_period(y if a <= b else y - 1, a), month_period(y, b)]
            return month_period(y, b), notes
        found = sorted({month_period(int(m.group(2)), MONTHS[m.group(1).lower()])
                        for m in _MONTH_YEAR_RE.finditer(text)})
        if len(found) > 1:
            notes["combined_months"] = found
        return (found[-1] if found else None), notes
    return None, notes


def parse_month_year(text: str) -> str | None:
    """'October 2025' -> '2025-10'."""
    m = _MONTH_YEAR_RE.search(text or "")
    return month_period(int(m.group(2)), MONTHS[m.group(1).lower()]) if m else None


_RELEASE_TYPE_PATTERNS = [
    ("ADVANCE", re.compile(r"\badvance\b", re.I)),
    ("SECOND", re.compile(r"\bsecond estimate\b", re.I)),
    ("THIRD", re.compile(r"\bthird estimate\b", re.I)),
    ("UPDATED", re.compile(r"\bupdated estimate\b", re.I)),
]


def gdp_release_type(title: str) -> str | None:
    for name, pat in _RELEASE_TYPE_PATTERNS:
        if pat.search(title):
            return name
    return None


# --------------------------------------------------------------- identity
def make_event_id(agency: str, id_key: str, period: str, release_type: str | None = None) -> str:
    parts = [agency.upper(), id_key.upper(), period]
    if release_type:
        parts.append(release_type.upper())
    return ":".join(parts)


def clean_title(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").replace("\xa0", " ")).strip()


class EventCatalog:
    """Maps official source titles to canonical event definitions."""

    def __init__(self, event_defs: dict[str, dict[str, Any]], allow_unvalidated: bool = False):
        self.defs = event_defs
        self.allow_unvalidated = allow_unvalidated
        self._compiled: list[tuple[str, str, re.Pattern[str]]] = []
        for key, d in event_defs.items():
            for m in d.get("match") or []:
                self._compiled.append((m["source"], key, re.compile(m["pattern"], re.I)))

    def match(self, source: str, title: str) -> str | None:
        t = clean_title(title)
        for src, key, pat in self._compiled:
            if src == source and pat.search(t):
                return key
        return None

    def get(self, key: str) -> dict[str, Any]:
        return self.defs[key]

    def importance(self, key: str, release_type: str | None = None) -> int:
        d = self.defs[key]
        by_rt = d.get("importance_by_release_type") or {}
        if release_type and release_type in by_rt:
            return int(by_rt[release_type])
        return int(d["importance"])

    def event_id(self, key: str, period: str, release_type: str | None = None) -> str:
        d = self.defs[key]
        return make_event_id(d["agency"], d["id_key"], period, release_type)

    def parser_for(self, key: str) -> str | None:
        """Actual-parser name if it is trusted for production polling."""
        a = self.defs[key].get("actual") or {}
        name = a.get("parser")
        if not name or name == "none":
            return None
        if a.get("validated") == "real_fixture" or self.allow_unvalidated:
            return name
        return None

    def parser_status(self, key: str) -> str:
        a = self.defs[key].get("actual") or {}
        if not a.get("parser") or a.get("parser") == "none":
            return "unsupported"
        return {"real_fixture": "supported", "synthetic_fixture": "implemented_unvalidated"}.get(
            a.get("validated"), "unsupported")
