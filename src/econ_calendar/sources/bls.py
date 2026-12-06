"""BLS adapter: schedule from the official ICS feed + per-release schedule pages,
actuals from the BLS API.

The ICS feed gives each release's date and time under a bare title such as
"Consumer Price Index", with no reference period. The period (and the
Productivity and Costs P/R estimate) is taken from BLS's own per-release
schedule pages, matched to the ICS entry by release date. Those pages also list
next year's dates before the ICS feed does. When the two disagree on a date
inside the ICS feed's coverage, the entry is reported and not stored.

BLS blocks automated clients that do not identify themselves; set
ECON_CAL_USER_AGENT with a real contact in .env. A 403 here is reported as a
source failure and the previously known schedule is kept (marked STALE).
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import date, datetime, time
from typing import Any

import icalendar
from bs4 import BeautifulSoup

from ..models import ParseFailure, ReleaseNotYetAvailable, ScheduleObservation, SourceConfidence
from ..normalize import ET, UTC, EventCatalog, clean_title, et_to_utc, extract_period, now_utc, utc_to_et
from ..parsers import bls_releases
from .base import BaseAdapter, FetchError, ScheduleResult

EASTERN_TZIDS = {"america/new_york", "us-eastern", "us/eastern", "eastern standard time", "est5edt", "eastern"}


def _dtstart_utc(component: Any) -> tuple[datetime, bool]:
    prop = component.get("DTSTART")
    if prop is None:
        raise ParseFailure("VEVENT without DTSTART")
    value = prop.dt
    tzid = (prop.params.get("TZID") or "").lower()
    if isinstance(value, datetime):
        if value.tzinfo is not None and value.utcoffset() == UTC.utcoffset(None) and not tzid:
            return value.astimezone(UTC), True  # explicit UTC ("Z")
        if tzid and tzid not in EASTERN_TZIDS:
            # Unknown zone: only accept if icalendar resolved a real offset.
            if value.tzinfo is None:
                raise ParseFailure(f"unknown TZID {tzid!r}")
            return value.astimezone(UTC), True
        # BLS publishes all times in Eastern: interpret the wall clock in ET.
        wall = value.replace(tzinfo=None)
        return et_to_utc(wall.date(), wall.time()), True
    if isinstance(value, date):
        # All-day entry: date known, time not. Never guess a time silently.
        return et_to_utc(value, time(8, 30)), False
    raise ParseFailure(f"unsupported DTSTART {value!r}")


@dataclass(frozen=True)
class ScheduleRow:
    """One row of a BLS per-release schedule page."""

    period: str
    release_type: str | None
    release_date: date
    release_time: time | None
    label: str
    url: str
    content_hash: str | None = None
    snapshot_path: str | None = None


_ROW_DATE_RE = re.compile(r"^([A-Za-z]{3})[a-z]*\.?\s+(\d{1,2}),\s*(\d{4})$")
_ROW_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})\s*([AP])\.?M\.?$", re.I)
_MON3 = {m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct",
                                     "nov", "dec"), start=1)}
_ESTIMATE_RE = re.compile(r"\((P|R)\)\s*$")
ESTIMATE_TYPES = {"P": "PRELIMINARY", "R": "REVISED"}


def _row_date(text: str) -> date:
    m = _ROW_DATE_RE.match(clean_title(text))
    if not m or m.group(1).lower() not in _MON3:
        raise ParseFailure(f"unrecognised release date {text!r}")
    return date(int(m.group(3)), _MON3[m.group(1).lower()], int(m.group(2)))


def _row_time(text: str) -> time | None:
    m = _ROW_TIME_RE.match(clean_title(text))
    if not m:
        return None
    h, mi = int(m.group(1)) % 12, int(m.group(2))
    return time(h + (12 if m.group(3).upper() == "P" else 0), mi)


def parse_release_schedule(content: bytes, url: str, period_type: str, *, content_hash: str | None = None,
                           snapshot_path: str | None = None) -> tuple[list[ScheduleRow], list[str]]:
    """Parse a BLS per-release schedule page (table.release-list).

    Raises ParseFailure if the table is missing or its header is not the
    expected Reference Month | Release Date | Release Time (layout change).
    """
    soup = BeautifulSoup(content, "lxml")
    table = soup.select_one("table.release-list")
    if table is None:
        raise ParseFailure(f"BLS schedule page has no release-list table: {url}")
    head = [clean_title(th.get_text(" ")).lower() for th in table.select("thead th")]
    if head[:3] != ["reference month", "release date", "release time"]:
        raise ParseFailure(f"BLS schedule page header changed: {head!r} ({url})")
    rows: list[ScheduleRow] = []
    errors: list[str] = []
    for tr in table.select("tbody tr"):
        cells = [clean_title(td.get_text(" ")) for td in tr.find_all("td")]
        if len(cells) < 3:
            continue
        label = cells[0]
        est = _ESTIMATE_RE.search(label)
        period, _ = extract_period(label, period_type)
        if period is None:
            errors.append(f"{url}: no reference period in {label!r}")
            continue
        try:
            d = _row_date(cells[1])
        except ParseFailure as e:
            errors.append(f"{url}: {e}")
            continue
        rows.append(ScheduleRow(period=period, release_type=ESTIMATE_TYPES[est.group(1)] if est else None,
                                release_date=d, release_time=_row_time(cells[2]), label=label, url=url,
                                content_hash=content_hash, snapshot_path=snapshot_path))
    if not rows:
        raise ParseFailure(f"BLS schedule page lists no releases: {url}")
    return rows, errors


def parse_ics(content: bytes, url: str, catalog: EventCatalog, *, content_hash: str | None = None,
              snapshot_path: str | None = None, schedules: dict[str, list[ScheduleRow]] | None = None,
              window: tuple[datetime, datetime] | None = None,
              ) -> tuple[list[ScheduleObservation], list[str], list[str]]:
    """Parse the BLS ICS feed.

    schedules: per event key, the rows of that release's official schedule
    page. An ICS entry takes its period from the row with the same release
    date; without one, only a period stated in the ICS text itself is used.
    Rows dated after the feed's last entry become observations of
    their own (the ICS feed does not yet cover them). window limits which
    entries are reported as errors, so old history is not flagged each run.
    """
    try:
        cal = icalendar.Calendar.from_ical(content)
    except Exception as e:  # malformed source
        raise ParseFailure(f"BLS ICS unparseable: {e}") from e
    events = list(cal.walk("VEVENT"))
    if not events:
        raise ParseFailure("BLS ICS contains no VEVENT entries (unexpected layout)")
    schedules = schedules or {}
    out: list[ScheduleObservation] = []
    unmapped: list[str] = []
    errors: list[str] = []
    ics_dates: dict[str, set[date]] = {}
    ics_last: date | None = None  # the feed's coverage ends at its last entry (any release)

    def in_window(when: datetime) -> bool:
        return window is None or window[0] <= when < window[1]

    for ve in events:
        try:
            day = utc_to_et(_dtstart_utc(ve)[0]).date()
            ics_last = day if ics_last is None else max(ics_last, day)
        except (ParseFailure, ValueError):
            pass
        summary = clean_title(str(ve.get("SUMMARY", "")))
        desc = clean_title(str(ve.get("DESCRIPTION", "")))
        key = catalog.match("bls", summary)
        if key is None:
            unmapped.append(summary)
            continue
        d = catalog.get(key)
        try:
            when, verified = _dtstart_utc(ve)
        except (ParseFailure, ValueError) as e:
            errors.append(f"{summary}: {e}")
            continue
        et_day = utc_to_et(when).date()
        ics_dates.setdefault(key, set()).add(et_day)
        rows = [r for r in schedules.get(key, []) if r.release_date == et_day]
        extra: dict[str, Any] = {}
        release_type = None
        if len(rows) == 1:
            row = rows[0]
            period, release_type = row.period, row.release_type
            extra = {"period_source": row.url, "schedule_page_label": row.label}
            if verified and row.release_time is not None and utc_to_et(when).time() != row.release_time:
                if in_window(when):
                    errors.append(f"{summary} on {et_day}: ICS time {utc_to_et(when):%H:%M} differs from "
                                  f"schedule page {row.release_time:%H:%M}; not stored")
                continue
        elif len(rows) > 1:
            if in_window(when):
                errors.append(f"{summary} on {et_day}: schedule page lists {len(rows)} releases that day; not stored")
            continue
        else:
            period, extra = extract_period(f"{summary} {desc}", d["period_type"])
            if period is None:
                if in_window(when):
                    errors.append(f"no reference period stated for {summary!r} on {et_day}; not stored")
                continue
        out.append(ScheduleObservation(
            source="bls", agency="BLS", event_key=key, period=period, release_type=release_type,
            release_time_utc=when, time_verified=verified, source_title=summary, source_url=url,
            source_event_id=str(ve.get("UID")) if ve.get("UID") else None,
            source_confidence=SourceConfidence.PRIMARY_STRUCTURED, source_hash=content_hash,
            snapshot_path=snapshot_path, extra=extra))

    # Schedule-page rows the ICS feed does not cover (yet).
    for key, rows in schedules.items():
        covered = ics_dates.get(key, set())
        name = catalog.get(key)["name"]
        for row in rows:
            if row.release_date in covered:
                continue
            when = et_to_utc(row.release_date, row.release_time or time(8, 30))
            if ics_last is not None and row.release_date <= ics_last:
                if in_window(when):
                    errors.append(f"{name} {row.label}: schedule page date {row.release_date} is not in the ICS "
                                  "feed; not stored")
                continue
            out.append(ScheduleObservation(
                source="bls", agency="BLS", event_key=key, period=row.period, release_type=row.release_type,
                release_time_utc=when, time_verified=row.release_time is not None, source_title=name,
                source_url=row.url, source_confidence=SourceConfidence.PRIMARY_OFFICIAL_PAGE,
                source_hash=row.content_hash, snapshot_path=row.snapshot_path,
                extra={"period_source": row.url, "schedule_page_label": row.label,
                       "note": "listed on the BLS schedule page; not yet in the ICS feed"}))
    return out, unmapped, errors


class BLSAdapter(BaseAdapter):
    source = "bls"

    def _release_schedules(self, res: ScheduleResult) -> dict[str, list[ScheduleRow]]:
        template = self.cfg["schedule"].get("release_page")
        out: dict[str, list[ScheduleRow]] = {}
        if not template:
            return out
        for key, d in self.catalog.defs.items():
            slug = d.get("bls_schedule")
            if d.get("agency") != "BLS" or not slug:
                continue
            url = template.format(slug=slug)
            try:
                fr = self.client.fetch(url, purpose="schedule", event_key=key)
                rows, errors = parse_release_schedule(fr.content, url, d["period_type"],
                                                      content_hash=fr.content_hash, snapshot_path=fr.snapshot_path)
            except (FetchError, ParseFailure) as e:
                # Without the page, ICS entries for this release have no period:
                # the run is incomplete so known future events go STALE.
                res.complete = False
                res.errors.append(f"{slug} schedule page: {e}")
                if isinstance(e, ParseFailure):
                    self.store.record_parse_failure("bls", "release_schedule", str(e), url=url)
                continue
            for e in errors:
                self.store.record_parse_failure("bls", "release_schedule_row", e, url=url)
            res.errors += errors
            out[key] = rows
        return out

    def sync_schedule(self, start: datetime, end: datetime) -> ScheduleResult:
        res = ScheduleResult(source=self.source, window=(start, end))
        url = self.cfg["schedule"]["ics"]
        try:
            fr = self.client.fetch(url, purpose="schedule")
        except FetchError as e:
            res.complete = False
            res.errors.append(f"fetch failed: {e}")
            return res
        schedules = self._release_schedules(res)
        try:
            obs, unmapped, errors = parse_ics(fr.content, url, self.catalog, content_hash=fr.content_hash,
                                              snapshot_path=fr.snapshot_path, schedules=schedules,
                                              window=(start, end))
        except ParseFailure as e:
            res.complete = False
            res.errors.append(str(e))
            self.store.record_parse_failure("bls", "schedule", str(e), url=url, snapshot_path=fr.snapshot_path)
            return res
        for e in errors:
            self.store.record_parse_failure("bls", "schedule_entry", e, url=url, snapshot_path=fr.snapshot_path)
        res.observations = [o for o in obs if start <= o.release_time_utc < end]
        res.unmapped = unmapped
        res.errors += errors
        return res

    # ------------------------------------------------------------ releases
    def _api_key(self) -> str | None:
        return self.settings.get("BLS_API_KEY")

    def fetch_release(self, event: dict[str, Any]):
        parser_name = self.catalog.get(event["event_key"])["actual"]["parser"]
        spec = bls_releases.SPECS.get(parser_name)
        if spec is None:
            raise ParseFailure(f"no BLS parser {parser_name}")
        api = self.cfg["api"]
        key = self._api_key()
        limit = int(api["daily_budget_with_key"] if key else api["daily_budget_without_key"])
        day = now_utc().strftime("%Y-%m-%d")
        if not self.store.budget_use("bls_api", day, limit):
            raise ReleaseNotYetAvailable(f"BLS API daily budget ({limit}) exhausted; not polling")
        year = int(event["period"][:4])
        body: dict[str, Any] = {"seriesid": [s.series_id for s in spec.series],
                                "startyear": str(year - 1), "endyear": str(year)}
        if key:
            body.update(registrationkey=key, calculations=True)
        fr = self.client.fetch(api["url"], purpose="release", event_key=event["event_key"],
                               event_id=event["event_id"], method="POST", json_body=body,
                               min_interval=float(api["min_interval_seconds"]), max_retries=1)
        try:
            payload = json.loads(fr.content)
        except ValueError as e:
            raise ParseFailure(f"BLS API returned non-JSON: {e}") from e
        return bls_releases.parse_api_release(
            payload, parser_name, event_id=event["event_id"], period=event["period"],
            source_url=api["url"], content_hash=fr.content_hash, snapshot_path=fr.snapshot_path)


__all__ = ["BLSAdapter", "ScheduleRow", "parse_ics", "parse_release_schedule", "ET", "os"]
