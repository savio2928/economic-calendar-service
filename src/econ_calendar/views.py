"""Read-only views shared by the API, CLI and review exports.

The compact Benzinga-like representation and the Claude context object are
built here, deterministically, from the stored canonical records. Raw HTML is
never returned.
"""

from __future__ import annotations

import json
from datetime import datetime, time, timedelta
from typing import Any

from .db import Store
from .normalize import ET, UTC, iso_utc, now_utc, parse_iso, utc_to_et

OFFICIAL = {"PRIMARY_STRUCTURED", "PRIMARY_OFFICIAL_PAGE", "PRIMARY_OFFICIAL_PDF"}
STATUS_PUBLIC = {
    "SCHEDULED": "scheduled", "VERIFIED": "scheduled", "EVENT_PENDING": "pending",
    "POLLING_RELEASE": "awaiting_release", "RELEASE_CAPTURED": "released",
    "RELEASE_DELAYED_OR_UNAVAILABLE": "delayed_or_unavailable",
    "RELEASE_PUBLISHED_PARSE_FAILED": "released_parse_failed", "SOURCE_CONFLICT": "source_conflict",
    "RELEASED_NO_PARSER": "released_value_not_captured", "CANCELLED": "cancelled",
    "SUPERSEDED": "superseded",
}
HIDDEN = {"SUPERSEDED"}  # kept in the DB and /calendar/events/{id}, never listed


def day_bounds_et(d: datetime) -> tuple[datetime, datetime]:
    local = utc_to_et(d).date()
    start = datetime.combine(local, time(0, 0), tzinfo=ET)
    end = datetime.combine(local + timedelta(days=1), time(0, 0), tzinfo=ET)
    return start.astimezone(UTC), end.astimezone(UTC)


def _measures(ev: dict[str, Any]) -> list[dict[str, Any]]:
    return json.loads(ev.get("measures_json") or "[]")


def compact_rows(ev: dict[str, Any], catalog_defs: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """One Benzinga-like row per measure (headline first)."""
    et = utc_to_et(parse_iso(ev["release_time_utc"]))
    headline = (catalog_defs or {}).get(ev["event_key"], {}).get("headline") or ev["event_name"]
    base = {
        "event_id": ev["event_id"], "country": ev["country"], "date": et.strftime("%Y-%m-%d"),
        "time": et.strftime("%H:%M"), "timezone": "America/New_York",
        "time_verified": bool(ev["time_verified"]), "importance": ev["importance"],
        "forecast": None if ev["forecast"] is None else ev["forecast"],
        "status": STATUS_PUBLIC.get(ev["status"], ev["status"].lower()),
        "source": ev["agency"],
        "source_quality": "official" if ev["source_confidence"] in OFFICIAL else "unverified",
        "source_url": ev.get("release_source_url") or ev["source_url"],
        "period": ev["period"],
    }
    ms = _measures(ev)
    if not ms:
        return [{"event": headline, **base, "actual": ev["actual"], "previous": ev["previous"],
                 "revised": ev["revised_previous"], "unit": ev["unit"]}]
    rows = []
    for i, m in enumerate(ms):
        row = {"event": headline if i == 0 else m["name"], **base, "actual": m.get("actual"),
               "previous": m.get("previous"), "revised": m.get("revised_previous"), "unit": m.get("unit")}
        if i:
            row["forecast"] = None
        rows.append(row)
    return rows


def full_record(ev: dict[str, Any]) -> dict[str, Any]:
    out = dict(ev)
    out["measures"] = _measures(ev)
    out["notes"] = json.loads(ev.get("notes_json") or "{}")
    out["schedule_sources"] = json.loads(ev.get("schedule_sources") or "[]")
    for k in ("measures_json", "notes_json"):
        out.pop(k, None)
    out["time_verified"] = bool(out["time_verified"])
    return out


class Views:
    def __init__(self, store: Store, catalog_defs: dict[str, Any] | None = None):
        self.store = store
        self.defs = catalog_defs or {}

    def _with_prior(self, e: dict[str, Any]) -> dict[str, Any]:
        """For a not-yet-released event, show the last official value as `previous`
        (carried from the stored prior release; never estimated)."""
        if e["actual"] is not None or e["previous"] is not None:
            return e
        prior = self.store.previous_period_event(e["event_key"], e["period"]) if e["release_type"] in (
            None, "ADVANCE") else None
        if prior is None:
            return e
        e = dict(e)
        e["previous"] = prior["actual"]
        prior_ms = _measures(prior)
        if prior_ms:
            e["measures_json"] = json.dumps([{**m, "actual": None, "previous": m.get("actual"),
                                              "revised_previous": None} for m in prior_ms])
        return e

    def _rows(self, events: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for e in events:
            if e["status"] in HIDDEN:
                continue
            out += compact_rows(self._with_prior(e), self.defs)
        return out

    def day(self, now: datetime, offset_days: int = 0) -> list[dict[str, Any]]:
        s, e = day_bounds_et(now + timedelta(days=offset_days))
        return self._rows(self.store.events_between(s, e))

    def week(self, now: datetime) -> list[dict[str, Any]]:
        s, _ = day_bounds_et(now)
        return self._rows(self.store.events_between(s, s + timedelta(days=7)))

    def high_impact(self, now: datetime, days: int = 14, min_importance: int = 4) -> list[dict[str, Any]]:
        evs = [e for e in self.store.events_between(now, now + timedelta(days=days)) if e["importance"] >= min_importance]
        return self._rows(evs)

    def next_event(self, now: datetime, min_importance: int = 1) -> dict[str, Any] | None:
        for e in self.store.events_between(now, now + timedelta(days=120)):
            if e["importance"] >= min_importance and e["status"] not in ("CANCELLED", *HIDDEN):
                return e
        return None

    def released_today(self, now: datetime) -> list[dict[str, Any]]:
        s, _ = day_bounds_et(now)
        evs = [e for e in self.store.events_between(s, now + timedelta(seconds=1))]
        return self._rows(evs)

    # ------------------------------------------------------------ Claude
    def data_quality(self, now: datetime) -> tuple[str, list[str]]:
        warnings: list[str] = []
        level = 0  # 0 GOOD, 1 DEGRADED, 2 STALE, 3 BAD
        health = {r["source"]: r for r in self.store.table("source_health")}
        for src in ("bls", "bea", "census", "fed"):
            h = health.get(src)
            if h is None or h["last_success_at"] is None:
                warnings.append(f"{src.upper()} schedule has never been fetched successfully.")
                level = max(level, 2)
                continue
            if h["schedule_state"] == "STALE":
                warnings.append(f"{src.upper()} schedule verification is STALE (last error: {h['last_error']}).")
                level = max(level, 2)
            age = now - parse_iso(h["last_success_at"])
            if age > timedelta(days=8):
                warnings.append(f"{src.upper()} last successful fetch {age.days} days ago.")
                level = max(level, 2)
        hb = self.store.get_heartbeat("daemon")
        if hb is None or now - parse_iso(hb["timestamp_utc"]) > timedelta(minutes=3):
            warnings.append("Collector daemon heartbeat is missing or stale.")
            level = max(level, 1)
        conflicts = [c for c in self.store.table("source_conflicts") if not c["resolved"]]
        if conflicts:
            warnings.append(f"{len(conflicts)} unresolved official-source conflict(s).")
            level = max(level, 1)
        return ["GOOD", "DEGRADED", "STALE", "BAD"][level], warnings

    def claude_context(self, now: datetime | None = None) -> dict[str, Any]:
        now = now or now_utc()
        quality, warnings = self.data_quality(now)
        nxt = self.next_event(now, min_importance=3)
        next_obj = None
        if nxt is not None:
            et = utc_to_et(parse_iso(nxt["release_time_utc"]))
            head = compact_rows(self._with_prior(nxt), self.defs)[0]
            next_obj = {
                "event": nxt["event_name"], "event_id": nxt["event_id"], "date": et.strftime("%Y-%m-%d"),
                "time_et": et.strftime("%H:%M"), "time_verified": bool(nxt["time_verified"]),
                "minutes_until_release": int((parse_iso(nxt["release_time_utc"]) - now).total_seconds() // 60),
                "importance": nxt["importance"], "actual": head["actual"], "forecast": None,
                "previous": head["previous"], "source": nxt["agency"], "status": head["status"],
            }
            if not nxt["time_verified"]:
                warnings.append(f"Next event time for {nxt['event_id']} is the agency's normal time, not yet "
                                "confirmed on the official calendar.")
        upcoming = [r for r in self.high_impact(now, days=7) if r["event_id"] != (nxt or {}).get("event_id")][:8]
        released = [r for r in self.released_today(now)]
        if not any(e["forecast"] is not None for e in self.store.all_events()):
            warnings.insert(0, "No verified consensus forecast provider configured.")
        for r in released:
            if r["status"] in ("released_value_not_captured", "released_parse_failed", "delayed_or_unavailable"):
                warnings.append(f"{r['event_id']}: {r['status']} (actual is null; do not infer).")
        return {
            "generated_at": iso_utc(now), "market_timezone": "America/New_York", "data_quality": quality,
            "next_event": next_obj, "upcoming_high_impact": upcoming, "released_today": released,
            "warnings": sorted(set(warnings), key=warnings.index),
        }
