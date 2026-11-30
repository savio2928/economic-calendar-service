import json

import pytest

from econ_calendar.models import ParseFailure, ReleaseNotYetAvailable
from econ_calendar.normalize import iso_et, iso_utc
from econ_calendar.parsers.bls_releases import parse_api_release
from econ_calendar.sources.bls import parse_ics
from tests.conftest import fixture_bytes

URL = "https://www.bls.gov/schedule/news_release/bls.ics"


def test_ics_parsing_synthetic(catalog):
    obs, unmapped, errors = parse_ics(fixture_bytes("synthetic/bls_schedule_SYNTHETIC.ics"), URL, catalog)
    by = {(o.event_key, o.period): o for o in obs}
    cpi = by[("cpi", "2026-11")]
    assert iso_utc(cpi.release_time_utc) == "2026-12-10T13:30:00Z"
    assert iso_et(cpi.release_time_utc) == "2026-12-10T08:30:00-05:00"
    # DST: April CPI is EDT, March CPI (11 Mar, after Mar 8 switch) is EDT too
    assert iso_utc(by[("cpi", "2026-03")].release_time_utc) == "2026-04-10T12:30:00Z"
    assert iso_utc(by[("cpi", "2026-02")].release_time_utc) == "2026-03-11T12:30:00Z"
    assert iso_utc(by[("jolts", "2026-10")].release_time_utc) == "2026-12-08T15:00:00Z"
    assert by[("employment_cost_index", "2026-Q3")].period == "2026-Q3"
    assert iso_utc(by[("import_export_prices", "2026-11")].release_time_utc) == "2026-12-16T13:30:00Z"
    assert "State Employment and Unemployment for November 2026" in unmapped
    # no period stated -> not stored, reported
    assert any("Productivity and Costs" in e for e in errors)
    assert all(o.source_confidence == "PRIMARY_STRUCTURED" for o in obs)


def test_ics_403_page_is_malformed_source(catalog):
    with pytest.raises(ParseFailure):
        parse_ics(fixture_bytes("bls/bls_ics_403_access_denied.html"), URL, catalog)


def test_ics_empty_calendar(catalog):
    with pytest.raises(ParseFailure):
        parse_ics(b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nEND:VCALENDAR\r\n", URL, catalog)


def test_cpi_api_real_fixture_headline():
    """Real api.bls.gov response (captured 2026-11-30) for CUSR0000SA0."""
    payload = json.loads(fixture_bytes("bls/bls_api_cpi_CUSR0000SA0_2026-11-30.json"))
    obs = parse_api_release(payload, "bls_cpi", event_id="BLS:CPI:2026-10", period="2026-10",
                            source_url="https://api.bls.gov/publicAPI/v2/timeseries/data/")
    head = obs.headline
    assert head.key == "cpi_mom"
    # 337.476 / 336.298 - 1 = 0.3503% -> 0.4 (half-up at 1 dp from official index levels)
    assert head.actual == 0.4
    assert head.derivation == "computed_from_official_index"
    assert head.previous is not None
    assert "CUSR0000SA0L1E" in obs.extra["missing_series"]


def test_cpi_api_period_not_yet_released():
    payload = json.loads(fixture_bytes("bls/bls_api_cpi_CUSR0000SA0_2026-11-30.json"))
    with pytest.raises(ReleaseNotYetAvailable):
        parse_api_release(payload, "bls_cpi", event_id="BLS:CPI:2026-11", period="2026-11", source_url="u")


def test_api_threshold_is_not_a_release_signal():
    payload = json.loads(fixture_bytes("bls/bls_api_threshold_reached.json"))
    with pytest.raises(ReleaseNotYetAvailable):
        parse_api_release(payload, "bls_cpi", event_id="BLS:CPI:2026-10", period="2026-10", source_url="u")


def _synthetic_payload(series: dict[str, dict[str, str]], calcs: dict | None = None) -> dict:
    out = []
    for sid, vals in series.items():
        data = []
        for per, v in sorted(vals.items(), reverse=True):
            y, m = per.split("-")
            d = {"year": y, "period": f"M{m}", "value": v, "footnotes": [{}]}
            if calcs and sid in calcs and per in calcs[sid]:
                d["calculations"] = calcs[sid][per]
            data.append(d)
        out.append({"seriesID": sid, "data": data})
    return {"status": "REQUEST_SUCCEEDED", "Results": {"series": out}}


def test_employment_situation_synthetic_levels():
    p = _synthetic_payload({
        "CES0000000001": {"2026-08": "160000", "2026-09": "160100", "2026-10": "160250"},
        "LNS14000000": {"2026-09": "4.4", "2026-10": "4.5"},
        "CES0500000003": {"2026-08": "36.00", "2026-09": "36.10", "2026-10": "36.25"},
    })
    obs = parse_api_release(p, "bls_employment_situation", event_id="e", period="2026-10", source_url="u")
    m = {x.key: x for x in obs.measures}
    assert obs.headline.key == "nfp" and m["nfp"].actual == 150 and m["nfp"].previous == 100
    assert m["unemployment_rate"].actual == 4.5 and m["unemployment_rate"].previous == 4.4
    assert m["ahe_mom"].actual == 0.4  # 36.25/36.10-1 = 0.4155%


def test_official_calculations_preferred():
    p = _synthetic_payload({"WPSFD4": {"2026-09": "150.0", "2026-10": "150.9"},
                            "WPSFD49104": {"2026-09": "140.0", "2026-10": "140.1"}},
                           calcs={"WPSFD4": {"2026-10": {"pct_changes": {"1": "0.5"}}}})
    obs = parse_api_release(p, "bls_ppi", event_id="e", period="2026-10", source_url="u")
    assert obs.headline.actual == 0.5 and obs.headline.derivation == "official_published"


def test_missing_period_with_later_data_fails_closed():
    p = _synthetic_payload({"JTS000000000000000JOL": {"2026-08": "7000", "2026-10": "7100"}})
    with pytest.raises(ParseFailure):
        parse_api_release(p, "bls_jolts", event_id="e", period="2026-09", source_url="u")


def test_missing_headline_series_fails_closed():
    p = _synthetic_payload({"CUSR0000SA0L1E": {"2026-09": "1", "2026-10": "1"}})
    with pytest.raises(ParseFailure):
        parse_api_release(p, "bls_cpi", event_id="e", period="2026-10", source_url="u")
