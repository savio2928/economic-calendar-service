"""Federal Reserve FOMC statement and minutes parsers (federalreserve.gov HTML)."""

from __future__ import annotations

import re
from datetime import date
from fractions import Fraction

from bs4 import BeautifulSoup

from .. import PARSER_VERSION
from ..models import Measure, ParseFailure, ReleaseNotYetAvailable, ReleaseObservation, SourceConfidence
from ..normalize import MONTHS, clean_title

_FRAC = r"\d+(?:-\d+/\d+)?|\d+/\d+"
_DECISION_RE = re.compile(
    rf"The Committee decided to (?P<verb>maintain|raise|lower|increase|reduce)\s+the target range for the federal "
    rf"funds rate(?: by (?P<by>{_FRAC}) percentage point)?\s+(?:at|to)\s+(?P<lo>{_FRAC})\s+to\s+(?P<hi>{_FRAC})"
    r"\s+percent", re.I)
_DATE_RE = re.compile(r"^(January|February|March|April|May|June|July|August|September|October|November|December)"
                      r"\s+(\d{1,2}),\s*(\d{4})", re.I)
_VOTE_RE = re.compile(r"for release by a (\d+)\s*[–-]\s*(\d+) vote", re.I)


def _frac(s: str) -> float:
    """'3-3/4' -> 3.75, '4' -> 4.0, '1/4' -> 0.25."""
    if "-" in s:
        whole, part = s.split("-", 1)
        return float(int(whole) + Fraction(part))
    return float(Fraction(s))


def parse_fomc_statement(content: bytes, *, event_id: str, period: str, release_date: date, source_url: str,
                         content_hash: str | None = None, snapshot_path: str | None = None) -> ReleaseObservation:
    soup = BeautifulSoup(content, "lxml")
    art = soup.select_one("#article")
    if art is None:
        raise ParseFailure("FOMC statement page: #article not found (unexpected layout)")
    text = clean_title(art.get_text(" ", strip=True))
    if "issues FOMC statement" not in text:
        raise ParseFailure("page is not an FOMC statement press release")
    dm = _DATE_RE.match(text)
    if not dm:
        raise ParseFailure("FOMC statement date line not found")
    pdate = date(int(dm.group(3)), MONTHS[dm.group(1).lower()], int(dm.group(2)))
    if pdate < release_date:
        raise ReleaseNotYetAvailable(f"statement page dated {pdate}")
    if pdate != release_date:
        raise ParseFailure(f"statement dated {pdate}, expected {release_date}")
    matches = list(_DECISION_RE.finditer(text))
    if len(matches) != 1:
        raise ParseFailure(f"expected exactly one policy-decision sentence, found {len(matches)}")
    m = matches[0]
    lo, hi = _frac(m.group("lo")), _frac(m.group("hi"))
    if not (0 <= lo < hi <= 25 and abs((hi - lo) - 0.25) < 1e-9):
        raise ParseFailure(f"implausible target range {lo}-{hi}")
    verb = m.group("verb").lower()
    change = 0.0
    if verb in ("raise", "increase", "lower", "reduce"):
        if not m.group("by"):
            raise ParseFailure("rate change without 'by X percentage point'")
        change = _frac(m.group("by")) * (1 if verb in ("raise", "increase") else -1)
    vote = _VOTE_RE.search(text)
    measures = [
        Measure(key="fed_funds_upper", name="Fed Funds Target Rate (upper bound)", actual=hi, unit="%",
                derivation="official_published"),
        Measure(key="fed_funds_lower", name="Fed Funds Target Rate (lower bound)", actual=lo, unit="%",
                derivation="official_published"),
        Measure(key="fed_funds_change", name="Fed Funds Target Change", actual=change, unit="pp",
                derivation="official_published"),
    ]
    return ReleaseObservation(
        event_id=event_id, period=period, measures=measures, source_url=source_url,
        source_confidence=SourceConfidence.PRIMARY_OFFICIAL_PAGE, source_hash=content_hash,
        snapshot_path=snapshot_path, parser_version=PARSER_VERSION, document_url=source_url,
        extra={"decision": verb, "decision_sentence": m.group(0),
               "vote": f"{vote.group(1)}-{vote.group(2)}" if vote else None})


def parse_fomc_minutes(content: bytes, *, event_id: str, period: str, source_url: str,
                       content_hash: str | None = None, snapshot_path: str | None = None) -> ReleaseObservation:
    """Minutes have no numeric 'actual'; capture = the official document exists
    and is the minutes of the expected meeting."""
    soup = BeautifulSoup(content, "lxml")
    text = clean_title(soup.get_text(" ", strip=True))
    marker = "Minutes of the Federal Open Market Committee"
    pos = text.find(marker)
    if pos < 0:
        raise ParseFailure("page is not FOMC minutes")
    heading = text[pos + len(marker): pos + len(marker) + 60]
    meeting = date.fromisoformat(period)
    month = meeting.strftime("%B")
    if not re.match(rf"\s*(\w+\s+\d{{1,2}}\s*[–-]\s*)?{month}\s+(\d{{1,2}}\s*[–-]\s*)?{meeting.day},\s*{meeting.year}",
                    heading):
        raise ParseFailure(f"minutes page does not reference meeting ending {meeting}")
    return ReleaseObservation(
        event_id=event_id, period=period, measures=[], source_url=source_url,
        source_confidence=SourceConfidence.PRIMARY_OFFICIAL_PAGE, source_hash=content_hash,
        snapshot_path=snapshot_path, parser_version=PARSER_VERSION, document_url=source_url,
        extra={"document": "FOMC minutes"})
