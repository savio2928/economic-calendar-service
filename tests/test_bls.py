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
                            "WPSFD49116": {"2026-09": "140.0", "2026-10": "140.1"}},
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


# ------------------------------------------------------------ real BLS feed
# tests/fixtures/bls_real/: bls.ics and per-release schedule pages fetched 2026-12-06.

from datetime import date, datetime, time  # noqa: E402

from econ_calendar.normalize import UTC  # noqa: E402
from econ_calendar.sources.bls import parse_release_schedule  # noqa: E402

SLUGS = {"cpi": "cpi", "employment_situation": "empsit", "ppi": "ppi", "jolts": "jolts",
         "employment_cost_index": "eci", "productivity_costs": "prod2", "import_export_prices": "ximpim"}
WINDOW = (datetime(2026, 11, 6, tzinfo=UTC), datetime(2027, 3, 6, tzinfo=UTC))


def _real_schedules(catalog):
    return {k: parse_release_schedule(fixture_bytes(f"bls_real/schedule_{s}.htm"), f"https://x/{s}.htm",
                                      catalog.get(k)["period_type"])[0] for k, s in SLUGS.items()}


def _real_obs(catalog, schedules=None, window=WINDOW):
    obs, unmapped, errors = parse_ics(fixture_bytes("bls_real/bls.ics"), URL, catalog,
                                      schedules=_real_schedules(catalog) if schedules is None else schedules,
                                      window=window)
    return {catalog.event_id(o.event_key, o.period, o.release_type): o for o in obs}, unmapped, errors


def test_schedule_page_rows(catalog):
    rows, errors = parse_release_schedule(fixture_bytes("bls_real/schedule_cpi.htm"), "u", "month")
    assert not errors and len(rows) == 14
    assert (rows[1].period, rows[1].release_date, rows[1].release_time) == ("2026-11", date(2026, 12, 10), time(8, 30))
    prod, _ = parse_release_schedule(fixture_bytes("bls_real/schedule_prod2.htm"), "u", "quarter")
    assert [(r.period, r.release_type) for r in prod[:2]] == [("2026-Q3", "PRELIMINARY"), ("2026-Q3", "REVISED")]
    eci, _ = parse_release_schedule(fixture_bytes("bls_real/schedule_eci.htm"), "u", "quarter")
    assert eci[1].period == "2026-Q4" and eci[1].release_date == date(2027, 1, 29)
    jolts, _ = parse_release_schedule(fixture_bytes("bls_real/schedule_jolts.htm"), "u", "month")
    assert jolts[0].release_time == time(10, 0)


def test_schedule_page_layout_change_fails_closed():
    with pytest.raises(ParseFailure):
        parse_release_schedule(b"<html><table class='release-list'><thead><tr><th>Date</th></tr></thead>"
                               b"</table></html>", "u", "month")
    with pytest.raises(ParseFailure):
        parse_release_schedule(fixture_bytes("bls/bls_ics_403_access_denied.html"), "u", "month")


def test_real_ics_periods_from_schedule_pages(catalog):
    by, _, errors = _real_obs(catalog)
    assert errors == []
    cpi = by["BLS:CPI:2026-11"]
    assert iso_et(cpi.release_time_utc) == "2026-12-10T08:30:00-05:00"
    assert cpi.source_confidence == "PRIMARY_STRUCTURED"  # date/time from the ICS
    assert cpi.extra["schedule_page_label"] == "November 2026"
    assert iso_et(by["BLS:EMPLOYMENT_SITUATION:2026-11"].release_time_utc) == "2026-12-04T08:30:00-05:00"
    assert iso_et(by["BLS:JOLTS:2026-10"].release_time_utc) == "2026-12-01T10:00:00-05:00"
    assert "BLS:PRODUCTIVITY_COSTS:2026-Q3:REVISED" in by
    # ICS ends 2026-12-30; 2027 dates come from the schedule pages
    jan = by["BLS:CPI:2026-12"]
    assert iso_et(jan.release_time_utc) == "2027-01-13T08:30:00-05:00"
    assert jan.source_confidence == "PRIMARY_OFFICIAL_PAGE" and jan.time_verified


def test_real_ics_title_matching_is_exact(catalog):
    _, unmapped, _ = _real_obs(catalog)
    for t in ("Employment Situation of Veterans", "State Job Openings and Labor Turnover",
              "Productivity and Costs by Industry: Manufacturing and Mining Industries", "Real Earnings"):
        assert t in unmapped
    assert "Consumer Price Index" not in unmapped


def test_real_ics_without_schedule_pages_stores_nothing(catalog):
    by, _, errors = _real_obs(catalog, schedules={})
    assert by == {}
    assert any("no reference period stated for 'Consumer Price Index' on 2026-12-10" in e for e in errors)
    # entries outside the window are not reported every run
    assert not any("2025-" in e for e in errors)


def test_schedule_page_date_missing_from_ics_is_reported(catalog):
    schedules = _real_schedules(catalog)
    r = schedules["cpi"][1]  # November 2026 -> Dec. 10
    schedules["cpi"][1] = type(r)(**{**r.__dict__, "release_date": date(2026, 12, 11)})
    by, _, errors = _real_obs(catalog, schedules)
    assert "BLS:CPI:2026-11" not in by
    assert any("2026-12-11 is not in the ICS feed" in e for e in errors)
    assert any("no reference period stated for 'Consumer Price Index' on 2026-12-10" in e for e in errors)


def test_schedule_page_time_disagreement_not_stored(catalog):
    schedules = _real_schedules(catalog)
    r = schedules["cpi"][1]
    schedules["cpi"][1] = type(r)(**{**r.__dict__, "release_time": time(10, 0)})
    by, _, errors = _real_obs(catalog, schedules)
    assert "BLS:CPI:2026-11" not in by
    assert any("differs from schedule page 10:00" in e for e in errors)


# ------------------------------------------------------------ real BLS API responses (2026-12-06)
# Each expected value is the one printed in BLS's own news release text
# (tests/fixtures/bls_real/news_release_*.nr0.htm), not a value we computed.

def _api(name):
    return json.loads(fixture_bytes(f"bls_real/api_{name}_2026-12-06.json"))


def _release_text(name):
    import html
    import re
    t = fixture_bytes(f"bls_real/news_release_{name}.nr0.htm").decode("utf-8", "replace")
    return html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", t)))


def test_employment_situation_real_matches_release_text():
    text = _release_text("empsit")
    assert "essentially unchanged in November (-6,000)" in text and "at 4.0 percent" in text
    assert "increased by 8 cents, or 0.2 percent, to $38.10" in text
    assert "from +165,000 to +144,000" in text
    obs = parse_api_release(_api("empsit"), "bls_employment_situation", event_id="e", period="2026-11",
                            source_url="u")
    m = {x.key: x for x in obs.measures}
    assert obs.headline.key == "nfp" and m["nfp"].actual == -6 and m["nfp"].previous == 144
    assert m["unemployment_rate"].actual == 4.0 and m["unemployment_rate"].previous == 4.1
    assert m["ahe_mom"].actual == 0.2


def test_ppi_real_matches_release_text():
    text = _release_text("ppi")
    assert "final demand rose 0.3 percent in October" in text
    assert "advanced 1.4 percent in September" in text
    assert "less foods, energy, and trade services rose 0.5 percent in October" in text
    obs = parse_api_release(_api("ppi"), "bls_ppi", event_id="e", period="2026-10", source_url="u")
    m = {x.key: x for x in obs.measures}
    assert m["ppi_mom"].actual == 0.3 and m["ppi_mom"].previous == 1.4
    assert m["core_ppi_mom"].actual == 0.5 and m["core_ppi_mom"].previous == 0.5


def test_ppi_november_not_yet_released():
    with pytest.raises(ReleaseNotYetAvailable):
        parse_api_release(_api("ppi"), "bls_ppi", event_id="e", period="2026-11", source_url="u")


def test_jolts_real_matches_release_text():
    text = _release_text("jolts")
    assert "little changed at 7.7 million in October" in text and "revised up by 2,000 to 7.5 million" in text
    obs = parse_api_release(_api("jolts"), "bls_jolts", event_id="e", period="2026-10", source_url="u")
    assert obs.headline.actual == 7739 and obs.headline.previous == 7525  # thousands -> 7.7M / 7.5M


def test_cpi_yoy_against_unpublished_month_is_left_out_not_fatal():
    """BLS did not publish October 2025 CPI (value '-'). October 2026 MoM is still
    captured; YoY measures needing Oct 2025 are omitted and noted, never estimated."""
    obs = parse_api_release(_api("cpi"), "bls_cpi", event_id="e", period="2026-10", source_url="u")
    keys = [x.key for x in obs.measures]
    assert keys == ["cpi_mom", "core_cpi_mom"] and obs.headline.actual == 0.4
    assert any("2025-10 not published" in s for s in obs.extra["missing_series"])


def test_unpublished_headline_month_fails_closed():
    with pytest.raises(ParseFailure):
        parse_api_release(_api("cpi"), "bls_cpi", event_id="e", period="2025-10", source_url="u")
