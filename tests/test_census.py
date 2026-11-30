from datetime import date

import pytest

from econ_calendar.models import ParseFailure, ReleaseNoLongerAvailable, ReleaseNotYetAvailable
from econ_calendar.normalize import iso_et
from econ_calendar.parsers.census_releases import parse_census_release
from econ_calendar.sources.census import parse_listview
from tests.conftest import fixture_bytes

URL = "https://www.census.gov/economic-indicators/calendar-listview-2026.html"


def test_listview_real_fixture(catalog):
    obs, unmapped, errors = parse_listview(fixture_bytes("census/calendar_listview_2026.html"), URL, catalog)
    assert not errors
    ids = [catalog.event_id(o.event_key, o.period, o.release_type) for o in obs]
    assert len(ids) == len(set(ids)), "same-name/different-period rows must stay distinct, no duplicates"
    by = dict(zip(ids, obs))
    # Two New Residential Construction rows on 2026-01-09 for Sep and Oct 2025 periods.
    assert "CENSUS:NEW_RESIDENTIAL_CONSTRUCTION:2025-09" in by
    assert "CENSUS:NEW_RESIDENTIAL_CONSTRUCTION:2025-10" in by
    rs = by["CENSUS:RETAIL_SALES:2026-10"]
    assert iso_et(rs.release_time_utc) == "2026-11-17T08:30:00-05:00"
    assert rs.source_event_id == "A202611170830|A202610"
    # Joint release listed by Census maps to the BEA-owned canonical event.
    assert "BEA:INTERNATIONAL_TRADE:2026-10" in by
    assert "Business Formation Statistics" in unmapped


def test_listview_redirected_next_year_is_layout_failure(catalog):
    with pytest.raises(ParseFailure):
        parse_listview(fixture_bytes("census/calendar_listview_2027_redirected.html"), URL, catalog)


def _rel(feed, period, rdate):
    return parse_census_release(fixture_bytes(f"census/rss_{feed}.xml"), event_id="e", period=period,
                                release_date_et=rdate, headline_name="h", unit="%", source_url="u")


def test_retail_sales_rss_real_fixture():
    o = _rel("retail_sales", "2026-10", date(2026, 11, 17))
    assert o.headline.actual == 0.2 and o.headline.previous == 0.8
    assert o.published_prior_flagged_revised is True
    assert o.extra["significance_flags"] == "*"


def test_housing_starts_rss_real_fixture():
    o = _rel("housing_starts", "2026-10", date(2026, 11, 18))
    assert o.headline.actual == 9.9 and o.headline.previous == -7.0


def test_construction_rss_real_fixture():
    o = _rel("construction_value", "2026-09", date(2026, 11, 2))
    assert o.headline.actual == -1.9 and o.headline.previous == 2.0


def test_rss_not_yet_updated():
    with pytest.raises(ReleaseNotYetAvailable):
        _rel("retail_sales", "2026-11", date(2026, 12, 16))


def test_rss_superseded_for_backfill():
    with pytest.raises(ReleaseNoLongerAvailable):
        _rel("retail_sales", "2026-09", date(2026, 10, 16))


def test_rss_period_mismatch_same_day_fails_closed():
    with pytest.raises(ParseFailure):
        _rel("retail_sales", "2026-09", date(2026, 11, 17))


def test_rss_malformed():
    with pytest.raises(ParseFailure):
        parse_census_release(b"<rss><channel></channel></rss>", event_id="e", period="2026-10",
                             release_date_et=date(2026, 11, 17), headline_name="h", unit="%", source_url="u")
    with pytest.raises(ParseFailure):
        parse_census_release(b"not xml", event_id="e", period="2026-10",
                             release_date_et=date(2026, 11, 17), headline_name="h", unit="%", source_url="u")
