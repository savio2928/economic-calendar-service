"""End-to-end schedule sync against saved fixtures (no live web)."""

from datetime import datetime, timezone

from econ_calendar.collector import Collector
from tests.helpers import full_fixture_transport, no_sleep

NOW = datetime(2026, 11, 30, 4, 0, tzinfo=timezone.utc)


def make(settings, store, transport):
    return Collector(settings, store, transport=transport, sleep=no_sleep, now_fn=lambda: NOW)


def test_full_sync_all_sources(settings, store):
    t = full_fixture_transport()
    col = make(settings, store, t)
    out = col.sync(now=NOW)
    assert out["sources"]["bea"]["complete"] and out["sources"]["census"]["complete"]
    assert out["sources"]["fed"]["observations"] > 0 and out["sources"]["bls"]["observations"] > 0
    ids = [e["event_id"] for e in store.all_events()]
    assert len(ids) == len(set(ids))
    agencies = {e["agency"] for e in store.all_events()}
    assert agencies == {"BLS", "BEA", "CENSUS", "FED"}
    # every event carries provenance
    for e in store.all_events():
        assert e["source_url"].startswith("https://") and e["source_confidence"].startswith("PRIMARY_")
        assert e["forecast"] is None
        assert e["release_time_utc"].endswith("Z")
    # The trade release is listed by both BEA and Census -> one canonical event, two sources.
    tr = store.get_event("BEA:INTERNATIONAL_TRADE:2026-10")
    assert sorted(__import__("json").loads(tr["schedule_sources"])) == ["bea", "census"]
    assert tr["status"] != "SOURCE_CONFLICT"
    # December monthly page confirms the FOMC time.
    d = store.get_event("FED:FOMC_DECISION:2026-12-09")
    assert d["time_verified"] == 1 and d["release_time_utc"] == "2026-12-09T19:00:00Z"
    # Fed monthly pages for Jan/Feb 2027 are not published yet: reported, not fatal.
    assert any("2027-01 not published yet" in e for e in out["errors"])


def test_resync_is_idempotent(settings, store):
    t = full_fixture_transport()
    col = make(settings, store, t)
    col.sync(now=NOW)
    n1 = len(store.all_events())
    h1 = len(store.history())
    out = col.sync(now=NOW)
    assert len(store.all_events()) == n1
    assert out["totals"]["created"] == 0 and out["totals"]["rescheduled"] == 0
    assert len(store.history()) == h1  # no material change -> no new history rows


def test_source_outage_keeps_events_and_marks_stale(settings, store):
    t = full_fixture_transport()
    col = make(settings, store, t)
    col.sync(now=NOW)
    before = {e["event_id"] for e in store.all_events() if e["agency"] == "BEA"}
    t.add("https://www.bea.gov/news/schedule/full", b"down", status=503)
    t.add("https://www.bea.gov/news/schedule/next-year", b"down", status=503)
    out = col.sync(["bea"], now=NOW)
    assert out["success"] is False
    after = {e["event_id"] for e in store.all_events() if e["agency"] == "BEA"}
    assert before <= after
    future = [e for e in store.all_events() if e["agency"] == "BEA" and e["release_time_utc"] > "2026-11-30"]
    assert future and all(e["schedule_verification"] == "STALE" for e in future)


def test_bls_403_is_reported_and_nothing_invented(settings, store):
    t = full_fixture_transport()
    t.add("https://www.bls.gov/schedule/news_release/bls.ics", "bls/bls_ics_403_access_denied.html", status=403)
    out = make(settings, store, t).sync(["bls"], now=NOW)
    assert out["success"] is False
    assert [e for e in store.all_events() if e["agency"] == "BLS"] == []
    fetches = store.table("source_fetches")
    assert any(f["http_status"] == 403 and not f["success"] for f in fetches)
    # 403 is never retried
    assert t.counts["https://www.bls.gov/schedule/news_release/bls.ics"] == 1


def test_past_unsupported_events_marked(settings, store):
    make(settings, store, full_fixture_transport()).sync(now=NOW)
    e = store.get_event("CENSUS:ADVANCE_ECONOMIC_INDICATORS:2026-10")
    assert e["status"] == "RELEASED_NO_PARSER"
    f = store.get_event("FED:FOMC_DECISION:2026-12-09")
    assert f["status"] == "SCHEDULED"


def test_bls_real_feed_sync(settings, store):
    out = make(settings, store, full_fixture_transport()).sync(now=NOW, sources=["bls"])
    assert out["sources"]["bls"]["complete"]
    cpi = store.get_event("BLS:CPI:2026-11")
    assert cpi["release_time_utc"] == "2026-12-10T13:30:00Z" and cpi["importance"] == 5
    assert store.get_event("BLS:EMPLOYMENT_SITUATION:2026-11")["release_time_utc"] == "2026-12-04T13:30:00Z"
    assert store.get_event("BLS:CPI:2026-12")["release_time_utc"] == "2027-01-13T13:30:00Z"


def test_bls_schedule_page_outage_marks_incomplete(settings, store):
    t = full_fixture_transport()
    t.add("https://www.bls.gov/schedule/news_release/cpi.htm", "bls/bls_ics_403_access_denied.html", status=403)
    out = make(settings, store, t).sync(now=NOW, sources=["bls"])
    assert not out["sources"]["bls"]["complete"]
    assert store.get_event("BLS:CPI:2026-11") is None  # period unknown -> not invented
    assert store.get_event("BLS:PPI:2026-11") is not None  # other releases unaffected
    assert any("cpi schedule page" in e for e in out["errors"])
