from datetime import date

import pytest

from econ_calendar.models import ParseFailure, ReleaseNotYetAvailable
from econ_calendar.normalize import iso_et, iso_utc
from econ_calendar.parsers.bea_releases import find_release_link, parse_gdp, parse_personal_income_outlays
from econ_calendar.sources.bea import parse_schedule_html
from tests.conftest import fixture_bytes

URL = "https://www.bea.gov/news/schedule/full"


def test_bea_schedule_real_fixture(catalog):
    obs, unmapped, errors = parse_schedule_html(fixture_bytes("bea/schedule_full_2026.html"), URL, catalog)
    by = {catalog.event_id(o.event_key, o.period, o.release_type): o for o in obs}
    assert len(by) == len(obs), "duplicate canonical events within one page"
    g = by["BEA:GDP:2026-Q3:SECOND"]
    assert iso_et(g.release_time_utc) == "2026-11-25T08:30:00-05:00"
    assert iso_utc(g.release_time_utc) == "2026-11-25T13:30:00Z"
    adv = by["BEA:GDP:2026-Q3:ADVANCE"]                       # EDT side of DST
    assert iso_utc(adv.release_time_utc) == "2026-10-29T12:30:00Z"
    assert "BEA:PERSONAL_INCOME_OUTLAYS:2026-11" in by
    assert "BEA:INTERNATIONAL_TRADE:2025-12" in by           # "December and Annual 2025"
    assert by["BEA:INTERNATIONAL_TRADE:2025-12"].extra.get("includes_annual") == 2025
    assert any("by County" in u for u in unmapped)
    assert not errors
    assert all(o.source_confidence == "PRIMARY_OFFICIAL_PAGE" for o in obs)


def test_bea_next_year_schedule(catalog):
    obs, unmapped, errors = parse_schedule_html(fixture_bytes("bea/schedule_next_year_2027.html"), URL, catalog)
    ids = {catalog.event_id(o.event_key, o.period, o.release_type) for o in obs}
    assert "BEA:GDP:2026-Q4:ADVANCE" in ids
    assert "BEA:PERSONAL_INCOME_OUTLAYS:2026-12" in ids
    assert not errors
    assert any(u.startswith("TBA (no date yet)") for u in unmapped)


def test_bea_unexpected_layout(catalog):
    with pytest.raises(ParseFailure):
        parse_schedule_html(b"<html><body><table id='other'></table></body></html>", URL, catalog)


def test_pio_release_real_fixture():
    o = parse_personal_income_outlays(fixture_bytes("bea/release_pio_2026-10.html"),
                                      event_id="BEA:PERSONAL_INCOME_OUTLAYS:2026-10", period="2026-10",
                                      release_date=date(2026, 11, 25), source_url="https://www.bea.gov/x")
    m = {x.key: x for x in o.measures}
    assert o.headline.key == "pce_price_mom"
    assert m["pce_price_mom"].actual == 0.3 and m["pce_price_mom"].previous == 0.5
    assert m["core_pce_price_mom"].actual == 0.3 and m["core_pce_price_mom"].previous == 0.3
    assert m["personal_income_mom"].actual == 0.7
    assert m["personal_spending_mom"].actual == 0.3 and m["personal_spending_mom"].previous == 0.6


def test_pio_wrong_period_fails_closed():
    with pytest.raises(ParseFailure):
        parse_personal_income_outlays(fixture_bytes("bea/release_pio_2026-10.html"), event_id="e",
                                      period="2026-11", release_date=date(2026, 11, 25), source_url="u")


def test_pio_old_page_is_not_yet():
    with pytest.raises(ReleaseNotYetAvailable):
        parse_personal_income_outlays(fixture_bytes("bea/release_pio_2026-10.html"), event_id="e",
                                      period="2026-11", release_date=date(2026, 12, 23), source_url="u")


def test_gdp_second_estimate_real_fixture():
    o = parse_gdp(fixture_bytes("bea/release_gdp_2026-Q3_second.html"), event_id="BEA:GDP:2026-Q3:SECOND",
                  period="2026-Q3", release_type="SECOND", release_date=date(2026, 11, 25), source_url="u")
    m = {x.key: x for x in o.measures}
    assert m["real_gdp_saar"].actual == 4.3 and m["real_gdp_saar"].previous == 3.4
    assert m["gdp_core_pce_price_saar"].actual == 2.5
    assert m["real_gdi_saar"].previous is None   # "…" in the advance column
    assert o.extra["previous_is"] == "Advance Estimate"


def test_gdp_unsupported_release_type_fails_closed():
    with pytest.raises(ParseFailure):
        parse_gdp(fixture_bytes("bea/release_gdp_2026-Q3_second.html"), event_id="e", period="2026-Q3",
                  release_type="THIRD", release_date=date(2026, 11, 25), source_url="u")


def test_find_release_link():
    link = find_release_link(fixture_bytes("bea/current_releases_2026-11-30.html"),
                             "Personal Income and Outlays, October 2026", "https://www.bea.gov")
    assert link == "https://www.bea.gov/news/2026/personal-income-and-outlays-october-2026"
    assert find_release_link(fixture_bytes("bea/current_releases_2026-11-30.html"),
                             "Personal Income and Outlays, November 2026", "https://www.bea.gov") is None
