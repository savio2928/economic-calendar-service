"""Federal Reserve adapter.

Schedule = FOMC meeting calendar (fomccalendars.htm: dates, SEP marker,
minutes release dates) merged with the Board's monthly calendar pages
(newsevents/YYYY-month.htm: exact times for FOMC statement, press
conference, minutes, Beige Book, G.17). A meeting whose exact time is not
yet on a monthly calendar page is stored with the Fed's normal time but
`time_verified = False`; it is upgraded once the monthly page confirms it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, time
from typing import Any

from bs4 import BeautifulSoup

from ..models import ParseFailure, ReleaseNotYetAvailable, ScheduleObservation, SourceConfidence
from ..normalize import MONTHS, EventCatalog, clean_title, et_to_utc, parse_clock, parse_iso, utc_to_et
from ..parsers import fed_releases
from .base import BaseAdapter, FetchError, ScheduleResult

CONVENTIONAL_STATEMENT = time(14, 0)
CONVENTIONAL_PRESSER = time(14, 30)
CONVENTIONAL_MINUTES = time(14, 0)

_MONTH_NAMES = "january|february|march|april|may|june|july|august|september|october|november|december"
_PANEL_RE = re.compile(r"^(\d{4}) FOMC Meetings$")
_DAYS_RE = re.compile(r"^(\d{1,2})(?:\s*-\s*(\d{1,2}))?(\*)?$")
_RELEASED_RE = re.compile(rf"Released\s+({_MONTH_NAMES})\s+(\d{{1,2}}),\s*(\d{{4}})", re.I)
_MEETING_OF_RE = re.compile(rf"Meeting of\s+({_MONTH_NAMES})\s+(\d{{1,2}})(?:\s*-\s*(?:({_MONTH_NAMES})\s+)?(\d{{1,2}}))?",
                            re.I)


@dataclass
class Meeting:
    start: date
    end: date
    sep: bool
    minutes_released: date | None = None
    has_press_conference_link: bool = False
    statement_url: str | None = None
    minutes_url: str | None = None


@dataclass
class MonthEntry:
    section: str
    title: str
    subtitle: str
    time: time | None
    days: list[int] = field(default_factory=list)


def parse_fomc_calendar(content: bytes) -> list[Meeting]:
    soup = BeautifulSoup(content, "lxml")
    meetings: list[Meeting] = []
    panels = 0
    for panel in soup.select("div.panel"):
        head = panel.select_one(".panel-heading")
        m = _PANEL_RE.match(clean_title(head.get_text(" ", strip=True))) if head else None
        if not m:
            continue
        panels += 1
        year = int(m.group(1))
        for row in panel.select("div.fomc-meeting"):
            month_el = row.select_one(".fomc-meeting__month")
            date_el = row.select_one(".fomc-meeting__date")
            if month_el is None or date_el is None:
                raise ParseFailure("FOMC row without month/date cells (unexpected layout)")
            month_txt = clean_title(month_el.get_text(" ", strip=True)).lower()
            date_txt = clean_title(date_el.get_text(" ", strip=True))
            if "notation" in date_txt.lower() or "unscheduled" in date_txt.lower() or "cancel" in date_txt.lower():
                continue
            parts = re.split(r"[/-]", month_txt)
            months = [_abbr(p) for p in parts if p.strip()]
            dm = _DAYS_RE.match(date_txt.replace(" ", ""))
            if not dm:
                raise ParseFailure(f"FOMC date cell unreadable: {date_txt!r}")
            d1 = int(dm.group(1))
            d2 = int(dm.group(2) or d1)
            m1, m2 = months[0], months[-1]
            if m2 < m1:
                raise ParseFailure(f"FOMC month order unreadable: {month_txt!r}")
            start, end = date(year, m1, d1), date(year, m2, d2)
            if end < start:
                raise ParseFailure(f"FOMC meeting end before start: {month_txt} {date_txt}")
            text = row.get_text(" ", strip=True)
            rel = _RELEASED_RE.search(text)
            mt = None
            if rel:
                mt = date(int(rel.group(3)), MONTHS[rel.group(1).lower()], int(rel.group(2)))
            links = {a.get_text(" ", strip=True): a["href"] for a in row.find_all("a", href=True)}
            stmt = next((h for t, h in links.items() if t == "HTML" and "pressreleases/monetary" in h), None)
            mins = next((h for h in links.values() if "fomcminutes" in h and h.endswith(".htm")), None)
            meetings.append(Meeting(start=start, end=end, sep=bool(dm.group(3)), minutes_released=mt,
                                    has_press_conference_link=any("presconf" in h for h in links.values()),
                                    statement_url=stmt, minutes_url=mins))
    if panels == 0 or not meetings:
        raise ParseFailure("FOMC calendar: no 'YYYY FOMC Meetings' panels found (unexpected layout)")
    return meetings


def _abbr(p: str) -> int:
    p = p.strip().lower()[:3]
    for name, num in MONTHS.items():
        if name.startswith(p):
            return num
    raise ParseFailure(f"unknown month {p!r}")


def month_page_links(index_html: bytes, base: str) -> dict[str, str]:
    """{'2026-12': 'https://.../newsevents/2026-december.htm', ...} from calendar.htm."""
    soup = BeautifulSoup(index_html, "lxml")
    out: dict[str, str] = {}
    for a in soup.find_all("a", href=True):
        m = re.match(rf"^({_MONTH_NAMES})\s+(\d{{4}})$", clean_title(a.get_text(" ", strip=True)), re.I)
        if m and "/newsevents/" in a["href"]:
            key = f"{int(m.group(2)):04d}-{MONTHS[m.group(1).lower()]:02d}"
            out[key] = a["href"] if a["href"].startswith("http") else base.rstrip("/") + a["href"]
    if not out:
        raise ParseFailure("Fed calendar index: no month links found")
    return out


def parse_month_calendar(content: bytes) -> list[MonthEntry]:
    soup = BeautifulSoup(content, "lxml")
    article = soup.select_one("#article") or soup
    entries: list[MonthEntry] = []
    section = None
    found_sections = 0
    for el in article.find_all("div", recursive=True):
        classes = el.get("class") or []
        if "cal-nojs__rowTitle" in classes:
            section = clean_title(el.get_text(" ", strip=True))
            found_sections += 1
            continue
        if "panel-body" in classes and section:
            row = el.find("div", class_="row")
            if row is None:
                continue
            cols = row.find_all("div", recursive=False)
            if len(cols) < 3:
                continue
            t = parse_clock(cols[0].get_text(" ", strip=True))
            ps = [clean_title(p.get_text(" ", strip=True)) for p in cols[1].find_all("p")]
            ps = [p for p in ps if p]
            title = ps[0] if ps else ""
            subtitle = " ".join(ps[1:])
            days = [int(x) for x in re.findall(r"\d{1,2}", cols[-1].get_text(" ", strip=True))]
            entries.append(MonthEntry(section=section, title=title, subtitle=subtitle, time=t, days=days))
    if found_sections == 0:
        raise ParseFailure("Fed monthly calendar: no section headers (unexpected layout)")
    return entries


def build_observations(meetings: list[Meeting], month_pages: dict[str, tuple[list[MonthEntry], str, str | None]],
                       catalog: EventCatalog, fomc_url: str, fomc_hash: str | None,
                       fomc_snapshot: str | None) -> tuple[list[ScheduleObservation], list[str], list[str]]:
    """month_pages: {'2026-12': (entries, url, content_hash)}."""
    obs: list[ScheduleObservation] = []
    unmapped: list[str] = []
    errors: list[str] = []
    by_end = {m.end: m for m in meetings}
    confirmed: dict[tuple[str, str], tuple[datetime, str, str | None]] = {}

    def add(key: str, period: str, when: datetime, verified: bool, title: str, url: str, h: str | None,
            snap: str | None = None, extra: dict[str, Any] | None = None) -> None:
        obs.append(ScheduleObservation(
            source="fed", agency="FED", event_key=key, period=period, release_time_utc=when,
            time_verified=verified, source_title=title, source_url=url,
            source_confidence=SourceConfidence.PRIMARY_OFFICIAL_PAGE, source_hash=h, snapshot_path=snap,
            extra=extra or {}))

    # 1) exact times from monthly calendar pages
    for ym, (entries, url, h) in sorted(month_pages.items()):
        y, mo = int(ym[:4]), int(ym[5:])
        for e in entries:
            key = catalog.match("fed", e.title)
            if key is None:
                if e.section not in ("Speeches", "Testimony", "Other", "Statistical Releases"):
                    unmapped.append(e.title)
                continue
            if e.time is None or len(e.days) != 1:
                errors.append(f"{ym} {e.title}: time/day not unique ({e.time}, {e.days}); not stored")
                continue
            rd = date(y, mo, e.days[0])
            when = et_to_utc(rd, e.time)
            if key in ("fomc_decision", "fomc_press_conference"):
                if rd not in by_end:
                    errors.append(f"{ym} {e.title} on {rd} has no matching FOMC meeting end date")
                    continue
                period = rd.isoformat()
            elif key == "fomc_minutes":
                mm = _MEETING_OF_RE.search(e.subtitle)
                if not mm:
                    errors.append(f"{ym} FOMC Minutes without 'Meeting of ...' subtitle")
                    continue
                m_month = MONTHS[(mm.group(3) or mm.group(1)).lower()]
                m_day = int(mm.group(4) or mm.group(2))
                m_year = y if m_month <= mo else y - 1
                period = date(m_year, m_month, m_day).isoformat()
            else:  # release_month events (Beige Book, G.17)
                period = ym
            confirmed[(key, period)] = (when, url, h)
            add(key, period, when, True, e.title, url, h)

    # 2) meetings from the FOMC calendar; conventional time only if not confirmed
    for m in meetings:
        p = m.end.isoformat()
        dec = confirmed.get(("fomc_decision", p))
        if dec is None:
            add("fomc_decision", p, et_to_utc(m.end, CONVENTIONAL_STATEMENT), False, "FOMC Meeting", fomc_url,
                fomc_hash, fomc_snapshot, {"time_basis": "fed_normal_practice_unverified"})
        if m.sep:
            when, url, h = dec if dec else (et_to_utc(m.end, CONVENTIONAL_STATEMENT), fomc_url, fomc_hash)
            add("fomc_sep", p, when, dec is not None, "Summary of Economic Projections", url, h,
                extra={"derived_from": "FOMC calendar '*' marker"})
        if m.has_press_conference_link and ("fomc_press_conference", p) not in confirmed:
            add("fomc_press_conference", p, et_to_utc(m.end, CONVENTIONAL_PRESSER), False, "FOMC Press Conference",
                fomc_url, fomc_hash, fomc_snapshot, {"time_basis": "fed_normal_practice_unverified"})
        if m.minutes_released and ("fomc_minutes", p) not in confirmed:
            add("fomc_minutes", p, et_to_utc(m.minutes_released, CONVENTIONAL_MINUTES), False, "FOMC Minutes",
                fomc_url, fomc_hash, fomc_snapshot, {"time_basis": "fed_normal_practice_unverified",
                                                     "minutes_url": m.minutes_url})
    return obs, unmapped, errors


class FedAdapter(BaseAdapter):
    source = "fed"

    def sync_schedule(self, start: datetime, end: datetime) -> ScheduleResult:
        res = ScheduleResult(source=self.source, window=(start, end))
        sc = self.cfg["schedule"]
        try:
            fr = self.client.fetch(sc["fomc_calendar"], purpose="schedule")
            meetings = parse_fomc_calendar(fr.content)
        except (FetchError, ParseFailure) as e:
            res.complete = False
            res.errors.append(f"fomc calendar: {e}")
            if isinstance(e, ParseFailure):
                self.store.record_parse_failure("fed", "schedule", str(e), url=sc["fomc_calendar"])
            return res
        month_pages: dict[str, tuple[list[MonthEntry], str, str | None]] = {}
        try:
            idx = self.client.fetch(sc["calendar_index"], purpose="schedule")
            links = month_page_links(idx.content, sc["base"])
        except (FetchError, ParseFailure) as e:
            res.complete = False
            res.errors.append(f"calendar index: {e}")
            links = {}
        s_et, e_et = utc_to_et(start), utc_to_et(end)
        want = []
        y, mo = s_et.year, s_et.month
        while (y, mo) <= (e_et.year, e_et.month):
            want.append(f"{y:04d}-{mo:02d}")
            y, mo = (y + 1, 1) if mo == 12 else (y, mo + 1)
        for ym in want:
            url = links.get(ym)
            if url is None:
                res.errors.append(f"monthly calendar {ym} not published yet")
                continue
            try:
                mf = self.client.fetch(url, purpose="schedule")
                month_pages[ym] = (parse_month_calendar(mf.content), url, mf.content_hash)
            except (FetchError, ParseFailure) as e:
                res.complete = False
                res.errors.append(f"monthly calendar {ym}: {e}")
        obs, unmapped, errors = build_observations(meetings, month_pages, self.catalog, sc["fomc_calendar"],
                                                   fr.content_hash, fr.snapshot_path)
        for e in errors:
            self.store.record_parse_failure("fed", "schedule_entry", e, url=sc["fomc_calendar"])
        res.observations = [o for o in obs if start <= o.release_time_utc < end]
        res.unmapped, res.errors = unmapped, res.errors + errors
        return res

    def fetch_release(self, event: dict[str, Any]):
        parser = self.catalog.get(event["event_key"])["actual"]["parser"]
        meeting = date.fromisoformat(event["period"])
        rel = self.cfg["releases"]
        if parser == "fed_fomc_statement":
            url = rel["statement"].format(date=meeting.strftime("%Y%m%d"))
        elif parser == "fed_fomc_minutes":
            url = rel["minutes"].format(date=meeting.strftime("%Y%m%d"))
        else:
            raise ParseFailure(f"unknown Fed parser {parser}")
        try:
            fr = self.client.fetch(url, purpose="release", event_key=event["event_key"], event_id=event["event_id"],
                                   max_retries=1, accept_404=True)
        except FetchError as e:
            if e.status == 404:
                raise ReleaseNotYetAvailable(f"{url} not published yet") from e
            raise
        rdate = utc_to_et(parse_iso(event["release_time_utc"])).date()
        if parser == "fed_fomc_statement":
            return fed_releases.parse_fomc_statement(fr.content, event_id=event["event_id"], period=event["period"],
                                                     release_date=rdate, source_url=url,
                                                     content_hash=fr.content_hash, snapshot_path=fr.snapshot_path)
        return fed_releases.parse_fomc_minutes(fr.content, event_id=event["event_id"], period=event["period"],
                                               source_url=url, content_hash=fr.content_hash,
                                               snapshot_path=fr.snapshot_path)
