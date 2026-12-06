"""Independent watchdog (separate process / LaunchAgent).

    python -m econ_calendar.watchdog

Runs LOCAL health checks every 60-120 s. On a confirmed CRITICAL state it
records the failure, attempts ONE controlled restart of the main daemon
(launchctl kickstart -k), waits, re-checks, and either records
RECOVERED_AUTOMATICALLY or declares DOWN and sends one iMessage. DOWN and
RECOVERED alerts share an incident id; duplicates are suppressed.
This module never imports the collector or any source adapter.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import time as _time
import uuid
from datetime import datetime, timedelta
from typing import Any, Callable

from .alerts import AlertError, IMessageSender, Sender
from .config import Settings, load_settings
from .db import Store, open_store
from .health import CRITICAL, ERROR, MAIN_LABEL, Check, checks_json, run_checks, worst
from .logging_setup import jlog, setup_logging
from .normalize import ET, iso_utc, now_utc, parse_iso

log = logging.getLogger("econ_calendar.watchdog")


def launchctl_restart(label: str = MAIN_LABEL, runner: Callable[..., Any] = subprocess.run,
                      timeout: float = 90) -> tuple[bool | None, str]:
    """Returns (True, detail) on exit 0, (False, detail) on an error, and
    (None, detail) when launchctl did not return in time: the outcome is then
    unknown and the post-restart health check decides."""
    try:
        r = runner(["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{label}"], capture_output=True, text=True,
                   timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, f"launchctl kickstart did not return within {timeout:.0f}s"
    except OSError as e:
        return False, f"{type(e).__name__}: {e}"
    return r.returncode == 0, (r.stderr or r.stdout or "").strip()[:200]


def _fmt_et(ts: str | None) -> str:
    if not ts:
        return "unknown"
    return parse_iso(ts).astimezone(ET).strftime("%-I:%M %p ET")


class Watchdog:
    def __init__(self, settings: Settings, *, sender: Sender | None = None,
                 restart: Callable[[], tuple[bool | None, str]] | None = None,
                 sleep: Callable[[float], None] = _time.sleep, clock: Callable[[], datetime] = now_utc,
                 check_kw: dict[str, Any] | None = None, jsonl: Callable[..., None] | None = None):
        self.settings = settings
        self.cfg = settings.watchdog
        self.sender = sender or IMessageSender(settings)
        self.restart = restart or (lambda: launchctl_restart(
            timeout=float(self.cfg.get("kickstart_timeout_seconds", 90))))
        self.sleep = sleep
        self.clock = clock
        self.started_at = clock()
        self.critical_streak = 0
        self.check_kw = check_kw or {}
        self.state_path = settings.health_dir / "watchdog_state.json"
        self.state = self._load()
        self._jsonl = jsonl or self._write_jsonl

    # ------------------------------------------------------------ io
    def _load(self) -> dict[str, Any]:
        try:
            return json.loads(self.state_path.read_text())
        except (OSError, ValueError):
            return {"api_failures": 0, "incident": None, "last_healthy_at": None, "restarts": [],
                    "error_since": None, "history": []}

    def _save(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        self.state["history"] = self.state.get("history", [])[-50:]
        tmp.write_text(json.dumps(self.state, indent=1, sort_keys=True))
        os.replace(tmp, self.state_path)

    def _write_jsonl(self, event: str, **fields: Any) -> None:
        rec = {"ts": iso_utc(self.clock()), "event": event, **fields}
        self.settings.logs_dir.mkdir(parents=True, exist_ok=True)
        with open(self.settings.logs_dir / "watchdog.jsonl", "a") as f:
            f.write(json.dumps(rec, sort_keys=True, default=str) + "\n")
        jlog(event, **fields)

    # ------------------------------------------------------------ checks
    def _open_store(self) -> Store | None:
        try:
            if not self.settings.db_path.exists():
                return None
            return open_store(self.settings.db_path)
        except Exception:
            log.exception("cannot open DB")
            return None

    def check(self) -> list[Check]:
        store = self._open_store()
        try:
            api_state: dict[str, Any] = {}
            checks = run_checks(self.settings, store, now=self.clock(), api_failures=self.state.get("api_failures", 0),
                                api_state=api_state, **self.check_kw)
            self.state["api_failures"] = api_state.get("consecutive_failures", 0)
            return checks
        finally:
            if store is not None:
                store.close()

    @staticmethod
    def failure_mode(checks: list[Check], level: str) -> list[str]:
        return sorted(c.name for c in checks if not c.ok and c.severity == level)

    # ------------------------------------------------------------ alerts
    def _alert(self, kind: str, text: str, incident_id: str) -> bool:
        try:
            self.sender.send(text)
        except AlertError as e:
            self._jsonl("watchdog_alert_failed", incident_id=incident_id, kind=kind, error=str(e))
            return False
        self._jsonl("watchdog_alert_sent", incident_id=incident_id, kind=kind)
        return True

    def _down_text(self, inc: dict[str, Any], checks: list[Check]) -> str:
        by = {c.name: c for c in checks}
        failing = [c for c in checks if not c.ok and c.severity in (CRITICAL, ERROR)]
        lines = ["🚨 ECON CALENDAR DOWN", ""] if inc["severity"] == CRITICAL else ["⚠️ ECON CALENDAR DEGRADED", ""]
        lines.append("Failure: " + "; ".join(f"{c.name}: {c.detail}" for c in failing[:3]))
        lines.append(f"Last healthy: {_fmt_et(self.state.get('last_healthy_at'))}")
        if inc["severity"] == CRITICAL:
            lines.append(f"Automatic restart attempted: {'YES' if inc.get('restart_attempted') else 'NO'}")
            lines.append(f"Restart result: {inc.get('restart_result') or 'NOT ATTEMPTED'}")
        db_ok = by.get("db_read_write")
        api_ok = by.get("api_health")
        lines.append(f"Database: {'OK' if db_ok and db_ok.ok else 'FAILED'}")
        lines.append(f"API: {'OK' if api_ok and api_ok.ok else 'DOWN'}")
        lines.append(f"Incident: {inc['id']}")
        return "\n".join(lines)

    def _recovered_text(self, inc: dict[str, Any], checks: list[Check]) -> str:
        mins = int((self.clock() - parse_iso(inc["opened_at"])).total_seconds() // 60)
        sync = next((c for c in checks if c.name == "collector_run_recent"), None)
        lines = ["✅ ECON CALENDAR RECOVERED", "",
                 "Service running again." if inc["severity"] == CRITICAL else "Service healthy again.",
                 f"Downtime: {mins} minutes",
                 f"Automatic restart: {inc.get('restart_result') or 'NOT ATTEMPTED'}",
                 f"Latest sync: {'OK' if sync and sync.ok else 'STALE'}"]
        remaining = [c.name for c in checks if not c.ok and c.severity == ERROR]
        if remaining:
            lines.append("Still degraded (no further text unless it lasts): " + ", ".join(remaining))
        lines.append(f"Incident: {inc['id']}")
        return "\n".join(lines)

    # ------------------------------------------------------------ restart
    def _restart_allowed(self) -> bool:
        now = self.clock()
        backoff = [int(m) for m in self.cfg["restart_backoff_minutes"]]
        recent = [parse_iso(t) for t in self.state.get("restarts", []) if now - parse_iso(t) < timedelta(hours=24)]
        if not recent:
            return True
        idx = min(len(recent) - 1, len(backoff) - 1)
        return now - max(recent) >= timedelta(minutes=backoff[idx])

    # ------------------------------------------------------------ main step
    def run_once(self) -> dict[str, Any]:
        now = self.clock()
        checks = self.check()
        level = worst(checks)
        self._jsonl("watchdog_check", level=level, checks=checks_json(checks))
        inc = self.state.get("incident")

        if level == CRITICAL and (inc is None or inc["severity"] != CRITICAL):
            # Not yet confirmed: during start-up grace, or before N consecutive critical checks.
            self.critical_streak += 1
            grace = timedelta(seconds=float(self.cfg.get("startup_grace_seconds", 0)))
            need = int(self.cfg.get("critical_confirm_checks", 1))
            if now - self.started_at < grace or self.critical_streak < need:
                self._jsonl("watchdog_critical_unconfirmed", failure_mode=self.failure_mode(checks, CRITICAL),
                            streak=self.critical_streak, in_startup_grace=now - self.started_at < grace)
                self._save()
                return {"status": "UNCONFIRMED", "level": level}
        elif level != CRITICAL:
            self.critical_streak = 0

        if inc and inc["severity"] == CRITICAL and level != CRITICAL:
            # The critical failure is gone: close that incident (one RECOVERED if DOWN was sent).
            # Remaining non-critical errors are handled below as a new, separate condition.
            self._close_incident(inc, checks)
            self.state["error_since"] = None
            inc = None

        if level not in (CRITICAL, ERROR):
            self.state["error_since"] = None
            if level == "WARNING":
                self._jsonl("watchdog_warning", checks=[c.name for c in checks if not c.ok])
            if inc:
                self._close_incident(inc, checks)
            self.state["last_healthy_at"] = iso_utc(now)
            self._save()
            return {"status": "HEALTHY", "level": level}

        if level == ERROR and (inc is None or inc["severity"] != CRITICAL):
            # Non-critical errors (stale collector, repeated failures): alert only if prolonged.
            if self.state.get("error_since") is None:
                self.state["error_since"] = iso_utc(now)
            prolonged = now - parse_iso(self.state["error_since"]) >= timedelta(minutes=int(
                self.cfg["prolonged_error_minutes"]))
            if prolonged and inc is None:
                inc = self._open_incident(ERROR, self.failure_mode(checks, ERROR))
                self._send_down(inc, checks)
            elif inc is not None:
                self._maybe_realert(inc, checks, ERROR)
            self._save()
            return {"status": "ERROR", "level": level, "incident": inc and inc["id"]}

        # CRITICAL (confirmed)
        mode = self.failure_mode(checks, CRITICAL)
        if inc is None or inc["severity"] != CRITICAL:
            if inc is not None:  # an open non-critical incident escalates into this one
                inc["status"] = "ESCALATED"
                inc["closed_at"] = iso_utc(now)
                self.state.setdefault("history", []).append(inc)
            inc = self._open_incident(CRITICAL, mode)
            self._jsonl("watchdog_failure_confirmed", incident_id=inc["id"], failure_mode=mode)
            if self._restart_allowed():
                inc["restart_attempted"] = True
                self.state.setdefault("restarts", []).append(iso_utc(now))
                self._jsonl("watchdog_restart_attempt", incident_id=inc["id"], label=MAIN_LABEL)
                ok, detail = self.restart()
                self._save()
                self.sleep(float(self.cfg["restart_wait_seconds"]))
                checks = self.check()
                level = worst(checks)
                # The health re-check decides: a kickstart that timed out (ok is None) but left a
                # healthy daemon is a successful restart, not an outage.
                if ok is not False and level != CRITICAL:
                    inc["restart_result"] = "SUCCESS"
                    inc["status"] = "RECOVERED_AUTOMATICALLY"
                    self._jsonl("watchdog_restart_success", incident_id=inc["id"], detail=detail)
                    self._close_incident(inc, checks)
                    self.state["last_healthy_at"] = iso_utc(self.clock())
                    self._save()
                    return {"status": "RECOVERED_AUTOMATICALLY", "incident": inc["id"]}
                inc["restart_result"] = "FAILED"
                self._jsonl("watchdog_restart_failed", incident_id=inc["id"], detail=detail,
                            still_failing=self.failure_mode(checks, CRITICAL))
            else:
                inc["restart_result"] = "SKIPPED (restart backoff)"
            inc["status"] = "DOWN"
            inc["failure_mode"] = self.failure_mode(checks, CRITICAL) or mode
            self._send_down(inc, checks)
            self._save()
            return {"status": "DOWN", "incident": inc["id"]}

        self._maybe_realert(inc, checks, CRITICAL)
        self._save()
        return {"status": "DOWN", "incident": inc["id"]}

    def _open_incident(self, severity: str, mode: list[str]) -> dict[str, Any]:
        inc = {"id": f"INC-{self.clock().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:4]}", "severity": severity,
               "opened_at": iso_utc(self.clock()), "failure_mode": mode, "restart_attempted": False,
               "restart_result": None, "status": "OPEN", "down_alert_at": None, "alerted_modes": []}
        self.state["incident"] = inc
        return inc

    def _send_down(self, inc: dict[str, Any], checks: list[Check]) -> None:
        if self._alert("DOWN", self._down_text(inc, checks), inc["id"]):
            inc["down_alert_at"] = iso_utc(self.clock())
            inc["alerted_modes"].append(inc["failure_mode"])

    def _maybe_realert(self, inc: dict[str, Any], checks: list[Check], level: str) -> None:
        mode = self.failure_mode(checks, level)
        suppress = timedelta(minutes=int(self.cfg["duplicate_alert_suppress_minutes"]))
        last = parse_iso(inc["down_alert_at"]) if inc.get("down_alert_at") else None
        changed = mode and mode not in inc["alerted_modes"]
        if last is None and inc.get("status") == "DOWN":
            # A previous alert attempt failed: retry, but not more than once per suppression window.
            tried = parse_iso(inc.get("last_attempt_at")) if inc.get("last_attempt_at") else None
            if tried is None or self.clock() - tried >= suppress:
                inc["last_attempt_at"] = iso_utc(self.clock())
                inc["failure_mode"] = mode or inc["failure_mode"]
                self._send_down(inc, checks)
            return
        if changed and (last is None or self.clock() - last >= suppress):
            inc["failure_mode"] = mode
            self._send_down(inc, checks)
        else:
            self._jsonl("watchdog_check", incident_id=inc["id"], alert="suppressed_duplicate", failure_mode=mode)

    def _close_incident(self, inc: dict[str, Any], checks: list[Check]) -> None:
        self.critical_streak = 0
        if inc.get("down_alert_at"):
            self._alert("RECOVERED", self._recovered_text(inc, checks), inc["id"])
        inc["closed_at"] = iso_utc(self.clock())
        if inc.get("status") != "RECOVERED_AUTOMATICALLY":
            inc["status"] = "RECOVERED"
        self._jsonl("watchdog_recovered", incident_id=inc["id"], status=inc["status"],
                    alerted=bool(inc.get("down_alert_at")))
        self.state.setdefault("history", []).append(inc)
        self.state["incident"] = None

    def loop(self) -> None:  # pragma: no cover - long running
        interval = float(self.cfg["check_interval_seconds"])
        while True:
            try:
                self.run_once()
            except Exception:
                log.exception("watchdog iteration failed")
            self.sleep(interval)


def main() -> None:  # pragma: no cover
    s = load_settings()
    s.ensure_dirs()
    setup_logging(s.logs_dir, name="watchdog", jsonl_name="watchdog_events.jsonl")
    Watchdog(s).loop()


if __name__ == "__main__":  # pragma: no cover
    main()
