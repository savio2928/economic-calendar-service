"""Fixture-backed HTTP transport: tests never touch live websites."""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from typing import Callable

import httpx

FIXTURES = Path(__file__).resolve().parent / "fixtures"

Route = tuple[int, bytes, dict[str, str]] | Callable[[httpx.Request], httpx.Response]


class FixtureTransport(httpx.BaseTransport):
    def __init__(self, routes: dict[str, Route] | None = None):
        self.routes: dict[str, Route] = dict(routes or {})
        self.calls: list[str] = []
        self.counts: dict[str, int] = defaultdict(int)

    def add(self, url: str, body: bytes | str | Path, status: int = 200, headers: dict[str, str] | None = None):
        if isinstance(body, Path):
            body = body.read_bytes()
        elif isinstance(body, str):
            body = (FIXTURES / body).read_bytes() if (FIXTURES / body).is_file() else body.encode()
        self.routes[url] = (status, body, headers or {})
        return self

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.calls.append(url)
        self.counts[url] += 1
        route = self.routes.get(url)
        if route is None:
            return httpx.Response(404, content=b"not found", request=request)
        if callable(route):
            return route(request)
        status, body, headers = route
        return httpx.Response(status, content=body, headers=headers, request=request)


BLS_SCHEDULE_SLUGS = ("cpi", "empsit", "ppi", "jolts", "eci", "prod2", "ximpim")


def no_sleep(_s: float) -> None:
    return None


def full_fixture_transport() -> FixtureTransport:
    t = FixtureTransport()
    t.add("https://www.bls.gov/schedule/news_release/bls.ics", "bls_real/bls.ics",
          headers={"content-type": "text/calendar"})
    for slug in BLS_SCHEDULE_SLUGS:
        t.add(f"https://www.bls.gov/schedule/news_release/{slug}.htm", f"bls_real/schedule_{slug}.htm")
    t.add("https://www.bea.gov/news/schedule/full", "bea/schedule_full_2026.html")
    t.add("https://www.bea.gov/news/schedule/next-year", "bea/schedule_next_year_2027.html")
    t.add("https://www.census.gov/economic-indicators/calendar-listview-2026.html", "census/calendar_listview_2026.html")
    t.add("https://www.census.gov/economic-indicators/calendar-listview-2027.html",
          "census/calendar_listview_2027_redirected.html")
    t.add("https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm", "fed/fomccalendars_2026-11-30.htm")
    t.add("https://www.federalreserve.gov/newsevents/calendar.htm", "fed/calendar_index_2026-11-30.htm")
    t.add("https://www.federalreserve.gov/newsevents/2026-november.htm", "fed/calendar_2026-november.htm")
    t.add("https://www.federalreserve.gov/newsevents/2026-december.htm", "fed/calendar_2026-december.htm")
    return t
