"""Local health checks shared by the watchdog and `doctor`.

Every check here is LOCAL: process table, heartbeat files, the SQLite file,
disk usage, launchctl and http://127.0.0.1. Nothing in this module may
contact an official website (see tests/test_watchdog.py).
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from typing import Any, Callable

from .config import Settings
from .db import Store
from .normalize import iso_utc, now_utc, parse_iso

MAIN_LABEL = "com.guidingstar.economic-calendar"
WATCHDOG_LABEL = "com.guidingstar.economic-calendar.watchdog"

INFO, WARNING, ERROR, CRITICAL = "INFO", "WARNING", "ERROR", "CRITICAL"
_RANK = {INFO: 0, WARNING: 1, ERROR: 2, CRITICAL: 3}


@dataclass
class Check:
    name: str
    ok: bool
    severity: str      # severity if NOT ok
    detail: str

    @property
    def level(self) -> str:
        return INFO if self.ok else self.severity


def worst(checks: list[Check]) -> str:
    lv = INFO
    for c in checks:
        if _RANK[c.level] > _RANK[lv]:
            lv = c.level
    return lv


def read_heartbeat_file(settings: Settings) -> dict[str, Any] | None:
    try:
        return json.loads((settings.health_dir / "daemon_heartbeat.json").read_text())
    except (OSError, ValueError):
        return None


def pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def launchd_state(label: str, runner: Callable[..., Any] = subprocess.run) -> tuple[bool | None, str]:
    """(running?, detail). None when launchd is not available (non-macOS)."""
    if platform.system() != "Darwin":
        return None, "launchd not available on this OS"
    try:
        r = runner(["launchctl", "print", f"gui/{os.getuid()}/{label}"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, f"launchctl failed: {e}"
    if r.returncode != 0:
        return False, f"{label} not loaded"
    state = next((ln.split("=", 1)[1].strip() for ln in r.stdout.splitlines() if ln.strip().startswith("state =")),
                 "unknown")
    return state == "running", f"state = {state}"


def probe_local_api(settings: Settings, timeout: float = 5.0) -> tuple[bool, str]:
    import httpx

    url = f"http://127.0.0.1:{settings.api_port}/health"
    try:
        r = httpx.get(url, timeout=timeout, trust_env=False)
    except httpx.HTTPError as e:
        return False, f"{type(e).__name__}"
    return r.status_code == 200, f"HTTP {r.status_code}"


def run_checks(settings: Settings, store: Store | None, *, now: datetime | None = None,
               api_probe: Callable[[], tuple[bool, str]] | None = None,
               launchd_probe: Callable[[str], tuple[bool | None, str]] | None = None,
               disk_usage: Callable[[str], Any] = shutil.disk_usage,
               pid_probe: Callable[[int | None], bool] = pid_alive,
               api_failures: int = 0, api_state: dict[str, Any] | None = None) -> list[Check]:
    """api_failures: consecutive API failures before this probe. api_state (out):
    receives the updated consecutive failure count."""
    api_state = api_state if api_state is not None else {}
    cfg = settings.watchdog
    now = now or now_utc()
    checks: list[Check] = []
    hb = read_heartbeat_file(settings)
    pid = hb.get("pid") if hb else None

    # 1 process
    checks.append(Check("daemon_process", pid_probe(pid), CRITICAL,
                        f"pid {pid} alive" if pid_probe(pid) else f"no live daemon process (pid {pid})"))
    # 2 API: unhealthy only after N consecutive failures (counter kept by the watchdog)
    ok, detail = (api_probe or (lambda: probe_local_api(settings)))()
    limit = int(cfg["api_failures_before_unhealthy"])
    fails = 0 if ok else api_failures + 1
    api_state["consecutive_failures"] = fails
    checks.append(Check("api_health", ok or fails < limit, CRITICAL,
                        f"{detail}; consecutive failures {fails}/{limit}"))
    # 3 daemon heartbeat (file + DB)
    stale = float(cfg["heartbeat_stale_seconds"])
    hb_age = (now - parse_iso(hb["timestamp_utc"])).total_seconds() if hb else None
    checks.append(Check("daemon_heartbeat", hb_age is not None and hb_age <= stale, CRITICAL,
                        f"heartbeat age {hb_age:.0f}s" if hb_age is not None else "no heartbeat file"))
    db_ok = store is not None
    sched_age = None
    if store is not None:
        try:
            dbhb = store.get_heartbeat("daemon")
            sh = store.get_heartbeat("scheduler")
            if dbhb:
                dba = (now - parse_iso(dbhb["timestamp_utc"])).total_seconds()
                if dba > stale:
                    checks.append(Check("daemon_heartbeat_db", False, CRITICAL, f"DB heartbeat age {dba:.0f}s"))
            sched_age = (now - parse_iso(sh["timestamp_utc"])).total_seconds() if sh else None
        except Exception as e:
            db_ok = False
            checks.append(Check("db_read", False, CRITICAL, f"{type(e).__name__}: {e}"))
    # 4 scheduler heartbeat
    s_lim = float(cfg["scheduler_stale_seconds"])
    file_sched = hb.get("scheduler_tick_utc") if hb else None
    if file_sched:
        sched_age = min(sched_age if sched_age is not None else 1e18, (now - parse_iso(file_sched)).total_seconds())
    checks.append(Check("scheduler_heartbeat", sched_age is not None and sched_age <= s_lim, CRITICAL,
                        f"scheduler tick age {sched_age:.0f}s" if sched_age is not None else "no scheduler tick"))
    # 5 DB read/write
    if store is not None and db_ok:
        try:
            store.heartbeat("watchdog_probe", os.getpid(), {"probe": True}, now=now)
            r = store.get_heartbeat("watchdog_probe")
            checks.append(Check("db_read_write", r is not None and r["timestamp_utc"] == iso_utc(now), CRITICAL,
                                "read/write ok"))
        except Exception as e:
            checks.append(Check("db_read_write", False, CRITICAL, f"DB write failed: {type(e).__name__}: {e}"))
    elif store is None:
        checks.append(Check("db_read_write", False, CRITICAL, "database could not be opened"))
    # 6 WAL / checkpoint
    if store is not None:
        try:
            mode = store.journal_mode().lower()
            wal = settings.db_path.with_name(settings.db_path.name + "-wal")
            wal_mb = wal.stat().st_size / 1e6 if wal.exists() else 0.0
            busy, _, _ = store.checkpoint()
            checks.append(Check("db_wal", mode == "wal" and wal_mb < 512, ERROR,
                                f"journal_mode={mode} wal={wal_mb:.1f}MB checkpoint_busy={busy}"))
        except Exception as e:
            checks.append(Check("db_wal", False, ERROR, f"{type(e).__name__}: {e}"))
    # 7 collector staleness
    if store is not None:
        last = store.last_run(success_only=True)
        hours = float(cfg["collector_stale_hours"])
        age_h = (now - parse_iso(last["finished_at"])).total_seconds() / 3600 if last else None
        checks.append(Check("collector_run_recent", age_h is not None and age_h <= hours, ERROR,
                            f"last successful collector run {age_h:.1f}h ago" if age_h is not None
                            else "no successful collector run yet"))
    # 8 release polling progressing
    if store is not None:
        lim = timedelta(seconds=float(cfg["release_poll_stale_seconds"]))
        stalled = []
        for ev in store.events_between(now - timedelta(hours=4), now):
            if ev["status"] in ("EVENT_PENDING", "POLLING_RELEASE"):
                rt = parse_iso(ev["release_time_utc"])
                lp = parse_iso(ev["last_poll_at"]) if ev["last_poll_at"] else None
                if now - rt > lim and (lp is None or now - lp > lim):
                    stalled.append(ev["event_id"])
        checks.append(Check("release_polling", not stalled, CRITICAL,
                            f"stalled: {', '.join(stalled)}" if stalled else "no stalled release watchers"))
    # 9 disk
    du = disk_usage(str(settings.data_dir))
    free_gb = du.free / 1e9
    if free_gb < float(cfg["disk_critical_gb"]):
        checks.append(Check("disk_free", False, CRITICAL, f"{free_gb:.1f} GB free"))
    else:
        checks.append(Check("disk_free", free_gb >= float(cfg["disk_warning_gb"]), WARNING, f"{free_gb:.1f} GB free"))
    # 10 launchd
    probe = launchd_probe or launchd_state
    running, detail = probe(MAIN_LABEL)
    if running is None:
        checks.append(Check("launchd_main", True, INFO, detail))
    else:
        checks.append(Check("launchd_main", bool(running), CRITICAL, detail))
    # 11/12 repeated failures
    if store is not None:
        # Parser failures count from the last successful collector run (at most 24h back), so
        # failures that a later clean run superseded do not keep the service flagged for a day.
        since = now - timedelta(hours=24)
        last_ok = store.last_run(success_only=True)
        if last_ok and last_ok["finished_at"]:
            since = max(since, parse_iso(last_ok["finished_at"]))
        pf = store.recent_failures("parser_failures", since)
        sf = store.recent_failures("source_fetches", now - timedelta(hours=1))
        checks.append(Check("parser_failures", pf <= int(cfg["parser_failure_threshold"]), ERROR,
                            f"{pf} parser failures since the last successful sync (max 24h)"))
        checks.append(Check("fetch_failures", sf <= int(cfg["fetch_failure_threshold"]), ERROR,
                            f"{sf} failed source fetches in 1h"))
    return checks


def checks_json(checks: list[Check]) -> list[dict[str, Any]]:
    return [{**asdict(c), "level": c.level} for c in checks]
