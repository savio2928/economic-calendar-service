"""Release capture through adapters against fixtures (CP4)."""

from datetime import datetime, timezone

from econ_calendar.collector import Collector
from econ_calendar.models import ScheduleObservation, SourceConfidence
from econ_calendar.normalize import parse_iso
from tests.helpers import FixtureTransport, full_fixture_transport, no_sleep

NOW = datetime(2026, 11, 30, 4, 0, tzinfo=timezone.utc)


def col(settings, store, t, now=NOW):
    return Collector(settings, store, transport=t, sleep=no_sleep, now_fn=lambda: now)


def seed(store, key, period, when, source, agency, title, rtype=None):
    store.upsert_schedule([ScheduleObservation(
        source=source, agency=agency, event_key=key, period=period, release_type=rtype,
        release_time_utc=parse_iso(when), source_title=title, source_url=f"https://{source}.gov/",
        source_confidence=SourceConfidence.PRIMARY_OFFICIAL_PAGE)], NOW)


def test_capture_census_retail_sales(settings, store):
    seed(store, "retail_sales", "2026-10", "2026-11-17T13:30:00Z", "census", "CENSUS", "Advance Monthly Sales")
    t = FixtureTransport().add("https://www.census.gov/economic-indicators/retail_sales.xml",
                               "census/rss_retail_sales.xml")
    assert col(settings, store, t).capture("CENSUS:RETAIL_SALES:2026-10") == "captured"
    e = store.get_event("CENSUS:RETAIL_SALES:2026-10")
    assert e["actual"] == 0.2 and e["revised_previous"] == 0.8 and e["previous"] is None
    assert e["status"] == "RELEASE_CAPTURED" and e["release_snapshot_path"]
    assert e["release_source_url"] == "https://www.census.gov/economic-indicators/retail_sales.xml"


def test_capture_bea_pio_via_index(settings, store):
    seed(store, "personal_income_outlays", "2026-10", "2026-11-25T13:30:00Z", "bea", "BEA",
         "Personal Income and Outlays, October 2026")
    t = FixtureTransport()
    t.add("https://www.bea.gov/news/current-releases", "bea/current_releases_2026-11-30.html")
    t.add("https://www.bea.gov/news/2026/personal-income-and-outlays-october-2026", "bea/release_pio_2026-10.html")
    assert col(settings, store, t).capture("BEA:PERSONAL_INCOME_OUTLAYS:2026-10") == "captured"
    e = store.get_event("BEA:PERSONAL_INCOME_OUTLAYS:2026-10")
    assert e["actual"] == 0.3 and e["previous"] == 0.5
    import json
    keys = [m["key"] for m in json.loads(e["measures_json"])]
    assert keys[0] == "pce_price_mom" and "core_pce_price_mom" in keys


def test_capture_bea_gdp_second_uses_advance_as_previous(settings, store):
    seed(store, "gdp", "2026-Q3", "2026-11-25T13:30:00Z", "bea", "BEA",
         "GDP (Second Estimate) and Corporate Profits, 3rd Quarter 2026", "SECOND")
    t = FixtureTransport()
    t.add("https://www.bea.gov/news/current-releases", "bea/current_releases_2026-11-30.html")
    t.add("https://www.bea.gov/news/2026/gdp-second-estimate-and-corporate-profits-3rd-quarter-2026",
          "bea/release_gdp_2026-Q3_second.html")
    assert col(settings, store, t).capture("BEA:GDP:2026-Q3:SECOND") == "captured"
    e = store.get_event("BEA:GDP:2026-Q3:SECOND")
    assert e["actual"] == 4.3 and e["previous"] == 3.4


def test_capture_fomc_statement_404_then_published(settings, store):
    seed(store, "fomc_decision", "2026-10-28", "2026-10-28T18:00:00Z", "fed", "FED", "FOMC Meeting")
    url = "https://www.federalreserve.gov/newsevents/pressreleases/monetary20261028a.htm"
    t = FixtureTransport()
    c = col(settings, store, t)
    assert c.capture("FED:FOMC_DECISION:2026-10-28") == "not_yet"
    t.add(url, "fed/statement_monetary20261028a.htm")
    assert c.capture("FED:FOMC_DECISION:2026-10-28") == "captured"
    e = store.get_event("FED:FOMC_DECISION:2026-10-28")
    assert e["actual"] == 4.0 and e["unit"] == "%" and e["document_url"] == url


def test_capture_minutes(settings, store):
    seed(store, "fomc_minutes", "2026-10-28", "2026-11-18T19:00:00Z", "fed", "FED", "FOMC Minutes")
    t = FixtureTransport().add("https://www.federalreserve.gov/monetarypolicy/fomcminutes20261028.htm",
                               "fed/fomcminutes20261028.htm")
    assert col(settings, store, t).capture("FED:FOMC_MINUTES:2026-10-28") == "captured"
    e = store.get_event("FED:FOMC_MINUTES:2026-10-28")
    assert e["status"] == "RELEASE_CAPTURED" and e["actual"] is None and e["document_url"]


def test_capture_bls_cpi_api(settings, store):
    seed(store, "cpi", "2026-10", "2026-11-13T13:30:00Z", "bls", "BLS", "Consumer Price Index for October 2026")
    t = FixtureTransport().add("https://api.bls.gov/publicAPI/v2/timeseries/data/",
                               "bls/bls_api_cpi_CUSR0000SA0_2026-11-30.json")
    assert col(settings, store, t).capture("BLS:CPI:2026-10") == "captured"
    e = store.get_event("BLS:CPI:2026-10")
    assert e["actual"] == 0.4 and e["release_source_confidence"] == "PRIMARY_STRUCTURED"
    assert e["release_source_hash"] and e["release_snapshot_path"]
    assert t.calls == ["https://api.bls.gov/publicAPI/v2/timeseries/data/"]


def test_bls_budget_exhaustion_stops_polling(settings, store):
    seed(store, "cpi", "2026-10", "2026-11-13T13:30:00Z", "bls", "BLS", "CPI")
    t = FixtureTransport().add("https://api.bls.gov/publicAPI/v2/timeseries/data/",
                               "bls/bls_api_threshold_reached.json")
    c = col(settings, store, t)
    outcomes = [c.capture("BLS:CPI:2026-10") for _ in range(25)]
    assert set(outcomes) == {"not_yet"}
    assert len(t.calls) == 20  # daily_budget_without_key
    assert store.get_event("BLS:CPI:2026-10")["actual"] is None


def test_parse_failure_sets_status_and_never_invents(settings, store):
    seed(store, "retail_sales", "2026-09", "2026-11-17T13:30:00Z", "census", "CENSUS", "Advance Monthly Sales")
    t = FixtureTransport().add("https://www.census.gov/economic-indicators/retail_sales.xml",
                               "census/rss_retail_sales.xml")   # shows October on the same day -> mismatch
    assert col(settings, store, t).capture("CENSUS:RETAIL_SALES:2026-09") == "parse_failed"
    e = store.get_event("CENSUS:RETAIL_SALES:2026-09")
    assert e["status"] == "RELEASE_PUBLISHED_PARSE_FAILED" and e["actual"] is None
    assert store.table("parser_failures")[0]["event_id"] == "CENSUS:RETAIL_SALES:2026-09"


def test_unexpected_layout_is_parse_failure(settings, store):
    seed(store, "fomc_decision", "2026-10-28", "2026-10-28T18:00:00Z", "fed", "FED", "FOMC Meeting")
    t = FixtureTransport().add("https://www.federalreserve.gov/newsevents/pressreleases/monetary20261028a.htm",
                               "<html><body><div id='article'>redesigned page</div></body></html>")
    assert col(settings, store, t).capture("FED:FOMC_DECISION:2026-10-28") == "parse_failed"
    assert store.get_event("FED:FOMC_DECISION:2026-10-28")["actual"] is None


def test_unvalidated_parser_not_used(ppi_unvalidated, settings, store):
    seed(store, "ppi", "2026-10", "2026-11-14T13:30:00Z", "bls", "BLS", "PPI")
    t = FixtureTransport()
    assert col(settings, store, t).capture("BLS:PPI:2026-10") == "unsupported"
    assert t.calls == []


def test_backfill_after_sync(settings, store):
    t = full_fixture_transport()
    for f in ("retail_sales", "housing_starts", "home_sales", "durable_goods", "construction_value", "mfg_orders",
              "business_sales"):
        t.add(f"https://www.census.gov/economic-indicators/{f}.xml", f"census/rss_{f}.xml")
    t.add("https://www.bea.gov/news/current-releases", "bea/current_releases_2026-11-30.html")
    t.add("https://www.bea.gov/news/2026/personal-income-and-outlays-october-2026", "bea/release_pio_2026-10.html")
    t.add("https://www.bea.gov/news/2026/gdp-second-estimate-and-corporate-profits-3rd-quarter-2026",
          "bea/release_gdp_2026-Q3_second.html")
    t.add("https://www.federalreserve.gov/monetarypolicy/fomcminutes20261028.htm", "fed/fomcminutes20261028.htm")
    c = col(settings, store, t)
    c.sync(now=NOW)
    out = c.backfill(now=NOW)
    assert out["CENSUS:RETAIL_SALES:2026-10"] == "captured"
    assert out["BEA:PERSONAL_INCOME_OUTLAYS:2026-10"] == "captured"
    assert out["BEA:GDP:2026-Q3:SECOND"] == "captured"
    assert out["FED:FOMC_MINUTES:2026-10-28"] == "captured"
    # nothing captured from an unsupported/unvalidated parser
    for e in store.all_events():
        if e["actual"] is not None:
            assert e["release_source_url"].startswith("https://")
