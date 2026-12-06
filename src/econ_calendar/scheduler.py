"""Event-driven scheduler and the long-running daemon.

Polling policy (PRD §13):
  * weekly full sync Sunday 18:00 ET; daily verification 06:00/07:30/12:00 ET
    on U.S. market days; review export 16:15 ET daily;
  * importance 4-5: verify at T-60, T-15, T-2 (T-2 -> EVENT_PENDING);
    importance 3: verify at T-15;
  * release polling starts at T=0 (never before) only for events whose actual
    parser is validated; cadence 2s/5s/30s/5min (imp 4-5) or 10s/60s/5min
    (imp 3); importance 1-2: a few slow checks. Polling stops as soon as the
    release is captured, or at the configured timeout;
  * nothing else touches official websites. Heartbeats/watchdog are local.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import threading
import time as _time
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Callable

from .config import Settings
from .db import Store, open_store
from .logging_setup import jlog
from .models import EventStatus
from .normalize import ET, EventCatalog, iso_utc, now_utc, parse_iso, utc_to_et

log = logging.getLogger("econ_calendar.scheduler")

DAILY_CHECKS = [time(6, 0), time(7, 30), time(12, 0)]
WEEKLY_SYNC = (6, time(18, 0))        # Sunday 18:00 ET
EXPORT_TIME = time(16, 15)
CATCH_UP = timedelta(hours=2)
RELEASE_TIMEOUT = timedelta(hours=4)
DELAYED_AFTER = timedelta(seconds=120)
LOW_IMPORTANCE_OFFSETS = [300, 1800, 7200]
POLLABLE = {EventStatus.SCHEDULED, EventStatus.VERIFIED, EventStatus.EVENT_PENDING, EventStatus.POLLING_RELEASE,
            EventStatus.RELEASE_DELAYED_OR_UNAVAILABLE, EventStatus.RELEASE_PUBLISHED_PARSE_FAILED}


# ---------------------------------------------------------------- calendar
def _nth_weekday(y: int, m: int, weekday: int, n: int) -> date:
    d = date(y, m, 1)
    d += timedelta(days=(weekday - d.weekday()) % 7)
    return d + timedelta(weeks=n - 1)


def _last_weekday(y: int, m: int, weekday: int) -> date:
    d = date(y + (m == 12), (m % 12) + 1, 1) - timedelta(days=1)
    return d - timedelta(days=(d.weekday() - weekday) % 7)


def _easter(y: int) -> date:
    a, b, c = y % 19, y // 100, y % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l_ = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l_) // 451
    month = (h + l_ - 7 * m + 114) // 31
    day = ((h + l_ - 7 * m + 114) % 31) + 1
    return date(y, month, day)


def _observed(d: date) -> date:
    if d.weekday() == 5:
        return d - timedelta(days=1)
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


def market_holidays(y: int) -> set[date]:
    """NYSE full-day holidays (rule-based)."""
    hs = {
        _observed(date(y, 1, 1)), _nth_weekday(y, 1, 0, 3), _nth_weekday(y, 2, 0, 3), _easter(y) - timedelta(days=2),
        _last_weekday(y, 5, 0), _observed(date(y, 6, 19)), _observed(date(y, 7, 4)), _nth_weekday(y, 9, 0, 1),
        _nth_weekday(y, 11, 3, 4), _observed(date(y, 12, 25)),
    }
    if date(y, 1, 1).weekday() == 5:  # NYSE does not observe Sat New Year on the prior Friday
        hs.discard(date(y - 1, 12, 31))
        hs.discard(date(y, 12, 31))
    return {h for h in hs if h.year == y}


def is_market_day(d: date) -> bool:
    return d.weekday() < 5 and d not in market_holidays(d.year)


# ---------------------------------------------------------------- cadence
def release_poll_interval(importance: int, elapsed: timedelta) -> float | None:
    """Seconds until the next release poll, or None when polling should stop."""
    s = elapsed.total_seconds()
    if elapsed >= RELEASE_TIMEOUT:
        return None
    if importance >= 4:
        if s < 30:
            return 2.0
        if s < 120:
            return 5.0
        if s < 600:
            return 30.0
        return 300.0
    if importance == 3:
        if s < 120:
            return 10.0
        if s < 600:
            return 60.0
        return 300.0
    for off in LOW_IMPORTANCE_OFFSETS:
        if s < off:
            return off - s
    return None


def verification_offsets(importance: int) -> list[int]:
    if importance >= 4:
        return [60, 15, 2]
    if importance == 3:
        return [15]
    return []


# ---------------------------------------------------------------- planning
@dataclass(order=True)
class Job:
    priority: int
    due: datetime = field(compare=False)
    kind: str = field(compare=False)
    key: str = field(compare=False)
    payload: dict[str, Any] = field(default_factory=dict, compare=False)


def _state_default() -> dict[str, Any]:
    return {"weekly": None, "daily": {}, "export": None, "checks": {}, "polls": {}, "startup_sync": None}


# Never verified or polled: replaced by another identity, or cancelled.
INACTIVE = {EventStatus.SUPERSEDED, EventStatus.CANCELLED}


def plan_jobs(now: datetime, events: list[dict[str, Any]], state: dict[str, Any], catalog: EventCatalog,
              last_successful_sync: datetime | None) -> list[Job]:
    """Pure: which jobs are due at `now` given persisted scheduler state."""
    jobs: list[Job] = []
    et = utc_to_et(now)
    today = et.date().isoformat()

    # startup / catch-up full sync if we have nothing recent
    if last_successful_sync is None or now - last_successful_sync > timedelta(days=8):
        if state.get("startup_sync") is None or now - parse_iso(state["startup_sync"]) > timedelta(hours=1):
            jobs.append(Job(30, now, "full_sync", "startup"))

    wd, wt = WEEKLY_SYNC
    if et.weekday() == wd and et.time() >= wt and state.get("weekly") != today:
        if et - datetime.combine(et.date(), wt, tzinfo=ET) < CATCH_UP:
            jobs.append(Job(30, now, "full_sync", f"weekly:{today}"))

    if is_market_day(et.date()):
        done = state.get("daily", {}).get(today, [])
        for t in DAILY_CHECKS:
            label = t.strftime("%H:%M")
            start = datetime.combine(et.date(), t, tzinfo=ET)
            if label not in done and start <= et < start + CATCH_UP:
                jobs.append(Job(40, now, "daily_verify", f"daily:{today}:{label}"))

    exp = datetime.combine(et.date(), EXPORT_TIME, tzinfo=ET)
    if state.get("export") != today and exp <= et < exp + CATCH_UP:
        jobs.append(Job(50, now, "export", f"export:{today}"))

    for ev in events:
        rt = parse_iso(ev["release_time_utc"])
        imp = int(ev["importance"])
        eid = ev["event_id"]
        status = EventStatus(ev["status"])
        if status in INACTIVE:
            continue
        # pre-release verification: only the latest due checkpoint
        if now < rt:
            done = state.get("checks", {}).get(eid, [])
            due = [m for m in verification_offsets(imp) if rt - timedelta(minutes=m) <= now]
            if due:
                m = min(due)
                label = f"T-{m}"
                if label not in done:
                    jobs.append(Job(10, now, "verify", f"verify:{eid}:{label}",
                                    {"event_id": eid, "label": label, "source": ev["agency"].lower()}))
            continue
        # release polling (only with a validated parser)
        if catalog.parser_for(ev["event_key"]) is None or status not in POLLABLE:
            continue
        elapsed = now - rt
        if elapsed >= RELEASE_TIMEOUT:
            continue
        p = state.get("polls", {}).get(eid)
        if p is not None and p.get("stopped"):
            continue
        next_due = parse_iso(p["next_due"]) if p and p.get("next_due") else rt
        if now >= next_due:
            jobs.append(Job(0, now, "poll", f"poll:{eid}", {"event_id": eid, "importance": imp}))
    jobs.sort()
    return jobs


# ---------------------------------------------------------------- daemon
class Daemon:
    HEARTBEAT_SECONDS = 15

    def __init__(self, settings: Settings, *, collector_factory: Callable[[Store], Any] | None = None,
                 exporter: Callable[[Settings, Store], Any] | None = None, serve_api: bool = True,
                 clock: Callable[[], datetime] = now_utc):
        self.settings = settings
        self.clock = clock
        self.catalog = EventCatalog(settings.event_defs(), bool(settings.events.get("allow_unvalidated_parsers")))
        self.store = open_store(settings.db_path, self.catalog)
        self.state_path = settings.health_dir / "scheduler_state.json"
        self.heartbeat_path = settings.health_dir / "daemon_heartbeat.json"
        self.state = self._load_state()
        self.jobs: queue.PriorityQueue[Job] = queue.PriorityQueue()
        self.inflight: set[str] = set()
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.serve_api = serve_api
        self.current_job: dict[str, Any] | None = None
        self.last_tick: datetime | None = None
        self.api_ok: bool | None = None
        self._collector_factory = collector_factory
        self._exporter = exporter
        self._last_source_sync: dict[str, datetime] = {}

    # ---- state
    def _load_state(self) -> dict[str, Any]:
        try:
            return {**_state_default(), **json.loads(self.state_path.read_text())}
        except (OSError, ValueError):
            return _state_default()

    def _save_state(self) -> None:
        tmp = self.state_path.with_suffix(".tmp")
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        # prune old entries
        cutoff = (self.clock() - timedelta(days=10)).isoformat()
        self.state["daily"] = {k: v for k, v in self.state["daily"].items() if k >= cutoff[:10]}
        tmp.write_text(json.dumps(self.state, sort_keys=True, indent=1))
        os.replace(tmp, self.state_path)

    # ---- heartbeat
    def write_heartbeat(self) -> None:
        now = self.clock()
        db_ok = True
        try:
            self.store.heartbeat("daemon", os.getpid(), {"current_job": self.current_job}, now=now)
        except Exception:
            db_ok = False
            log.exception("DB heartbeat failed")
        scheduler_ok = self.last_tick is not None and now - self.last_tick < timedelta(seconds=60)
        hb = {"timestamp_utc": iso_utc(now), "pid": os.getpid(), "scheduler_ok": scheduler_ok, "db_ok": db_ok,
              "api_ok": self.api_ok, "current_job": self.current_job,
              "scheduler_tick_utc": iso_utc(self.last_tick) if self.last_tick else None}
        tmp = self.heartbeat_path.with_suffix(".tmp")
        self.heartbeat_path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(hb, sort_keys=True))
        os.replace(tmp, self.heartbeat_path)

    def _check_api(self) -> None:
        if not self.serve_api:
            self.api_ok = None
            return
        import httpx

        try:
            r = httpx.get(f"http://127.0.0.1:{self.settings.api_port}/health", timeout=3, trust_env=False)
            self.api_ok = r.status_code == 200
        except httpx.HTTPError:
            self.api_ok = False

    # ---- scheduling
    def tick(self) -> list[Job]:
        now = self.clock()
        horizon = self.store.events_between(now - RELEASE_TIMEOUT, now + timedelta(minutes=61))
        # Any finished run counts here: a permanently failing source must not trigger
        # an hourly full re-sync of every source (daily checks retry it).
        last = self.store.last_run()
        last_dt = parse_iso(last["finished_at"]) if last else None
        planned = plan_jobs(now, horizon, self.state, self.catalog, last_dt)
        queued = []
        with self.lock:
            for j in planned:
                if j.key in self.inflight:
                    continue
                self.inflight.add(j.key)
                self.jobs.put(j)
                queued.append(j)
        self.last_tick = now
        self.store.heartbeat("scheduler", os.getpid(), {"queued": len(queued), "pending": self.jobs.qsize()}, now=now)
        return queued

    # ---- execution
    def _collector(self, store: Store):
        if self._collector_factory:
            return self._collector_factory(store)
        from .collector import Collector

        return Collector(self.settings, store, self.catalog)

    def run_job(self, job: Job, collector: Any, store: Store) -> None:
        now = self.clock()
        self.current_job = {"kind": job.kind, "key": job.key, "started_at": iso_utc(now)}
        try:
            if job.kind == "full_sync":
                collector.sync(kind=job.key.split(":")[0], now=now)
                if job.key == "startup":
                    self.state["startup_sync"] = iso_utc(now)
                else:
                    self.state["weekly"] = utc_to_et(now).date().isoformat()
            elif job.kind == "daily_verify":
                last = store.last_run(success_only=True)
                if last is None or now - parse_iso(last["finished_at"]) > timedelta(minutes=30):
                    collector.sync(kind="daily_verify", past_days=7, future_days=90, now=now)
                _, day, label = job.key.split(":", 2)
                self.state["daily"].setdefault(day, []).append(label)
            elif job.kind == "export":
                if self._exporter:
                    self._exporter(self.settings, store)
                else:
                    from .exports import export_review

                    export_review(self.settings, store)
                self.state["export"] = utc_to_et(now).date().isoformat()
            elif job.kind == "verify":
                self._verify(job, collector, store, now)
            elif job.kind == "poll":
                self._poll(job, collector, store, now)
        except Exception as e:
            log.exception("job %s failed", job.key)
            jlog("health_warning", check="job_failed", job=job.key, error=f"{type(e).__name__}: {e}")
            if job.kind == "full_sync" and job.key == "startup":
                self.state["startup_sync"] = iso_utc(now)
        finally:
            self._save_state()
            self.current_job = None
            with self.lock:
                self.inflight.discard(job.key)

    def _verify(self, job: Job, collector: Any, store: Store, now: datetime) -> None:
        eid, label, src = job.payload["event_id"], job.payload["label"], job.payload["source"]
        before = store.get_event(eid)
        # one schedule fetch per source per short window (several events share 08:30)
        last = self._last_source_sync.get(src)
        freshness = timedelta(seconds=60 if label == "T-2" else 300)
        if last is None or now - last > freshness:
            collector.sync([src], kind=f"verify_{label}", past_days=1, future_days=14, now=now)
            self._last_source_sync[src] = now
        after = store.get_event(eid)
        self.state["checks"].setdefault(eid, []).append(label)
        if after is None:
            return
        if after["release_time_utc"] != before["release_time_utc"]:
            return  # rescheduled: back to SCHEDULED, new checkpoints apply
        if after["schedule_verification"] != "OK":
            jlog("health_warning", check="pre_release_verification_failed", event_id=eid, label=label)
            return
        target = EventStatus.EVENT_PENDING if label == "T-2" else EventStatus.VERIFIED
        store.set_status(eid, target, f"schedule verified at {label}", now=now)

    def _poll(self, job: Job, collector: Any, store: Store, now: datetime) -> None:
        eid, imp = job.payload["event_id"], job.payload["importance"]
        ev = store.get_event(eid)
        if ev is None:
            return
        rt = parse_iso(ev["release_time_utc"])
        if EventStatus(ev["status"]) in (EventStatus.SCHEDULED, EventStatus.VERIFIED, EventStatus.EVENT_PENDING):
            store.set_status(eid, EventStatus.POLLING_RELEASE, "release window open", now=now)
        outcome = collector.capture(eid, now)
        p = self.state["polls"].setdefault(eid, {"started": iso_utc(now), "count": 0})
        p["count"] += 1
        p["last_outcome"] = outcome
        p["last_poll"] = iso_utc(now)
        if outcome in ("captured", "unsupported", "no_longer_available"):
            p["stopped"] = outcome
            return
        elapsed = now - rt
        cur = store.get_event(eid)
        if elapsed >= DELAYED_AFTER and cur and cur["status"] == EventStatus.POLLING_RELEASE:
            store.set_status(eid, EventStatus.RELEASE_DELAYED_OR_UNAVAILABLE, "not available at scheduled time",
                             now=now)
        interval = release_poll_interval(imp, elapsed)
        if outcome == "parse_failed" and interval is not None:
            interval = max(interval, 60.0)
        if interval is None:
            p["stopped"] = "timeout"
            jlog("health_warning", check="release_poll_timeout", event_id=eid)
            return
        p["next_due"] = (now + timedelta(seconds=interval)).isoformat()

    # ---- threads
    def _worker(self) -> None:
        store = open_store(self.settings.db_path, self.catalog)
        collector = self._collector(store)
        while not self.stop_event.is_set():
            try:
                job = self.jobs.get(timeout=0.5)
            except queue.Empty:
                continue
            self.run_job(job, collector, store)

    def _api_thread(self) -> None:  # pragma: no cover - exercised on the Mac
        import uvicorn

        from .api import create_app

        config = uvicorn.Config(create_app(self.settings), host=self.settings.api_host, port=self.settings.api_port,
                                log_level="warning", access_log=False)
        self._uvicorn = uvicorn.Server(config)
        self._uvicorn.run()

    def run(self) -> None:  # pragma: no cover - long-running; covered by unit-level tests + Mac acceptance
        jlog("collector_started", component="daemon", pid=os.getpid())
        threads = [threading.Thread(target=self._worker, name="worker", daemon=True)]
        if self.serve_api:
            threads.append(threading.Thread(target=self._api_thread, name="api", daemon=True))
        for t in threads:
            t.start()
        last_hb = 0.0
        last_api = 0.0
        import signal

        signal.signal(signal.SIGTERM, lambda *_: self.stop_event.set())
        while not self.stop_event.is_set():
            mono = _time.monotonic()
            try:
                self.tick()
            except Exception:
                log.exception("scheduler tick failed")
            if mono - last_api >= 30:
                self._check_api()
                last_api = mono
            if mono - last_hb >= self.HEARTBEAT_SECONDS:
                self.write_heartbeat()
                last_hb = mono
            self.stop_event.wait(0.5)
        if getattr(self, "_uvicorn", None):
            self._uvicorn.should_exit = True
        jlog("collector_completed", component="daemon", pid=os.getpid(), reason="stopped")


def next_watchers(store: Store, catalog: EventCatalog, now: datetime, limit: int = 10) -> list[dict[str, Any]]:
    """Human-readable view of the upcoming verification/polling plan."""
    out = []
    for ev in store.events_between(now, now + timedelta(days=21)):
        imp = int(ev["importance"])
        if imp < 3 or ev["status"] in INACTIVE:
            continue
        rt = parse_iso(ev["release_time_utc"])
        parser = catalog.parser_for(ev["event_key"])
        out.append({
            "event_id": ev["event_id"], "release_time_et": utc_to_et(rt).isoformat(timespec="minutes"),
            "importance": imp, "time_verified": bool(ev["time_verified"]),
            "pre_release_checks": [f"T-{m}min" for m in verification_offsets(imp)],
            "release_polling": ("2s/5s/30s/5min until captured" if imp >= 4 else "10s/60s/5min until captured")
            if parser else f"none ({catalog.parser_status(ev['event_key'])} parser)",
        })
        if len(out) >= limit:
            break
    return out


__all__ = ["Daemon", "plan_jobs", "release_poll_interval", "is_market_day", "market_holidays", "next_watchers",
           "Path"]
