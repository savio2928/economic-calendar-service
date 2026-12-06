from datetime import date, datetime, timedelta, timezone

import pytest

from econ_calendar.models import EventStatus, ScheduleObservation, SourceConfidence
from econ_calendar.normalize import iso_utc, parse_iso
from econ_calendar.scheduler import (Daemon, Job, is_market_day, market_holidays, plan_jobs,
                                     release_poll_interval)

RT = datetime(2026, 12, 10, 13, 30, tzinfo=timezone.utc)   # CPI 08:30 ET
RECENT = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)


def ev(key="cpi", importance=5, status="SCHEDULED", rt=RT, eid=None):
    return {"event_id": eid or f"X:{key}", "event_key": key, "importance": importance, "status": status,
            "release_time_utc": iso_utc(rt), "agency": "BLS"}


def state():
    return {"weekly": None, "daily": {}, "export": None, "checks": {}, "polls": {}, "startup_sync": None}


def test_cadence_high_importance():
    f = lambda s: release_poll_interval(5, timedelta(seconds=s))
    assert f(0) == 2 and f(29) == 2 and f(30) == 5 and f(119) == 5 and f(120) == 30 and f(599) == 30
    assert f(600) == 300 and release_poll_interval(5, timedelta(hours=5)) is None


def test_cadence_medium_and_low():
    assert release_poll_interval(3, timedelta(seconds=5)) == 10
    assert release_poll_interval(3, timedelta(seconds=200)) == 60
    assert release_poll_interval(2, timedelta(seconds=0)) == 300
    assert release_poll_interval(1, timedelta(hours=3)) is None


def test_market_days():
    assert date(2026, 11, 26) in market_holidays(2026)       # Thanksgiving
    assert date(2026, 4, 3) in market_holidays(2026)         # Good Friday
    assert date(2026, 7, 3) in market_holidays(2026)         # Jul 4 is Saturday -> observed Friday
    assert not is_market_day(date(2026, 12, 25)) and not is_market_day(date(2026, 11, 29))
    assert is_market_day(date(2026, 11, 30))


def ev_jobs(*a):
    return [j for j in plan_jobs(*a) if j.kind in ("verify", "poll")]


def test_verification_checkpoints(catalog):
    for minutes, label in ((59, "T-60"), (14, "T-15"), (1, "T-2")):
        jobs = ev_jobs(RT - timedelta(minutes=minutes), [ev()], state(), catalog, RECENT)
        assert [j.key for j in jobs] == [f"verify:X:cpi:{label}"]
    # importance 3: only T-15
    assert ev_jobs(RT - timedelta(minutes=59), [ev("construction_spending", 3)], state(), catalog, RECENT) == []
    assert len(ev_jobs(RT - timedelta(minutes=10), [ev("construction_spending", 3)], state(), catalog, RECENT)) == 1


def test_no_release_poll_before_t0(catalog):
    jobs = ev_jobs(RT - timedelta(seconds=10), [ev(status="EVENT_PENDING")], state(), catalog, RECENT)
    assert not any(j.kind == "poll" for j in jobs)
    jobs = ev_jobs(RT, [ev(status="EVENT_PENDING")], state(), catalog, RECENT)
    assert [j.kind for j in jobs] == ["poll"]


def test_unvalidated_parser_never_polled(ppi_unvalidated, catalog):
    assert ev_jobs(RT + timedelta(seconds=5), [ev("ppi", 4)], state(), catalog, RECENT) == []


def test_quiet_period_plans_nothing(catalog):
    # Tuesday 03:00 ET, nothing imminent, recent successful sync -> no external work at all.
    now = datetime(2026, 12, 8, 8, 0, tzinfo=timezone.utc)
    assert plan_jobs(now, [ev(rt=now + timedelta(days=2))], state(), catalog, RECENT) == []


def test_daily_weekly_export_and_startup(catalog):
    mon_6am = datetime(2026, 11, 30, 11, 0, 30, tzinfo=timezone.utc)  # 06:00:30 ET Monday
    assert [j.key for j in plan_jobs(mon_6am, [], state(), catalog, RECENT)] == ["daily:2026-11-30:06:00"]
    sun_6pm = datetime(2026, 11, 29, 23, 1, tzinfo=timezone.utc)
    assert [j.key for j in plan_jobs(sun_6pm, [], state(), catalog, RECENT)] == ["weekly:2026-11-29",
                                                                               "export:2026-11-29"]
    exp = datetime(2026, 11, 30, 21, 16, tzinfo=timezone.utc)          # 16:16 ET
    assert [j.key for j in plan_jobs(exp, [], state(), catalog, RECENT)] == ["export:2026-11-30"]
    assert [j.key for j in plan_jobs(exp - timedelta(hours=3), [], state(), catalog, None)] == ["startup", "daily:2026-11-30:12:00"]
    # holiday: no daily checks
    thanksgiving = datetime(2026, 11, 26, 11, 1, tzinfo=timezone.utc)
    assert plan_jobs(thanksgiving, [], state(), catalog, RECENT) == []


class FakeCollector:
    def __init__(self, store, outcomes):
        self.store = store
        self.outcomes = list(outcomes)
        self.syncs = []

    def capture(self, eid, now):
        self.store.touch_poll(eid, now)
        out = self.outcomes.pop(0)
        if out == "captured":
            self.store.set_status(eid, EventStatus.RELEASE_CAPTURED, now=now, extra={"actual": 0.3})
        return out

    def sync(self, sources=None, **kw):
        self.syncs.append((sources, kw.get("kind")))
        return {}


def seed(store):
    store.upsert_schedule([ScheduleObservation(
        source="bls", agency="BLS", event_key="cpi", period="2026-11", release_time_utc=RT, source_title="CPI",
        source_url="https://www.bls.gov/x", source_confidence=SourceConfidence.PRIMARY_STRUCTURED)],
        RT - timedelta(days=5))


def test_daemon_poll_state_machine(settings, store):
    seed(store)
    clock = {"now": RT}
    d = Daemon(settings, serve_api=False, clock=lambda: clock["now"])
    fc = FakeCollector(d.store, ["not_yet"] * 40 + ["captured"])
    eid = "BLS:CPI:2026-11"
    polls = 0
    while True:
        jobs = [j for j in plan_jobs(clock["now"], d.store.events_between(RT - timedelta(hours=1), RT + timedelta(
            hours=1)), d.state, d.catalog, RECENT) if j.kind == "poll"]
        for j in jobs:
            d.run_job(j, fc, d.store)
            polls += 1
        if d.state["polls"].get(eid, {}).get("stopped"):
            break
        clock["now"] += timedelta(seconds=1)
        assert clock["now"] < RT + timedelta(hours=1)
    hist = [h["new_value"] for h in d.store.history(eid) if h["field_name"] == "status"]
    assert hist[:2] == ["POLLING_RELEASE", "RELEASE_DELAYED_OR_UNAVAILABLE"] and hist[-1] == "RELEASE_CAPTURED"
    # 0-30s every 2s (15) + 30-120s every 5s (18) = 33 polls in first 2 minutes, then 30s spacing.
    starts = d.state["polls"][eid]
    assert starts["stopped"] == "captured" and polls == 41
    elapsed = clock["now"] - RT
    assert timedelta(minutes=5) < elapsed < timedelta(minutes=6)


def test_daemon_verify_marks_pending(settings, store):
    seed(store)
    d = Daemon(settings, serve_api=False, clock=lambda: RT - timedelta(minutes=2))
    fc = FakeCollector(d.store, [])
    d.run_job(Job(10, RT, "verify", "verify:BLS:CPI:2026-11:T-2",
                  {"event_id": "BLS:CPI:2026-11", "label": "T-2", "source": "bls"}), fc, d.store)
    assert d.store.get_event("BLS:CPI:2026-11")["status"] == "EVENT_PENDING"
    assert fc.syncs == [(["bls"], "verify_T-2")]
    # second event on the same source within 60s reuses the fresh schedule (no extra fetch)
    d.run_job(Job(10, RT, "verify", "verify:BLS:CPI:2026-11:T-2b",
                  {"event_id": "BLS:CPI:2026-11", "label": "T-2", "source": "bls"}), fc, d.store)
    assert len(fc.syncs) == 1


def test_heartbeat_file(settings, store):
    d = Daemon(settings, serve_api=False, clock=lambda: RT)
    d.tick()
    d.write_heartbeat()
    import json

    hb = json.loads((settings.health_dir / "daemon_heartbeat.json").read_text())
    assert hb["timestamp_utc"] == iso_utc(RT) and hb["scheduler_ok"] and hb["db_ok"] and "pid" in hb
    assert d.store.get_heartbeat("daemon") and d.store.get_heartbeat("scheduler")


def test_superseded_and_cancelled_events_never_planned(catalog):
    for st in ("SUPERSEDED", "CANCELLED"):
        e = {**ev("cpi", 5), "status": st}
        assert ev_jobs(RT - timedelta(minutes=14), [e], state(), catalog, RECENT) == []
        assert ev_jobs(RT + timedelta(seconds=5), [e], state(), catalog, RECENT) == []
