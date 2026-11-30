"""Census Economic Briefing Room RSS parser (official census.gov XML feeds).

Each feed item description ends with lines like
    "October 2026: +0.2* % Change<br>September 2026 (r): +0.8 % Change"
`*` / `°` are Census significance markers; they are stripped from the value
and recorded as flags. `(r)` marks a revised prior figure.
"""

from __future__ import annotations

import email.utils
import re
from datetime import date

from lxml import etree

from .. import PARSER_VERSION
from ..models import Measure, ParseFailure, ReleaseNoLongerAvailable, ReleaseNotYetAvailable, ReleaseObservation, SourceConfidence
from ..normalize import ET, parse_month_year

_LINE_RE = re.compile(
    r"(?P<label>(?:January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{4})"
    r"\s*(?P<rev>\(r\))?\s*:\s*(?P<val>[+\-−]?\d+(?:\.\d+)?)\s*(?P<flags>[*°]*)\s*%\s*Change(?P<what>[^<\n]*)",
    re.I)


def parse_rss_item(content: bytes) -> dict:
    try:
        root = etree.fromstring(content, parser=etree.XMLParser(resolve_entities=False, no_network=True))
    except etree.XMLSyntaxError as e:
        raise ParseFailure(f"Census RSS not XML: {e}") from e
    item = root.find("./channel/item")
    if item is None:
        raise ParseFailure("Census RSS has no <item> (unexpected layout)")
    desc = item.findtext("description") or ""
    pub = item.findtext("pubDate") or ""
    try:
        pub_dt = email.utils.parsedate_to_datetime(pub)
    except (TypeError, ValueError) as e:
        raise ParseFailure(f"Census RSS bad pubDate {pub!r}") from e
    lines = [m.groupdict() for m in _LINE_RE.finditer(desc)]
    return {"title": item.findtext("title"), "link": item.findtext("link"), "pub": pub_dt,
            "description": desc, "lines": lines}


def parse_census_release(content: bytes, *, event_id: str, period: str, release_date_et: date,
                         headline_name: str, unit: str, source_url: str, content_hash: str | None = None,
                         snapshot_path: str | None = None) -> ReleaseObservation:
    item = parse_rss_item(content)
    pub_date_et = item["pub"].astimezone(ET).date()
    if pub_date_et < release_date_et:
        raise ReleaseNotYetAvailable(f"feed still shows release of {pub_date_et}")
    if not item["lines"]:
        raise ParseFailure("Census RSS description has no '<Month YYYY>: x % Change' lines")
    cur = item["lines"][0]
    cur_period = parse_month_year(cur["label"])
    if cur_period is None:
        raise ParseFailure(f"cannot read period from {cur['label']!r}")
    if cur_period < period:
        raise ReleaseNotYetAvailable(f"feed shows {cur_period}, waiting for {period}")
    if cur_period > period and pub_date_et > release_date_et:
        raise ReleaseNoLongerAvailable(f"feed now shows {cur_period} (published {pub_date_et})")
    if cur_period != period or pub_date_et != release_date_et:
        raise ParseFailure(f"feed shows {cur_period} published {pub_date_et}; expected {period} on "
                           f"{release_date_et}")

    def num(s: str) -> float:
        return float(s.replace("−", "-"))

    prev = item["lines"][1] if len(item["lines"]) > 1 else None
    measure = Measure(key="headline_mom", name=headline_name, actual=num(cur["val"]),
                      previous=num(prev["val"]) if prev else None, unit=unit, derivation="official_published")
    return ReleaseObservation(
        event_id=event_id, period=period, measures=[measure], source_url=source_url,
        source_confidence=SourceConfidence.PRIMARY_OFFICIAL_PAGE, source_hash=content_hash,
        snapshot_path=snapshot_path, parser_version=PARSER_VERSION,
        published_prior_flagged_revised=bool(prev and prev["rev"]),
        extra={"significance_flags": cur["flags"] or None, "summary": re.sub(r"<[^>]+>", " ", item["description"]
                                                                                   ).strip()[:500],
               "census_pubdate": item["pub"].isoformat()})
