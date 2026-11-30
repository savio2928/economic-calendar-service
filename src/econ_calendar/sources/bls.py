"""BLS adapter: schedule from the official ICS feed, actuals from the BLS API.

BLS blocks automated clients that do not identify themselves; set
ECON_CAL_USER_AGENT with a real contact in .env. A 403 here is reported as a
source failure and the previously known schedule is kept (marked STALE).
"""

from __future__ import annotations

import json
import os
from datetime import date, datetime, time
from typing import Any

import icalendar

from ..models import ParseFailure, ReleaseNotYetAvailable, ScheduleObservation, SourceConfidence
from ..normalize import ET, UTC, EventCatalog, clean_title, et_to_utc, extract_period, now_utc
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


def parse_ics(content: bytes, url: str, catalog: EventCatalog, *, content_hash: str | None = None,
              snapshot_path: str | None = None) -> tuple[list[ScheduleObservation], list[str], list[str]]:
    try:
        cal = icalendar.Calendar.from_ical(content)
    except Exception as e:  # malformed source
        raise ParseFailure(f"BLS ICS unparseable: {e}") from e
    events = list(cal.walk("VEVENT"))
    if not events:
        raise ParseFailure("BLS ICS contains no VEVENT entries (unexpected layout)")
    out: list[ScheduleObservation] = []
    unmapped: list[str] = []
    errors: list[str] = []
    for ve in events:
        summary = clean_title(str(ve.get("SUMMARY", "")))
        desc = clean_title(str(ve.get("DESCRIPTION", "")))
        key = catalog.match("bls", summary)
        if key is None:
            unmapped.append(summary)
            continue
        d = catalog.get(key)
        period, notes = extract_period(f"{summary} {desc}", d["period_type"])
        if period is None:
            errors.append(f"no reference period stated for {summary!r}; not stored")
            continue
        try:
            when, verified = _dtstart_utc(ve)
        except (ParseFailure, ValueError) as e:
            errors.append(f"{summary}: {e}")
            continue
        out.append(ScheduleObservation(
            source="bls", agency="BLS", event_key=key, period=period, release_time_utc=when,
            time_verified=verified, source_title=summary, source_url=url,
            source_event_id=str(ve.get("UID")) if ve.get("UID") else None,
            source_confidence=SourceConfidence.PRIMARY_STRUCTURED, source_hash=content_hash,
            snapshot_path=snapshot_path, extra=notes))
    return out, unmapped, errors


class BLSAdapter(BaseAdapter):
    source = "bls"

    def sync_schedule(self, start: datetime, end: datetime) -> ScheduleResult:
        res = ScheduleResult(source=self.source, window=(start, end))
        url = self.cfg["schedule"]["ics"]
        try:
            fr = self.client.fetch(url, purpose="schedule")
        except FetchError as e:
            res.complete = False
            res.errors.append(f"fetch failed: {e}")
            return res
        try:
            obs, unmapped, errors = parse_ics(fr.content, url, self.catalog, content_hash=fr.content_hash,
                                              snapshot_path=fr.snapshot_path)
        except ParseFailure as e:
            res.complete = False
            res.errors.append(str(e))
            self.store.record_parse_failure("bls", "schedule", str(e), url=url, snapshot_path=fr.snapshot_path)
            return res
        for e in errors:
            self.store.record_parse_failure("bls", "schedule_entry", e, url=url, snapshot_path=fr.snapshot_path)
        res.observations = [o for o in obs if start <= o.release_time_utc < end]
        res.unmapped, res.errors = unmapped, errors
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


__all__ = ["BLSAdapter", "parse_ics", "ET", "os"]
