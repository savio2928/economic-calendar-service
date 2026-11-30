"""BEA adapter: schedule from www.bea.gov/news/schedule pages (HTML table),
actuals from the official news-release page found on the current-releases
index. The schedule page is never used as an actual-data source."""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any

from bs4 import BeautifulSoup

from ..models import ParseFailure, ReleaseNoLongerAvailable, ReleaseNotYetAvailable, ScheduleObservation, SourceConfidence
from ..normalize import (MONTHS, UTC, EventCatalog, clean_title, et_to_utc, extract_period, gdp_release_type,
                         parse_clock, parse_iso, utc_to_et)
from ..parsers import bea_releases
from .base import BaseAdapter, FetchError, ScheduleResult

_YEAR_RE = re.compile(r"Year\s+(\d{4})")
_DATE_RE = re.compile(r"^(January|February|March|April|May|June|July|August|September|October|November|December)"
                      r"\s+(\d{1,2})$", re.I)


def parse_schedule_html(content: bytes, url: str, catalog: EventCatalog, *, content_hash: str | None = None,
                        snapshot_path: str | None = None) -> tuple[list[ScheduleObservation], list[str], list[str]]:
    soup = BeautifulSoup(content, "lxml")
    table = soup.find("table", id="release-schedule-table")
    if table is None:
        raise ParseFailure("BEA schedule: table#release-schedule-table not found (unexpected layout)")
    th = table.find("th")
    m = _YEAR_RE.search(th.get_text(" ", strip=True) if th else "")
    if not m:
        raise ParseFailure("BEA schedule: 'Year YYYY' header not found")
    year = int(m.group(1))
    rows = table.select("tbody tr")
    if not rows:
        raise ParseFailure("BEA schedule: no rows")
    out: list[ScheduleObservation] = []
    unmapped: list[str] = []
    errors: list[str] = []
    for tr in rows:
        date_div = tr.select_one(".release-date")
        title_td = tr.select_one("td.release-title")
        if title_td is not None and date_div is None and "to be announced" in tr.get_text(" ", strip=True).lower():
            unmapped.append(f"TBA (no date yet): {clean_title(title_td.get_text(' ', strip=True))}")
            continue
        if date_div is None or title_td is None:
            errors.append("row without release-date/release-title cells")
            continue
        title = clean_title(title_td.get_text(" ", strip=True))
        key = catalog.match("bea", title)
        if key is None:
            unmapped.append(title)
            continue
        dm = _DATE_RE.match(clean_title(date_div.get_text(" ", strip=True)))
        if not dm:
            errors.append(f"{title}: unreadable date {date_div.get_text(strip=True)!r}")
            continue
        small = tr.select_one("td.scheduled-date small")
        t = parse_clock(small.get_text(" ", strip=True) if small else "")
        if t is None:
            errors.append(f"{title}: no release time on schedule; not stored")
            continue
        d = catalog.get(key)
        period, notes = extract_period(title, d["period_type"])
        if period is None:
            errors.append(f"{title}: no reference period in title; not stored")
            continue
        rtype = gdp_release_type(title) if key == "gdp" else None
        if key == "gdp" and rtype is None:
            errors.append(f"{title}: GDP estimate type not recognised; not stored")
            continue
        try:
            when = et_to_utc(date(year, MONTHS[dm.group(1).lower()], int(dm.group(2))), t)
        except ValueError as e:
            errors.append(f"{title}: {e}")
            continue
        out.append(ScheduleObservation(
            source="bea", agency=d["agency"], event_key=key, period=period, release_type=rtype,
            release_time_utc=when, source_title=title, source_url=url,
            source_confidence=SourceConfidence.PRIMARY_OFFICIAL_PAGE, source_hash=content_hash,
            snapshot_path=snapshot_path, extra=notes))
    return out, unmapped, errors


class BEAAdapter(BaseAdapter):
    source = "bea"

    def sync_schedule(self, start: datetime, end: datetime) -> ScheduleResult:
        res = ScheduleResult(source=self.source, window=(start, end))
        now_year = utc_to_et(self.now()).year
        pages = [("current_year", self.cfg["schedule"]["current_year"])]
        if utc_to_et(end).year > now_year:
            pages.append(("next_year", self.cfg["schedule"]["next_year"]))
        for name, url in pages:
            try:
                fr = self.client.fetch(url, purpose="schedule")
            except FetchError as e:
                res.complete = False
                res.errors.append(f"{name}: fetch failed: {e}")
                continue
            try:
                obs, unmapped, errors = parse_schedule_html(fr.content, url, self.catalog,
                                                            content_hash=fr.content_hash,
                                                            snapshot_path=fr.snapshot_path)
            except ParseFailure as e:
                res.complete = False
                res.errors.append(f"{name}: {e}")
                self.store.record_parse_failure("bea", "schedule", str(e), url=url, snapshot_path=fr.snapshot_path)
                continue
            for e in errors:
                self.store.record_parse_failure("bea", "schedule_entry", e, url=url, snapshot_path=fr.snapshot_path)
            res.observations += [o for o in obs if start <= o.release_time_utc < end]
            res.unmapped += unmapped
            res.errors += errors
        return res

    def fetch_release(self, event: dict[str, Any]):
        parser = self.catalog.get(event["event_key"])["actual"]["parser"]
        rel = self.cfg["releases"]
        idx = self.client.fetch(rel["index"], purpose="release_index", event_key=event["event_key"],
                                event_id=event["event_id"], max_retries=1)
        link = bea_releases.find_release_link(idx.content, event["source_title"] or "", rel["base"])
        rdate = utc_to_et(parse_iso(event["release_time_utc"])).date()
        if link is None and (utc_to_et(self.now()).date() - rdate).days > 3:
            raise ReleaseNoLongerAvailable(f"{event['source_title']!r} no longer on current releases index")
        if link is None:
            raise ReleaseNotYetAvailable(f"no link titled {event['source_title']!r} on current releases")
        fr = self.client.fetch(link, purpose="release", event_key=event["event_key"], event_id=event["event_id"],
                               max_retries=1)
        kw = dict(event_id=event["event_id"], period=event["period"], release_date=rdate, source_url=link,
                  content_hash=fr.content_hash, snapshot_path=fr.snapshot_path)
        if parser == "bea_personal_income_outlays":
            return bea_releases.parse_personal_income_outlays(fr.content, **kw)
        if parser == "bea_gdp":
            return bea_releases.parse_gdp(fr.content, release_type=event["release_type"], **kw)
        raise ParseFailure(f"unknown BEA parser {parser}")
