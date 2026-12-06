"""SQLite event store (WAL). History tables are append-only (enforced by triggers)."""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator

from . import PARSER_VERSION
from .models import (
    PRODUCTION_CONFIDENCE,
    EventStatus,
    ReleaseObservation,
    ScheduleObservation,
    transition_allowed,
)
from .normalize import EventCatalog, iso_et, iso_utc, now_utc, parse_iso

log = logging.getLogger("econ_calendar.db")

MIGRATIONS: list[tuple[int, str]] = [
    (1, """
CREATE TABLE events (
    event_id TEXT PRIMARY KEY,
    event_key TEXT NOT NULL,
    event_name TEXT NOT NULL,
    country TEXT NOT NULL DEFAULT 'US',
    agency TEXT NOT NULL,
    period TEXT NOT NULL,
    release_type TEXT,
    release_time_utc TEXT NOT NULL,
    release_time_et TEXT NOT NULL,
    time_verified INTEGER NOT NULL DEFAULT 1,
    importance INTEGER NOT NULL,
    status TEXT NOT NULL,
    schedule_verification TEXT NOT NULL DEFAULT 'OK',
    actual REAL,
    forecast REAL,
    forecast_source TEXT,
    previous REAL,
    revised_previous REAL,
    unit TEXT,
    surprise_absolute REAL,
    surprise_pct REAL,
    measures_json TEXT,
    source_confidence TEXT NOT NULL,
    source_url TEXT NOT NULL,
    source_title TEXT,
    source_event_id TEXT,
    schedule_sources TEXT NOT NULL DEFAULT '[]',
    release_source_url TEXT,
    release_source_confidence TEXT,
    release_source_hash TEXT,
    release_snapshot_path TEXT,
    release_captured_at TEXT,
    document_url TEXT,
    first_seen_at TEXT NOT NULL,
    last_checked_at TEXT NOT NULL,
    last_changed_at TEXT NOT NULL,
    last_poll_at TEXT,
    poll_count INTEGER NOT NULL DEFAULT 0,
    parser_version TEXT NOT NULL,
    raw_snapshot_path TEXT,
    notes_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX idx_events_time ON events(release_time_utc);
CREATE INDEX idx_events_key_period ON events(event_key, period);

CREATE TABLE event_history (
    history_id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    field_name TEXT NOT NULL,
    old_value TEXT,
    new_value TEXT,
    source_url TEXT,
    source_hash TEXT,
    parser_version TEXT NOT NULL
);
CREATE INDEX idx_history_event ON event_history(event_id);
CREATE TRIGGER event_history_no_update BEFORE UPDATE ON event_history
BEGIN SELECT RAISE(ABORT, 'event_history is append-only'); END;
CREATE TRIGGER event_history_no_delete BEFORE DELETE ON event_history
BEGIN SELECT RAISE(ABORT, 'event_history is append-only'); END;

CREATE TABLE schedule_observations (
    obs_id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL,
    source TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    release_time_utc TEXT NOT NULL,
    time_verified INTEGER NOT NULL,
    source_title TEXT,
    source_url TEXT NOT NULL,
    source_event_id TEXT,
    source_hash TEXT
);
CREATE INDEX idx_sched_obs_event ON schedule_observations(event_id, source);
CREATE TRIGGER schedule_obs_no_update BEFORE UPDATE ON schedule_observations
BEGIN SELECT RAISE(ABORT, 'schedule_observations is append-only'); END;

CREATE TABLE source_fetches (
    fetch_id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    purpose TEXT,
    event_id TEXT,
    url TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    http_status INTEGER,
    success INTEGER NOT NULL DEFAULT 0,
    content_hash TEXT,
    content_length INTEGER,
    http_date TEXT,
    error TEXT,
    snapshot_path TEXT
);
CREATE INDEX idx_fetch_source ON source_fetches(source, started_at);

CREATE TABLE collector_runs (
    run_id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    success INTEGER,
    sources TEXT,
    events_seen INTEGER DEFAULT 0,
    events_created INTEGER DEFAULT 0,
    events_changed INTEGER DEFAULT 0,
    errors_json TEXT DEFAULT '[]'
);

CREATE TABLE parser_failures (
    failure_id INTEGER PRIMARY KEY AUTOINCREMENT,
    observed_at TEXT NOT NULL,
    source TEXT NOT NULL,
    kind TEXT NOT NULL,
    event_id TEXT,
    url TEXT,
    error TEXT NOT NULL,
    snapshot_path TEXT,
    parser_version TEXT NOT NULL
);

CREATE TABLE source_conflicts (
    conflict_id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL,
    detected_at TEXT NOT NULL,
    field_name TEXT NOT NULL,
    observations_json TEXT NOT NULL,
    resolved INTEGER NOT NULL DEFAULT 0,
    resolution TEXT
);

CREATE TABLE unmapped_titles (
    source TEXT NOT NULL,
    title TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    seen_count INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (source, title)
);

CREATE TABLE heartbeats (
    component TEXT PRIMARY KEY,
    timestamp_utc TEXT NOT NULL,
    pid INTEGER,
    details_json TEXT
);

CREATE TABLE source_health (
    source TEXT PRIMARY KEY,
    last_success_at TEXT,
    last_failure_at TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    schedule_state TEXT NOT NULL DEFAULT 'UNKNOWN',
    last_error TEXT
);

CREATE TABLE api_budget (
    source TEXT NOT NULL,
    day TEXT NOT NULL,
    used INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (source, day)
);
"""),
]

SCHEMA_VERSION = max(v for v, _ in MIGRATIONS)

HISTORY_TRACKED = (
    "release_time_utc", "time_verified", "status", "schedule_verification", "actual", "previous",
    "revised_previous", "forecast", "unit", "measures_json", "source_url", "source_confidence",
    "importance", "document_url", "release_source_url",
)


def _j(v: Any) -> str | None:
    if v is None:
        return None
    if isinstance(v, str):
        return v
    return json.dumps(v, sort_keys=True, default=str)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


class Store:
    def __init__(self, path: Path | str, catalog: EventCatalog | None = None, readonly: bool = False):
        self.path = Path(path)
        self.catalog = catalog
        self._lock = threading.RLock()
        if readonly:
            self.conn = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, check_same_thread=False,
                                        timeout=10)
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.conn = sqlite3.connect(self.path, check_same_thread=False, timeout=30)
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA busy_timeout=10000")

    # ------------------------------------------------------------ plumbing
    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            try:
                self.conn.execute("BEGIN IMMEDIATE")
                yield self.conn
                self.conn.execute("COMMIT")
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise

    def migrate(self) -> int:
        with self._lock:
            self.conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)")
            done = {r[0] for r in self.conn.execute("SELECT version FROM schema_migrations")}
            for version, sql in MIGRATIONS:
                if version in done:
                    continue
                self.conn.executescript("BEGIN;" + sql + ";COMMIT;")
                self.conn.execute("INSERT INTO schema_migrations VALUES (?, ?)", (version, iso_utc(now_utc())))
                self.conn.commit()
                log.info("applied migration %s", version)
        return self.schema_version()

    def schema_version(self) -> int:
        r = self.conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()
        return int(r[0] or 0)

    def journal_mode(self) -> str:
        return str(self.conn.execute("PRAGMA journal_mode").fetchone()[0])

    def checkpoint(self) -> tuple[int, int, int]:
        r = self.conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
        return int(r[0]), int(r[1]), int(r[2])

    # ------------------------------------------------------------ history
    def _history(self, c: sqlite3.Connection, event_id: str, field: str, old: Any, new: Any,
                 observed_at: str, source_url: str | None = None, source_hash: str | None = None,
                 parser_version: str = PARSER_VERSION) -> None:
        c.execute(
            "INSERT INTO event_history (event_id, observed_at, field_name, old_value, new_value, source_url, "
            "source_hash, parser_version) VALUES (?,?,?,?,?,?,?,?)",
            (event_id, observed_at, field, _j(old), _j(new), source_url, source_hash, parser_version))

    def _update_event(self, c: sqlite3.Connection, event_id: str, changes: dict[str, Any], observed_at: str,
                      source_url: str | None = None, source_hash: str | None = None) -> bool:
        row = c.execute("SELECT * FROM events WHERE event_id=?", (event_id,)).fetchone()
        if row is None:
            raise KeyError(event_id)
        material = False
        sets: dict[str, Any] = {}
        for k, v in changes.items():
            old = row[k]
            if _j(old) == _j(v):
                continue
            sets[k] = v
            if k in HISTORY_TRACKED:
                material = True
                self._history(c, event_id, k, old, v, observed_at, source_url, source_hash)
        if material:
            sets["last_changed_at"] = observed_at
        if sets:
            cols = ", ".join(f"{k}=?" for k in sets)
            c.execute(f"UPDATE events SET {cols} WHERE event_id=?", (*sets.values(), event_id))
        return material

    # ------------------------------------------------------------ queries
    def get_event(self, event_id: str) -> dict[str, Any] | None:
        r = self.conn.execute("SELECT * FROM events WHERE event_id=?", (event_id,)).fetchone()
        return dict(r) if r else None

    def events_between(self, start: datetime, end: datetime) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM events WHERE release_time_utc >= ? AND release_time_utc < ? "
            "ORDER BY release_time_utc, importance DESC, event_id", (iso_utc(start), iso_utc(end)))
        return [dict(r) for r in rows]

    def all_events(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM events ORDER BY release_time_utc, event_id")]

    def history(self, event_id: str | None = None) -> list[dict[str, Any]]:
        if event_id:
            rows = self.conn.execute("SELECT * FROM event_history WHERE event_id=? ORDER BY history_id",
                                     (event_id,))
        else:
            rows = self.conn.execute("SELECT * FROM event_history ORDER BY history_id")
        return [dict(r) for r in rows]

    def table(self, name: str, order: str = "1") -> list[dict[str, Any]]:
        allowed = {"source_fetches", "collector_runs", "parser_failures", "source_conflicts", "unmapped_titles",
                   "heartbeats", "source_health", "schedule_observations", "api_budget", "schema_migrations"}
        if name not in allowed:
            raise ValueError(name)
        return [dict(r) for r in self.conn.execute(f"SELECT * FROM {name} ORDER BY {order}")]

    def previous_period_event(self, event_key: str, period: str) -> dict[str, Any] | None:
        r = self.conn.execute(
            "SELECT * FROM events WHERE event_key=? AND period < ? AND actual IS NOT NULL "
            "ORDER BY period DESC, release_time_utc DESC LIMIT 1", (event_key, period)).fetchone()
        return dict(r) if r else None

    # ------------------------------------------------------------ schedule
    def upsert_schedule(self, observations: list[ScheduleObservation], observed_at: datetime | None = None
                        ) -> dict[str, int]:
        """Apply schedule observations from ONE successful source parse.

        - New canonical events are inserted.
        - A same-source time change is a reschedule: same event_id, history row.
        - A different official source disagreeing on time -> SOURCE_CONFLICT,
          both observations kept, release time NOT changed automatically.
        """
        assert self.catalog is not None
        ts = iso_utc(observed_at or now_utc())
        stats = {"seen": 0, "created": 0, "changed": 0, "rescheduled": 0, "conflicts": 0}
        with self.tx() as c:
            for ob in observations:
                stats["seen"] += 1
                eid = self.catalog.event_id(ob.event_key, ob.period, ob.release_type)
                d = self.catalog.get(ob.event_key)
                rt_utc = iso_utc(ob.release_time_utc)
                c.execute(
                    "INSERT INTO schedule_observations (event_id, source, observed_at, release_time_utc, "
                    "time_verified, source_title, source_url, source_event_id, source_hash) VALUES (?,?,?,?,?,?,?,?,?)",
                    (eid, ob.source, ts, rt_utc, int(ob.time_verified), ob.source_title, ob.source_url,
                     ob.source_event_id, ob.source_hash))
                row = c.execute("SELECT * FROM events WHERE event_id=?", (eid,)).fetchone()
                if row is None:
                    notes = dict(ob.extra)
                    if ob.period_inferred:
                        notes["period_inferred"] = True
                    c.execute(
                        "INSERT INTO events (event_id, event_key, event_name, agency, period, release_type, "
                        "release_time_utc, release_time_et, time_verified, importance, status, unit, "
                        "source_confidence, source_url, source_title, source_event_id, schedule_sources, "
                        "first_seen_at, last_checked_at, last_changed_at, parser_version, raw_snapshot_path, "
                        "notes_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (eid, ob.event_key, d["name"], d["agency"], ob.period, ob.release_type, rt_utc,
                         iso_et(ob.release_time_utc), int(ob.time_verified),
                         self.catalog.importance(ob.event_key, ob.release_type), EventStatus.SCHEDULED.value,
                         d.get("unit"), ob.source_confidence.value, ob.source_url, ob.source_title,
                         ob.source_event_id, json.dumps([ob.source]), ts, ts, ts, PARSER_VERSION,
                         ob.snapshot_path, json.dumps(notes, sort_keys=True)))
                    self._history(c, eid, "__created__", None, rt_utc, ts, ob.source_url, ob.source_hash)
                    stats["created"] += 1
                    if ob.release_type:
                        self._supersede_untyped(c, ob, eid, ts)
                    continue
                if ob.release_type:
                    # also for typed events that already exist (DBs written by an older build)
                    self._supersede_untyped(c, ob, eid, ts)

                sources = json.loads(row["schedule_sources"])
                changes: dict[str, Any] = {"last_checked_at": ts, "schedule_verification": "OK"}
                if ob.source not in sources:
                    sources.append(ob.source)
                    changes["schedule_sources"] = json.dumps(sorted(sources))
                # Owning agency's observation is authoritative for metadata.
                owner = ob.source.upper() == d["agency"]
                if rt_utc != row["release_time_utc"]:
                    upgrade = ob.time_verified and not row["time_verified"]
                    other = self._other_source_times(c, eid, ob.source)
                    disagreeing = {s: t for s, t in other.items() if t != rt_utc}
                    if disagreeing and not upgrade:
                        # Two official sources disagree: keep both observations and
                        # the stored time; flag SOURCE_CONFLICT (no automatic choice).
                        stats["conflicts"] += self._flag_conflict(
                            c, eid, "release_time_utc", {ob.source: rt_utc, **other}, ts, ob.source_url)
                        self._update_event(c, eid, changes, ts, ob.source_url, ob.source_hash)
                        continue
                    if not upgrade and not ob.time_verified and row["time_verified"]:
                        # Never replace a verified time with an unverified one.
                        self._update_event(c, eid, changes, ts, ob.source_url, ob.source_hash)
                        continue
                    changes["release_time_utc"] = rt_utc
                    changes["release_time_et"] = iso_et(ob.release_time_utc)
                    if not upgrade:
                        stats["rescheduled"] += 1
                        self._log_event("event_rescheduled", eid, old=row["release_time_utc"], new=rt_utc,
                                        source=ob.source)
                    if row["status"] in (EventStatus.VERIFIED, EventStatus.EVENT_PENDING,
                                         EventStatus.RELEASED_NO_PARSER,
                                         EventStatus.RELEASE_DELAYED_OR_UNAVAILABLE):
                        changes["status"] = EventStatus.SCHEDULED.value
                if ob.time_verified and not row["time_verified"]:
                    changes["time_verified"] = 1
                if owner:
                    changes.update(source_url=ob.source_url, source_title=ob.source_title,
                                   source_confidence=ob.source_confidence.value)
                    if ob.source_event_id:
                        changes["source_event_id"] = ob.source_event_id
                    if ob.snapshot_path:
                        changes["raw_snapshot_path"] = ob.snapshot_path
                if self._update_event(c, eid, changes, ts, ob.source_url, ob.source_hash):
                    stats["changed"] += 1
        return stats

    def _supersede_untyped(self, c: sqlite3.Connection, ob: ScheduleObservation, new_id: str, ts: str) -> None:
        """An event for the same release and period stored earlier WITHOUT a release
        type, by this source only, is the same release under an older identity.
        Mark it SUPERSEDED (kept for audit) so the calendar does not list it twice."""
        for r in c.execute(
                "SELECT event_id, status, schedule_sources, notes_json FROM events WHERE event_key=? AND period=? "
                "AND release_type IS NULL AND status NOT IN (?, ?)",
                (ob.event_key, ob.period, EventStatus.SUPERSEDED.value, EventStatus.RELEASE_CAPTURED.value)
        ).fetchall():
            if json.loads(r["schedule_sources"]) != [ob.source]:
                continue
            notes = json.loads(r["notes_json"] or "{}")
            notes["superseded_by"] = new_id
            self._update_event(c, r["event_id"], {"status": EventStatus.SUPERSEDED.value,
                                                  "notes_json": json.dumps(notes, sort_keys=True)},
                               ts, ob.source_url, ob.source_hash)
            self._log_event("event_superseded", r["event_id"], new=new_id, source=ob.source)

    def _other_source_times(self, c: sqlite3.Connection, eid: str, source: str) -> dict[str, str]:
        out: dict[str, str] = {}
        for r in c.execute(
                "SELECT source, release_time_utc, time_verified FROM schedule_observations WHERE event_id=? "
                "AND source != ? ORDER BY obs_id", (eid, source)):
            if r["time_verified"]:
                out[r["source"]] = r["release_time_utc"]
        return out

    def _flag_conflict(self, c: sqlite3.Connection, eid: str, field: str, observations: dict[str, Any],
                       ts: str, url: str | None) -> int:
        existing = c.execute(
            "SELECT observations_json FROM source_conflicts WHERE event_id=? AND field_name=? AND resolved=0 "
            "ORDER BY conflict_id DESC LIMIT 1", (eid, field)).fetchone()
        obs_json = json.dumps(observations, sort_keys=True)
        new = 0
        if existing is None or existing[0] != obs_json:
            c.execute("INSERT INTO source_conflicts (event_id, detected_at, field_name, observations_json) "
                      "VALUES (?,?,?,?)", (eid, ts, field, obs_json))
            self._log_event("source_conflict", eid, field=field, observations=observations)
            new = 1
        row = c.execute("SELECT status FROM events WHERE event_id=?", (eid,)).fetchone()
        if row and row[0] != EventStatus.SOURCE_CONFLICT:
            notes = json.loads(c.execute("SELECT notes_json FROM events WHERE event_id=?", (eid,)).fetchone()[0])
            notes["status_before_conflict"] = row[0]
            c.execute("UPDATE events SET notes_json=? WHERE event_id=?", (json.dumps(notes, sort_keys=True), eid))
            self._update_event(c, eid, {"status": EventStatus.SOURCE_CONFLICT.value}, ts, url)
        return new

    def resolve_conflicts_if_agreeing(self) -> int:
        """Clear SOURCE_CONFLICT when the latest observation of every source agrees."""
        n = 0
        with self.tx() as c:
            for r in c.execute("SELECT DISTINCT event_id FROM source_conflicts WHERE resolved=0").fetchall():
                eid = r[0]
                latest: dict[str, str] = {}
                for o in c.execute("SELECT source, release_time_utc, time_verified FROM schedule_observations "
                                   "WHERE event_id=? ORDER BY obs_id", (eid,)):
                    if o["time_verified"]:
                        latest[o["source"]] = o["release_time_utc"]
                if len(set(latest.values())) == 1:
                    ts = iso_utc(now_utc())
                    agreed = next(iter(latest.values()))
                    c.execute("UPDATE source_conflicts SET resolved=1, resolution=? WHERE event_id=? AND resolved=0",
                              (f"sources agree on {agreed}", eid))
                    ev = c.execute("SELECT * FROM events WHERE event_id=?", (eid,)).fetchone()
                    notes = json.loads(ev["notes_json"])
                    prev = notes.pop("status_before_conflict", EventStatus.SCHEDULED.value)
                    c.execute("UPDATE events SET notes_json=? WHERE event_id=?", (json.dumps(notes), eid))
                    ch: dict[str, Any] = {"status": prev}
                    if ev["release_time_utc"] != agreed:
                        ch["release_time_utc"] = agreed
                        ch["release_time_et"] = iso_et(parse_iso(agreed))
                    self._update_event(c, eid, ch, ts)
                    n += 1
        return n

    def mark_schedule_stale(self, source: str, reason: str, now: datetime | None = None,
                            exclude: set[str] | None = None) -> int:
        """Schedule parse/fetch failed (fully or partly): keep known events, flag the
        future ones this run could not re-confirm as STALE. Nothing is deleted."""
        ts = iso_utc(now or now_utc())
        n = 0
        exclude = exclude or set()
        with self.tx() as c:
            rows = c.execute("SELECT event_id, schedule_sources FROM events WHERE release_time_utc >= ?",
                             (ts,)).fetchall()
            for r in rows:
                if r["event_id"] in exclude:
                    continue
                if source in json.loads(r["schedule_sources"]):
                    if self._update_event(c, r["event_id"], {"schedule_verification": "STALE"}, ts):
                        n += 1
            self._source_health(c, source, success=False, ts=ts, error=reason, schedule_state="STALE")
        return n

    def mark_missing_from_source(self, source: str, seen_ids: set[str], window: tuple[datetime, datetime],
                                 now: datetime | None = None) -> list[str]:
        """Future events previously listed by `source` but absent from its latest
        complete listing are flagged (never deleted, never auto-cancelled)."""
        ts = iso_utc(now or now_utc())
        flagged = []
        with self.tx() as c:
            rows = c.execute(
                "SELECT event_id, schedule_sources, schedule_verification FROM events WHERE release_time_utc >= ? "
                "AND release_time_utc < ? AND release_time_utc >= ?",
                (iso_utc(window[0]), iso_utc(window[1]), ts)).fetchall()
            for r in rows:
                if source in json.loads(r["schedule_sources"]) and r["event_id"] not in seen_ids:
                    if self._update_event(c, r["event_id"], {"schedule_verification": "MISSING_FROM_SOURCE"}, ts):
                        flagged.append(r["event_id"])
        return flagged

    def record_unmapped(self, source: str, titles: list[str], now: datetime | None = None) -> None:
        ts = iso_utc(now or now_utc())
        with self.tx() as c:
            for t in titles:
                c.execute(
                    "INSERT INTO unmapped_titles (source, title, first_seen_at, last_seen_at) VALUES (?,?,?,?) "
                    "ON CONFLICT(source, title) DO UPDATE SET last_seen_at=excluded.last_seen_at, "
                    "seen_count=seen_count+1", (source, t, ts, ts))

    # ------------------------------------------------------------ status
    def set_status(self, event_id: str, new: EventStatus, reason: str | None = None,
                   now: datetime | None = None, extra: dict[str, Any] | None = None) -> bool:
        ts = iso_utc(now or now_utc())
        with self.tx() as c:
            row = c.execute("SELECT status FROM events WHERE event_id=?", (event_id,)).fetchone()
            if row is None:
                raise KeyError(event_id)
            old = EventStatus(row[0])
            if old == new:
                if extra:
                    self._update_event(c, event_id, extra, ts)
                return False
            if not transition_allowed(old, new):
                log.warning("refused transition %s %s -> %s", event_id, old, new)
                return False
            changes = {"status": new.value, **(extra or {})}
            self._update_event(c, event_id, changes, ts, reason)
            return True

    def touch_poll(self, event_id: str, now: datetime | None = None) -> None:
        ts = iso_utc(now or now_utc())
        with self.tx() as c:
            c.execute("UPDATE events SET last_poll_at=?, poll_count=poll_count+1 WHERE event_id=?", (ts, event_id))

    # ------------------------------------------------------------ releases
    def apply_release(self, obs: ReleaseObservation, now: datetime | None = None) -> dict[str, Any]:
        """Store an official release. Fail-closed rules:
        - only PRIMARY_* confidence may set values;
        - previous = stored prior official actual if we have it, else the value
          the release itself publishes for the prior period;
        - revised_previous = the release's prior-period figure when it differs
          from what we stored (or the source flags it revised); the old figure
          stays in history on the prior event;
        - forecast stays as-is (null without a verified provider); surprise only
          computed when a forecast exists.
        """
        if obs.source_confidence not in PRODUCTION_CONFIDENCE:
            raise ValueError(f"refusing non-primary source {obs.source_confidence}")
        ts = iso_utc(now or now_utc())
        with self.tx() as c:
            ev = c.execute("SELECT * FROM events WHERE event_id=?", (obs.event_id,)).fetchone()
            if ev is None:
                raise KeyError(obs.event_id)
            if ev["status"] == EventStatus.RELEASE_CAPTURED and ev["actual"] is not None:
                head = obs.headline
                if head and head.actual is not None and abs(head.actual - ev["actual"]) > 1e-9:
                    # A different official value for an already captured release.
                    self._flag_conflict(c, obs.event_id, "actual",
                                        {"stored": ev["actual"], "new_observation": head.actual,
                                         "url": obs.source_url}, ts, obs.source_url)
                    return {"status": "conflict"}
                return {"status": "unchanged"}

            if ev["release_type"] in ("SECOND", "THIRD", "UPDATED"):
                # Later estimates: "previous" is the earlier estimate of the same period.
                prior = c.execute(
                    "SELECT * FROM events WHERE event_key=? AND period=? AND release_time_utc < ? "
                    "AND actual IS NOT NULL ORDER BY release_time_utc DESC LIMIT 1",
                    (ev["event_key"], ev["period"], ev["release_time_utc"])).fetchone()
            else:
                prior = c.execute(
                    "SELECT * FROM events WHERE event_key=? AND period < ? AND actual IS NOT NULL "
                    "ORDER BY period DESC, release_time_utc DESC LIMIT 1",
                    (ev["event_key"], ev["period"])).fetchone()
            prior_measures = {m["key"]: m for m in json.loads(prior["measures_json"] or "[]")} if prior else {}
            measures_out = []
            for m in obs.measures:
                published_prior = m.previous
                stored_prior = prior_measures.get(m.key, {}).get("actual") if prior else None
                previous, revised = None, None
                if stored_prior is not None:
                    previous = stored_prior
                    if published_prior is not None and abs(published_prior - stored_prior) > 1e-9:
                        revised = published_prior
                elif published_prior is not None:
                    if obs.published_prior_flagged_revised:
                        revised = published_prior
                    else:
                        previous = published_prior
                if m.revised_previous is not None and revised is None and stored_prior is None:
                    revised = m.revised_previous
                measures_out.append({**m.model_dump(), "previous": previous, "revised_previous": revised})
            head = measures_out[0] if measures_out else {}
            forecast = ev["forecast"]
            surprise_abs = surprise_pct = None
            if forecast is not None and head.get("actual") is not None:
                surprise_abs = round(head["actual"] - forecast, 10)
                if abs(forecast) > 1e-12:
                    surprise_pct = round((head["actual"] - forecast) / abs(forecast), 10)
            changes = {
                "actual": head.get("actual"), "previous": head.get("previous"),
                "revised_previous": head.get("revised_previous"),
                "unit": head.get("unit") or ev["unit"],
                "measures_json": json.dumps(measures_out, sort_keys=True),
                "surprise_absolute": surprise_abs, "surprise_pct": surprise_pct,
                "release_source_url": obs.source_url, "release_snapshot_path": obs.snapshot_path,
                "release_source_confidence": obs.source_confidence.value, "release_source_hash": obs.source_hash,
                "release_captured_at": ts, "document_url": obs.document_url,
                "parser_version": obs.parser_version,
            }
            old_status = EventStatus(ev["status"])
            if transition_allowed(old_status, EventStatus.RELEASE_CAPTURED):
                changes["status"] = EventStatus.RELEASE_CAPTURED.value
            self._update_event(c, obs.event_id, changes, ts, obs.source_url, obs.source_hash)
            # Record revisions of the prior period on the prior event's history.
            if prior is not None:
                for m in measures_out:
                    if m["revised_previous"] is not None:
                        self._history(c, prior["event_id"], f"revised_by_later_release:{m['key']}",
                                      prior_measures.get(m["key"], {}).get("actual"), m["revised_previous"], ts,
                                      obs.source_url, obs.source_hash, obs.parser_version)
                        self._log_event("event_revised", prior["event_id"], measure=m["key"],
                                        new=m["revised_previous"], by=obs.event_id)
            self._log_event("event_released", obs.event_id, actual=head.get("actual"))
        return {"status": "captured", "measures": measures_out}

    def record_parse_failure(self, source: str, kind: str, error: str, event_id: str | None = None,
                             url: str | None = None, snapshot_path: str | None = None,
                             now: datetime | None = None) -> None:
        ts = iso_utc(now or now_utc())
        with self.tx() as c:
            c.execute("INSERT INTO parser_failures (observed_at, source, kind, event_id, url, error, snapshot_path, "
                      "parser_version) VALUES (?,?,?,?,?,?,?,?)",
                      (ts, source, kind, event_id, url, error[:2000], snapshot_path, PARSER_VERSION))
        self._log_event("parse_failed", event_id, source=source, kind=kind, error=error[:300])

    # ------------------------------------------------------------ fetches
    def record_fetch(self, *, source: str, url: str, started_at: datetime, finished_at: datetime,
                     http_status: int | None, success: bool, content_hash: str | None = None,
                     content_length: int | None = None, error: str | None = None,
                     snapshot_path: str | None = None, purpose: str | None = None, event_id: str | None = None,
                     http_date: str | None = None) -> int:
        with self.tx() as c:
            cur = c.execute(
                "INSERT INTO source_fetches (source, purpose, event_id, url, started_at, finished_at, http_status, "
                "success, content_hash, content_length, http_date, error, snapshot_path) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (source, purpose, event_id, url, iso_utc(started_at), iso_utc(finished_at), http_status,
                 int(success), content_hash, content_length, http_date, error, snapshot_path))
            self._source_health(c, source, success=success, ts=iso_utc(finished_at), error=error)
            return int(cur.lastrowid)

    def _source_health(self, c: sqlite3.Connection, source: str, *, success: bool, ts: str,
                       error: str | None = None, schedule_state: str | None = None) -> None:
        c.execute("INSERT OR IGNORE INTO source_health (source) VALUES (?)", (source,))
        if success:
            c.execute("UPDATE source_health SET last_success_at=?, consecutive_failures=0 WHERE source=?",
                      (ts, source))
        else:
            c.execute("UPDATE source_health SET last_failure_at=?, consecutive_failures=consecutive_failures+1, "
                      "last_error=? WHERE source=?", (ts, (error or "")[:500], source))
        if schedule_state:
            c.execute("UPDATE source_health SET schedule_state=? WHERE source=?", (schedule_state, source))

    def set_schedule_state(self, source: str, state: str) -> None:
        with self.tx() as c:
            c.execute("INSERT OR IGNORE INTO source_health (source) VALUES (?)", (source,))
            c.execute("UPDATE source_health SET schedule_state=? WHERE source=?", (state, source))

    def budget_use(self, source: str, day: str, limit: int) -> bool:
        """Consume one unit of a daily request budget. False if exhausted."""
        with self.tx() as c:
            r = c.execute("SELECT used FROM api_budget WHERE source=? AND day=?", (source, day)).fetchone()
            used = r[0] if r else 0
            if used >= limit:
                return False
            c.execute("INSERT INTO api_budget (source, day, used) VALUES (?,?,1) ON CONFLICT(source, day) "
                      "DO UPDATE SET used=used+1", (source, day))
            return True

    # ------------------------------------------------------------ runs
    def start_run(self, kind: str, sources: list[str], now: datetime | None = None) -> int:
        with self.tx() as c:
            cur = c.execute("INSERT INTO collector_runs (kind, started_at, sources) VALUES (?,?,?)",
                            (kind, iso_utc(now or now_utc()), json.dumps(sources)))
            return int(cur.lastrowid)

    def finish_run(self, run_id: int, *, success: bool, seen: int, created: int, changed: int,
                   errors: list[str], now: datetime | None = None) -> None:
        with self.tx() as c:
            c.execute("UPDATE collector_runs SET finished_at=?, success=?, events_seen=?, events_created=?, "
                      "events_changed=?, errors_json=? WHERE run_id=?",
                      (iso_utc(now or now_utc()), int(success), seen, created, changed, json.dumps(errors), run_id))

    def last_run(self, kind: str | None = None, success_only: bool = False) -> dict[str, Any] | None:
        q = "SELECT * FROM collector_runs WHERE finished_at IS NOT NULL"
        args: list[Any] = []
        if kind:
            q += " AND kind=?"
            args.append(kind)
        if success_only:
            q += " AND success=1"
        r = self.conn.execute(q + " ORDER BY run_id DESC LIMIT 1", args).fetchone()
        return dict(r) if r else None

    # ------------------------------------------------------------ heartbeats
    def heartbeat(self, component: str, pid: int, details: dict[str, Any], now: datetime | None = None) -> None:
        with self.tx() as c:
            c.execute("INSERT INTO heartbeats (component, timestamp_utc, pid, details_json) VALUES (?,?,?,?) "
                      "ON CONFLICT(component) DO UPDATE SET timestamp_utc=excluded.timestamp_utc, pid=excluded.pid, "
                      "details_json=excluded.details_json",
                      (component, iso_utc(now or now_utc()), pid, json.dumps(details, sort_keys=True)))

    def get_heartbeat(self, component: str) -> dict[str, Any] | None:
        r = self.conn.execute("SELECT * FROM heartbeats WHERE component=?", (component,)).fetchone()
        return dict(r) if r else None

    # ------------------------------------------------------------ logging hook
    def _log_event(self, event_type: str, event_id: str | None, **fields: Any) -> None:
        from .logging_setup import jlog

        jlog(event_type, event_id=event_id, **fields)

    def recent_failures(self, table: str, since: datetime) -> int:
        if table == "parser_failures":
            r = self.conn.execute("SELECT COUNT(*) FROM parser_failures WHERE observed_at >= ?", (iso_utc(since),))
        elif table == "source_fetches":
            r = self.conn.execute("SELECT COUNT(*) FROM source_fetches WHERE success=0 AND started_at >= ?",
                                  (iso_utc(since),))
        else:
            raise ValueError(table)
        return int(r.fetchone()[0])


def open_store(path: Path | str, catalog: EventCatalog | None = None) -> Store:
    s = Store(path, catalog)
    s.migrate()
    return s


def utc_day(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d")


__all__ = ["Store", "open_store", "SCHEMA_VERSION", "sha256_file", "utc_day", "timedelta"]
