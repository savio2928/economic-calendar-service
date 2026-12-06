"""Watchdog: stale/frozen detection, one controlled restart, alert dedup, DOWN->RECOVERED pairing."""

import json
import os
import sqlite3
import subprocess
import sys
from collections import namedtuple
from datetime import datetime, timedelta, timezone

import pytest

from econ_calendar.alerts import RecordingSender
from econ_calendar.db import open_store
from econ_calendar.normalize import iso_utc
from econ_calendar.watchdog import Watchdog

T0 = datetime(2026, 12, 4, 15, 0, tzinfo=timezone.utc)
DU = namedtuple("DU", "total used free")


class World:
    """Simulated local machine state for the watchdog."""

    def __init__(self, settings):
        self.settings = settings
        self.now = T0
        self.api_up = True
        self.daemon_alive = True
        self.scheduler_frozen = False
        self.restart_fixes = True
        self.restarts = 0
        self.free_gb = 100.0
        st = open_store(settings.db_path)
        rid = st.start_run("sync", ["bls"], T0 - timedelta(hours=1))
        st.finish_run(rid, success=True, seen=1, created=1, changed=0, errors=[], now=T0 - timedelta(hours=1))
        st.close()
        self.beat()

    def beat(self):
        st = open_store(self.settings.db_path)
        st.heartbeat("daemon", os.getpid(), {}, now=self.now)
        tick = self.now - timedelta(minutes=10) if self.scheduler_frozen else self.now
        st.heartbeat("scheduler", os.getpid(), {}, now=tick)
        st.close()
        (self.settings.health_dir / "daemon_heartbeat.json").write_text(json.dumps({
            "timestamp_utc": iso_utc(self.now), "pid": os.getpid(), "scheduler_ok": not self.scheduler_frozen,
            "db_ok": True, "api_ok": self.api_up, "scheduler_tick_utc": iso_utc(tick)}))

    def advance(self, minutes, beat=True):
        self.now += timedelta(minutes=minutes)
        if beat and self.daemon_alive:
            self.beat()

    def restart(self):
        self.restarts += 1
        if self.restart_fixes:
            self.daemon_alive, self.api_up, self.scheduler_frozen = True, True, False
            self.beat()
            return True, "kickstarted"
        return False, "service not found"

    def sleep(self, s):
        self.now += timedelta(seconds=s)
        if self.daemon_alive:
            self.beat()


@pytest.fixture
def world(settings):
    return World(settings)


def make(world, sender=None, immediate=True):
    """immediate: act on the first critical check (no start-up grace, no confirmation),
    so each test can focus on one behaviour. The real defaults are tested below."""
    w = world
    if immediate:
        w.settings.watchdog.update(startup_grace_seconds=0, critical_confirm_checks=1)
    return Watchdog(w.settings, sender=sender or RecordingSender(), restart=w.restart, sleep=w.sleep,
                    clock=lambda: w.now,
                    check_kw={"api_probe": lambda: (w.api_up, "HTTP 200" if w.api_up else "ConnectError"),
                              "launchd_probe": lambda label: (True, "state = running"),
                              "disk_usage": lambda p: DU(1, 1, int(w.free_gb * 1e9)),
                              "pid_probe": lambda pid: w.daemon_alive})


def test_healthy_no_alerts(world):
    s = RecordingSender()
    wd = make(world, s)
    assert wd.run_once()["status"] == "HEALTHY"
    assert s.sent == [] and world.restarts == 0
    log = (world.settings.logs_dir / "watchdog.jsonl").read_text()
    assert '"event": "watchdog_check"' in log


def test_stale_heartbeat_restart_recovers_without_alert(world):
    s = RecordingSender()
    wd = make(world, s)
    wd.run_once()
    world.daemon_alive = False
    world.advance(4, beat=False)  # heartbeat 4 min stale
    out = wd.run_once()
    assert out["status"] == "RECOVERED_AUTOMATICALLY" and world.restarts == 1
    assert s.sent == []
    events = [json.loads(l)["event"] for l in (world.settings.logs_dir / "watchdog.jsonl").read_text().splitlines()]
    for e in ("watchdog_failure_confirmed", "watchdog_restart_attempt", "watchdog_restart_success",
              "watchdog_recovered"):
        assert e in events


def test_frozen_scheduler_detected_even_if_process_alive(world):
    wd = make(world)
    world.scheduler_frozen = True
    world.beat()
    checks = {c.name: c for c in wd.check()}
    assert checks["daemon_process"].ok and checks["daemon_heartbeat"].ok
    assert not checks["scheduler_heartbeat"].ok


def test_unrecoverable_outage_one_down_one_recovered(world):
    s = RecordingSender()
    wd = make(world, s)
    world.daemon_alive, world.restart_fixes = False, False
    world.advance(4, beat=False)
    assert wd.run_once()["status"] == "DOWN"
    assert world.restarts == 1 and len(s.sent) == 1
    assert s.sent[0].startswith("🚨 ECON CALENDAR DOWN")
    assert "Automatic restart attempted: YES" in s.sent[0] and "Restart result: FAILED" in s.sent[0]
    inc = wd.state["incident"]["id"]
    for _ in range(20):                      # 20 more checks over ~30 minutes, same failure
        world.advance(1.5, beat=False)
        wd.run_once()
    assert len(s.sent) == 1 and world.restarts == 1   # no restart loop, duplicates suppressed
    world.daemon_alive = True
    world.beat()
    assert wd.run_once()["status"] == "HEALTHY"
    assert len(s.sent) == 2 and s.sent[1].startswith("✅ ECON CALENDAR RECOVERED")
    assert inc in s.sent[0] and inc in s.sent[1]
    world.advance(2)
    wd.run_once()
    assert len(s.sent) == 2


def test_failure_mode_change_realerts_after_suppression(world):
    s = RecordingSender()
    wd = make(world, s)
    world.api_up, world.restart_fixes = False, False
    for _ in range(3):
        world.advance(1.5)
        wd.run_once()
    assert len(s.sent) == 1
    world.free_gb = 1.0                       # new critical mode: disk
    world.advance(5)
    wd.run_once()
    assert len(s.sent) == 1                   # within 15 min of last alert
    world.advance(11)
    wd.run_once()
    assert len(s.sent) == 2 and "disk_free" in s.sent[1]


def test_api_needs_three_consecutive_failures(world):
    s = RecordingSender()
    wd = make(world, s)
    world.api_up = False
    world.restart_fixes = False
    world.advance(1.5)
    assert wd.run_once()["status"] == "HEALTHY"
    world.advance(1.5)
    assert wd.run_once()["status"] == "HEALTHY"
    world.advance(1.5)
    assert wd.run_once()["status"] == "DOWN"


def test_db_write_failure_is_immediately_unhealthy(world, monkeypatch):
    from econ_calendar import db as dbmod

    real = dbmod.Store.heartbeat

    def boom(self, component, *a, **k):
        if component == "watchdog_probe":
            raise sqlite3.OperationalError("disk I/O error")
        return real(self, component, *a, **k)

    monkeypatch.setattr(dbmod.Store, "heartbeat", boom)
    world.restart_fixes = False
    s = RecordingSender()
    assert make(world, s).run_once()["status"] == "DOWN"
    assert "db_read_write" in s.sent[0]


def test_restart_backoff_between_incidents(world):
    s = RecordingSender()
    wd = make(world, s)
    world.daemon_alive = False
    world.advance(4, beat=False)
    wd.run_once()                     # restart fixes it
    assert world.restarts == 1
    world.daemon_alive = False
    world.advance(4, beat=False)      # fails again 4 minutes later
    out = wd.run_once()
    assert world.restarts == 1 and out["status"] == "DOWN"
    assert "SKIPPED (restart backoff)" in s.sent[0]


def test_alert_failure_logged_and_retried_later(world):
    s = RecordingSender(fail=True)
    wd = make(world, s)
    world.daemon_alive, world.restart_fixes = False, False
    world.advance(4, beat=False)
    wd.run_once()
    log = (world.settings.logs_dir / "watchdog.jsonl").read_text()
    assert "watchdog_alert_failed" in log
    s.fail = False
    world.advance(16, beat=False)
    wd.run_once()
    assert len(s.sent) == 1


def test_disk_warning_only(world):
    s = RecordingSender()
    wd = make(world, s)
    world.free_gb = 4.0
    assert wd.run_once()["status"] == "HEALTHY" and s.sent == []


def test_watchdog_never_fetches_official_sources(world, monkeypatch):
    import httpx

    def forbid(self, request, *a, **k):
        if request.url.host not in ("127.0.0.1", "localhost"):
            raise AssertionError(f"watchdog contacted {request.url}")
        raise httpx.ConnectError("no local api in test")

    monkeypatch.setattr(httpx.Client, "send", forbid)
    wd = Watchdog(world.settings, sender=RecordingSender(), restart=world.restart, sleep=world.sleep,
                  clock=lambda: world.now)   # default probes: real local API probe, launchd, disk
    for _ in range(5):
        world.advance(1.5)
        wd.run_once()
    st = open_store(world.settings.db_path)
    assert st.table("source_fetches") == []
    st.close()


def test_watchdog_module_does_not_import_collectors():
    code = ("import sys, econ_calendar.watchdog; "
            "bad=[m for m in sys.modules if m.startswith('econ_calendar.sources') or m=='econ_calendar.collector' "
            "or m=='econ_calendar.scheduler']; print(bad); sys.exit(1 if bad else 0)")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


# ------------------------------------------------------------ start-up / confirmation / timeouts

def test_startup_grace_no_action_before_first_heartbeat(world):
    s = RecordingSender()
    (world.settings.health_dir / "daemon_heartbeat.json").unlink()   # daemon not started yet
    world.daemon_alive = False
    wd = make(world, s, immediate=False)
    for _ in range(2):
        assert wd.run_once()["status"] == "UNCONFIRMED"
        world.advance(1.5, beat=False)
    world.daemon_alive = True
    world.beat()
    assert wd.run_once()["status"] == "HEALTHY"
    assert world.restarts == 0 and s.sent == []


def test_critical_needs_two_consecutive_checks(world):
    s = RecordingSender()
    wd = make(world, s, immediate=False)
    world.advance(5)                                    # past start-up grace
    assert wd.run_once()["status"] == "HEALTHY"
    world.daemon_alive = False
    world.advance(4, beat=False)
    assert wd.run_once()["status"] == "UNCONFIRMED" and world.restarts == 0
    world.advance(1.5, beat=False)
    assert wd.run_once()["status"] == "RECOVERED_AUTOMATICALLY" and world.restarts == 1
    assert s.sent == []


def test_one_bad_check_then_healthy_resets_streak(world):
    wd = make(world, immediate=False)
    world.advance(5)
    world.daemon_alive = False
    world.advance(4, beat=False)
    assert wd.run_once()["status"] == "UNCONFIRMED"
    world.daemon_alive = True
    world.advance(1.5)
    assert wd.run_once()["status"] == "HEALTHY"
    world.daemon_alive = False
    world.advance(4, beat=False)
    assert wd.run_once()["status"] == "UNCONFIRMED" and world.restarts == 0


def test_kickstart_timeout_but_healthy_is_success(world):
    s = RecordingSender()

    def slow_restart():
        world.restart()
        return None, "launchctl kickstart did not return within 90s"

    wd = make(world, s)
    wd.restart = slow_restart
    world.daemon_alive = False
    world.advance(4, beat=False)
    assert wd.run_once()["status"] == "RECOVERED_AUTOMATICALLY"
    assert s.sent == []


def test_launchctl_restart_timeout_is_unknown_not_failure():
    from econ_calendar.watchdog import launchctl_restart

    def runner(*a, **k):
        raise subprocess.TimeoutExpired(cmd="launchctl", timeout=k["timeout"])

    ok, detail = launchctl_restart(runner=runner, timeout=5)
    assert ok is None and "did not return within 5s" in detail


def test_critical_cleared_with_remaining_errors_sends_recovered(world):
    """Daemon back but non-critical errors remain (e.g. no successful sync yet):
    the DOWN incident still closes with one RECOVERED; the errors alert only if prolonged."""
    s = RecordingSender()
    wd = make(world, s)
    world.daemon_alive, world.restart_fixes = False, False
    world.advance(4, beat=False)
    assert wd.run_once()["status"] == "DOWN" and len(s.sent) == 1
    st = open_store(world.settings.db_path)
    for i in range(10):
        st.record_parse_failure("bls", "schedule_entry", f"bad {i}", now=world.now)
    st.close()
    world.daemon_alive = True
    world.advance(1.5)
    assert wd.run_once()["status"] == "ERROR"
    assert len(s.sent) == 2 and s.sent[1].startswith("✅ ECON CALENDAR RECOVERED")
    assert "Still degraded" in s.sent[1] and "parser_failures" in s.sent[1]
    assert wd.state["incident"] is None
    for _ in range(10):                                 # 15 minutes: not prolonged yet
        world.advance(1.5)
        wd.run_once()
    assert len(s.sent) == 2


def test_parser_failures_before_last_successful_run_ignored(world):
    st = open_store(world.settings.db_path)
    for i in range(10):
        st.record_parse_failure("bls", "schedule_entry", f"old {i}", now=world.now - timedelta(minutes=30))
    rid = st.start_run("sync", ["bls"], world.now - timedelta(minutes=10))
    st.finish_run(rid, success=True, seen=1, created=0, changed=0, errors=[], now=world.now - timedelta(minutes=5))
    st.close()
    checks = {c.name: c for c in make(world).check()}
    assert checks["parser_failures"].ok
