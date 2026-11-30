"""Census adapter: schedule from the economic-indicator list view (year URL
built dynamically), actuals from the official Briefing Room RSS feeds."""

from __future__ import annotations

import re
from datetime import date, datetime, time
from typing import Any

from bs4 import BeautifulSoup

from ..models import ParseFailure, ScheduleObservation, SourceConfidence
from ..normalize import EventCatalog, clean_title, et_to_utc, parse_iso, parse_month_year, utc_to_et
from ..parsers import census_releases
from .base import BaseAdapter, FetchError, ScheduleResult

_KEY_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})$")


def parse_listview(content: bytes, url: str, catalog: EventCatalog, *, content_hash: str | None = None,
                   snapshot_path: str | None = None) -> tuple[list[ScheduleObservation], list[str], list[str]]:
    soup = BeautifulSoup(content, "lxml")
    title = (soup.title.get_text() if soup.title else "").lower()
    table = soup.find("table", id="calendar")
    if table is None or "release schedule" not in title:
        raise ParseFailure("Census list view: table#calendar not found (unexpected layout or redirect)")
    out: list[ScheduleObservation] = []
    unmapped: list[str] = []
    errors: list[str] = []
    rows = table.find_all("tr")
    data_rows = 0
    for tr in rows:
        tds = tr.find_all("td")
        if len(tds) < 4 or tr.find("th"):
            continue
        data_rows += 1
        name = clean_title(tds[0].get_text(" ", strip=True))
        key = catalog.match("census", name)
        if key is None:
            unmapped.append(name)
            continue
        ck = tds[1].get("sorttable_customkey", "")
        m = _KEY_RE.match(ck)
        if not m:
            errors.append(f"{name}: no sortable date key {ck!r}")
            continue
        y, mo, d, hh, mm = map(int, m.groups())
        period = parse_month_year(tds[3].get_text(" ", strip=True))
        hidden = [td.get_text(strip=True) for td in tds[4:]]
        if period is None:
            errors.append(f"{name}: unreadable period {tds[3].get_text(strip=True)!r}")
            continue
        # Cross-check the hidden period identifier when present (A202510).
        if len(hidden) >= 2 and hidden[1].startswith("A") and hidden[1][1:7].isdigit():
            hp = f"{hidden[1][1:5]}-{hidden[1][5:7]}"
            if hp != period:
                errors.append(f"{name}: period text {period} != hidden id {hp}; not stored")
                continue
        try:
            when = et_to_utc(date(y, mo, d), time(hh, mm))
        except ValueError as e:
            errors.append(f"{name}: {e}")
            continue
        out.append(ScheduleObservation(
            source="census", agency=catalog.get(key)["agency"], event_key=key, period=period,
            release_time_utc=when, source_title=name, source_url=url,
            source_event_id="|".join(hidden) or None,
            source_confidence=SourceConfidence.PRIMARY_OFFICIAL_PAGE, source_hash=content_hash,
            snapshot_path=snapshot_path))
    if data_rows == 0:
        raise ParseFailure("Census list view: no data rows")
    return out, unmapped, errors


class CensusAdapter(BaseAdapter):
    source = "census"

    def listview_url(self, year: int) -> str:
        return self.cfg["schedule"]["listview"].format(year=year)

    def sync_schedule(self, start: datetime, end: datetime) -> ScheduleResult:
        res = ScheduleResult(source=self.source, window=(start, end))
        years = sorted({utc_to_et(start).year, utc_to_et(end).year})
        current_year = utc_to_et(self.now()).year
        for year in years:
            url = self.listview_url(year)
            try:
                fr = self.client.fetch(url, purpose="schedule")
                obs, unmapped, errors = parse_listview(fr.content, url, self.catalog, content_hash=fr.content_hash,
                                                       snapshot_path=fr.snapshot_path)
            except FetchError as e:
                res.errors.append(f"{year}: fetch failed: {e}")
                if year <= current_year:
                    res.complete = False
                continue
            except ParseFailure as e:
                # Next year's list view usually does not exist until late in the
                # year (census.gov redirects); that is expected, not a failure.
                if year > current_year:
                    res.errors.append(f"{year}: list view not published yet ({e})")
                    continue
                res.complete = False
                res.errors.append(f"{year}: {e}")
                self.store.record_parse_failure("census", "schedule", str(e), url=url, snapshot_path=fr.snapshot_path)
                continue
            for e in errors:
                self.store.record_parse_failure("census", "schedule_entry", e, url=url,
                                                snapshot_path=fr.snapshot_path)
            res.observations += [o for o in obs if start <= o.release_time_utc < end]
            res.unmapped += unmapped
            res.errors += errors
        return res

    def fetch_release(self, event: dict[str, Any]):
        d = self.catalog.get(event["event_key"])
        feed = d.get("census_rss")
        if not feed:
            raise ParseFailure(f"no Census RSS feed configured for {event['event_key']}")
        url = f"{self.cfg['releases']['rss_base']}{feed}.xml"
        fr = self.client.fetch(url, purpose="release", event_key=event["event_key"], event_id=event["event_id"],
                               max_retries=1)
        return census_releases.parse_census_release(
            fr.content, event_id=event["event_id"], period=event["period"],
            release_date_et=utc_to_et(parse_iso(event["release_time_utc"])).date(),
            headline_name=d.get("headline", d["name"]), unit=d.get("unit") or "%", source_url=url,
            content_hash=fr.content_hash, snapshot_path=fr.snapshot_path)
