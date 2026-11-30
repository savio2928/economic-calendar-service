from datetime import date

import pytest

from econ_calendar.models import ParseFailure, ReleaseNotYetAvailable
from econ_calendar.normalize import iso_et, iso_utc
from econ_calendar.parsers.fed_releases import parse_fomc_minutes, parse_fomc_statement
from econ_calendar.sources import federal_reserve as fr
from tests.conftest import fixture_bytes


def _obs(catalog, months=("november", "december")):
    meetings = fr.parse_fomc_calendar(fixture_bytes("fed/fomccalendars_2026-11-30.htm"))
    pages = {f"2026-{11 if m == 'november' else 12}": (
        fr.parse_month_calendar(fixture_bytes(f"fed/calendar_2026-{m}.htm")), f"https://x/{m}", None)
        for m in months}
    obs, unmapped, errors = fr.build_observations(meetings, pages, catalog, "https://fomc", None, None)
    return {catalog.event_id(o.event_key, o.period): o for o in obs}, obs, errors


def test_fomc_calendar_meetings():
    ms = fr.parse_fomc_calendar(fixture_bytes("fed/fomccalendars_2026-11-30.htm"))
    dec = [m for m in ms if m.end == date(2026, 12, 9)][0]
    assert dec.sep and dec.start == date(2026, 12, 8)
    oct_ = [m for m in ms if m.end == date(2026, 10, 28)][0]
    assert not oct_.sep and oct_.minutes_released == date(2026, 11, 18)
    assert not any(m.end == date(2025, 8, 22) for m in ms)  # notation vote skipped


def test_fed_observations_verified_times(catalog):
    by, obs, errors = _obs(catalog)
    assert not errors
    assert len(by) == len(obs), "no duplicate canonical Fed events"
    d = by["FED:FOMC_DECISION:2026-12-09"]
    assert d.time_verified and iso_utc(d.release_time_utc) == "2026-12-09T19:00:00Z"
    assert iso_et(by["FED:FOMC_PRESS_CONFERENCE:2026-12-09"].release_time_utc) == "2026-12-09T14:30:00-05:00"
    assert by["FED:FOMC_SEP:2026-12-09"].time_verified
    m = by["FED:FOMC_MINUTES:2026-12-09"]
    assert iso_et(m.release_time_utc) == "2026-12-30T14:00:00-05:00"
    assert iso_et(by["FED:FOMC_MINUTES:2026-10-28"].release_time_utc) == "2026-11-18T14:00:00-05:00"
    assert iso_et(by["FED:BEIGE_BOOK:2026-11"].release_time_utc) == "2026-11-25T14:00:00-05:00"
    assert iso_et(by["FED:INDUSTRIAL_PRODUCTION:2026-12"].release_time_utc) == "2026-12-16T09:15:00-05:00"


def test_unconfirmed_meeting_time_is_flagged(catalog):
    by, _, _ = _obs(catalog, months=("november",))
    d = by["FED:FOMC_DECISION:2026-12-09"]
    assert d.time_verified is False
    assert d.extra["time_basis"] == "fed_normal_practice_unverified"
    # EDT-side meeting conventional time
    assert iso_utc(by["FED:FOMC_DECISION:2026-06-17"].release_time_utc) == "2026-06-17T18:00:00Z"


def test_minutes_of_december_meeting_released_in_january(catalog):
    html = fixture_bytes("fed/calendar_2026-december.htm").replace(b"Meeting of December 8-9",
                                                                   b"Meeting of December 8-9")
    entries = fr.parse_month_calendar(html)
    assert any(e.title == "FOMC Minutes" for e in entries)


def test_month_page_links():
    links = fr.month_page_links(fixture_bytes("fed/calendar_index_2026-11-30.htm"), "https://www.federalreserve.gov")
    assert links["2026-04"].endswith("/newsevents/2026-04.htm")
    assert links["2026-12"].endswith("/newsevents/2026-december.htm")


def test_fomc_calendar_unexpected_layout():
    with pytest.raises(ParseFailure):
        fr.parse_fomc_calendar(b"<html><body><div class='panel'>nothing</div></body></html>")


def test_statement_hold_real_fixture():
    o = parse_fomc_statement(fixture_bytes("fed/statement_monetary20261028a.htm"), event_id="e",
                             period="2026-10-28", release_date=date(2026, 10, 28), source_url="u")
    m = {x.key: x.actual for x in o.measures}
    assert m == {"fed_funds_upper": 4.0, "fed_funds_lower": 3.75, "fed_funds_change": 0.0}
    assert o.extra["vote"] == "10-2" and o.extra["decision"] == "maintain"


def test_statement_hike_real_fixture():
    o = parse_fomc_statement(fixture_bytes("fed/statement_monetary20260916a.htm"), event_id="e",
                             period="2026-09-16", release_date=date(2026, 9, 16), source_url="u")
    m = {x.key: x.actual for x in o.measures}
    assert m["fed_funds_change"] == 0.25 and m["fed_funds_upper"] == 4.0


def test_statement_wrong_date():
    with pytest.raises(ReleaseNotYetAvailable):
        parse_fomc_statement(fixture_bytes("fed/statement_monetary20261028a.htm"), event_id="e",
                             period="2026-12-09", release_date=date(2026, 12, 9), source_url="u")


def test_statement_non_statement_page():
    with pytest.raises(ParseFailure):
        parse_fomc_statement(fixture_bytes("fed/fomcminutes20261028.htm"), event_id="e", period="2026-10-28",
                             release_date=date(2026, 10, 28), source_url="u")


def test_minutes_real_fixture():
    o = parse_fomc_minutes(fixture_bytes("fed/fomcminutes20261028.htm"), event_id="e", period="2026-10-28",
                           source_url="https://www.federalreserve.gov/monetarypolicy/fomcminutes20261028.htm")
    assert o.document_url.endswith("fomcminutes20261028.htm") and o.measures == []
    with pytest.raises(ParseFailure):
        parse_fomc_minutes(fixture_bytes("fed/fomcminutes20261028.htm"), event_id="e", period="2026-09-16",
                           source_url="u")
