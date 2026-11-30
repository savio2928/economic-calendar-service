from datetime import date, datetime, time, timezone

import pytest

from econ_calendar.normalize import ET, et_to_utc, iso_et, iso_utc, parse_clock


def test_est_winter_offset():
    # 2026-12-10 08:30 ET is EST (UTC-5)
    dt = et_to_utc(date(2026, 12, 10), time(8, 30))
    assert iso_utc(dt) == "2026-12-10T13:30:00Z"
    assert iso_et(dt) == "2026-12-10T08:30:00-05:00"


def test_edt_summer_offset():
    dt = et_to_utc(date(2026, 7, 15), time(8, 30))
    assert iso_utc(dt) == "2026-07-15T12:30:00Z"
    assert iso_et(dt) == "2026-07-15T08:30:00-04:00"


@pytest.mark.parametrize("d,expected", [
    # 2026 DST starts Sunday March 8, ends Sunday November 1.
    (date(2026, 3, 6), "2026-03-06T13:30:00Z"),   # Friday before spring-forward: EST
    (date(2026, 3, 9), "2026-03-09T12:30:00Z"),   # Monday after: EDT
    (date(2026, 10, 30), "2026-10-30T12:30:00Z"),  # Friday before fall-back: EDT
    (date(2026, 11, 2), "2026-11-02T13:30:00Z"),  # Monday after: EST
    (date(2027, 3, 12), "2027-03-12T13:30:00Z"),  # 2027 DST starts March 14: still EST
    (date(2027, 3, 15), "2027-03-15T12:30:00Z"),  # after: EDT
])
def test_dst_boundaries(d, expected):
    assert iso_utc(et_to_utc(d, time(8, 30))) == expected


def test_fomc_2pm_both_seasons():
    assert iso_utc(et_to_utc(date(2026, 12, 9), time(14, 0))) == "2026-12-09T19:00:00Z"
    assert iso_utc(et_to_utc(date(2026, 6, 17), time(14, 0))) == "2026-06-17T18:00:00Z"


def test_nonexistent_wall_time_fails_closed():
    with pytest.raises(ValueError):
        et_to_utc(date(2026, 3, 8), time(2, 30))


def test_parse_clock_variants():
    assert parse_clock("8:30 AM") == time(8, 30)
    assert parse_clock("2:00 p.m.") == time(14, 0)
    assert parse_clock("10 a.m.") == time(10, 0)
    assert parse_clock("12:00 p.m.") == time(12, 0)
    assert parse_clock("no time") is None


def test_no_fixed_offsets_used():
    # ET is a zoneinfo zone, not a fixed offset.
    assert ET.key == "America/New_York"
    assert datetime(2026, 1, 1, tzinfo=ET).utcoffset() != datetime(2026, 7, 1, tzinfo=ET).utcoffset()
    assert datetime(2026, 1, 1, tzinfo=timezone.utc).tzinfo is timezone.utc
