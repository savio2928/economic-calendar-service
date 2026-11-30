from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from econ_calendar.api import create_app
from econ_calendar.collector import Collector
from tests.helpers import full_fixture_transport, no_sleep

NOW = datetime(2026, 11, 30, 4, 0, tzinfo=timezone.utc)
# Monday Dec 7 2026, 13:00Z = 08:00 ET: before Dec 8 trade release
LATER = datetime(2026, 12, 8, 13, 12, tzinfo=timezone.utc)


@pytest.fixture
def client(settings, store):
    t = full_fixture_transport()
    t.add("https://www.census.gov/economic-indicators/retail_sales.xml", "census/rss_retail_sales.xml")
    c = Collector(settings, store, transport=t, sleep=no_sleep, now_fn=lambda: NOW)
    c.sync(now=NOW)
    c.backfill(now=NOW)
    store.heartbeat("daemon", 1, {"ok": True}, now=LATER)
    return TestClient(create_app(settings, now_fn=lambda: LATER))


def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200 and r.json()["db_ok"] is True and r.json()["status"] == "OK"


def test_today_and_week(client):
    today = client.get("/calendar/today").json()["events"]
    assert any(e["event_id"] == "BEA:INTERNATIONAL_TRADE:2026-10" and e["time"] == "08:30" for e in today)
    assert all(e["date"] == "2026-12-08" and e["timezone"] == "America/New_York" for e in today)
    week = client.get("/calendar/week").json()["events"]
    assert any(e["event_id"] == "FED:FOMC_DECISION:2026-12-09" for e in week)
    assert all(e["forecast"] is None for e in week)
    assert all(e["source_quality"] == "official" and e["source_url"].startswith("https://") for e in week)


def test_tomorrow_high_impact_next(client):
    tm = client.get("/calendar/tomorrow").json()["events"]
    assert {e["event_id"] for e in tm} >= {"FED:FOMC_DECISION:2026-12-09", "FED:FOMC_SEP:2026-12-09"}
    hi = client.get("/calendar/high-impact").json()["events"]
    assert hi and all(e["importance"] >= 4 for e in hi)
    n = client.get("/calendar/next").json()
    assert n["event"]["event_id"] == "BEA:INTERNATIONAL_TRADE:2026-10" and n["minutes_until_release"] == 18


def test_event_detail_includes_provenance_and_history(client):
    r = client.get("/calendar/events/CENSUS:RETAIL_SALES:2026-10").json()
    ev = r["event"]
    assert ev["actual"] == 0.2 and ev["release_source_url"] and ev["parser_version"]
    assert r["history"] and r["history"][0]["field_name"] == "__created__"
    assert client.get("/calendar/events/NOPE").status_code == 404


def test_claude_context(client):
    ctx = client.get("/calendar/claude-context").json()
    assert ctx["market_timezone"] == "America/New_York"
    assert ctx["next_event"]["event_id"] == "BEA:INTERNATIONAL_TRADE:2026-10"
    assert ctx["next_event"]["minutes_until_release"] == 18
    assert ctx["next_event"]["forecast"] is None
    assert ctx["warnings"][0] == "No verified consensus forecast provider configured."
    assert "<" not in str(ctx)  # no raw HTML


def test_no_mutation_endpoints(client):
    assert client.post("/calendar/today").status_code == 405
    assert client.delete("/calendar/events/X").status_code == 405


def test_default_binding_is_localhost(settings):
    assert settings.api_host == "127.0.0.1" and settings.api_port == 8765


def test_upcoming_event_shows_last_official_value_as_previous(client):
    rows = client.get("/calendar/high-impact").json()["events"]
    rs = [r for r in rows if r["event_id"] == "CENSUS:RETAIL_SALES:2026-11"]
    assert rs and rs[0]["actual"] is None and rs[0]["previous"] == 0.2 and rs[0]["status"] == "scheduled"
