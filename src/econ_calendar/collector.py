"""Collection orchestration: schedule sync, status maintenance, release capture."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from .config import Settings
from .db import Store
from .logging_setup import jlog
from .models import (EventStatus, ParseFailure, ReleaseNoLongerAvailable, ReleaseNotYetAvailable)
from .normalize import EventCatalog, iso_utc, now_utc, parse_iso
from .sources.base import BaseAdapter, FetchError
from .sources.bea import BEAAdapter
from .sources.bls import BLSAdapter
from .sources.census import CensusAdapter
from .sources.federal_reserve import FedAdapter

log = logging.getLogger("econ_calendar.collector")

ADAPTERS: dict[str, type[BaseAdapter]] = {"bls": BLSAdapter, "bea": BEAAdapter, "census": CensusAdapter,
                                          "fed": FedAdapter}
AGENCY_SOURCE = {"BLS": "bls", "BEA": "bea", "CENSUS": "census", "FED": "fed"}


def make_catalog(settings: Settings) -> EventCatalog:
    return EventCatalog(settings.event_defs(), bool(settings.events.get("allow_unvalidated_parsers", False)))


class Collector:
    def __init__(self, settings: Settings, store: Store, catalog: EventCatalog | None = None,
                 adapters: dict[str, BaseAdapter] | None = None, **client_kw: Any):
        self.settings = settings
        self.store = store
        self.catalog = catalog or store.catalog or make_catalog(settings)
        self._client_kw = client_kw
        self.adapters: dict[str, BaseAdapter] = adapters or {}

    def adapter(self, source: str) -> BaseAdapter:
        if source not in self.adapters:
            self.adapters[source] = ADAPTERS[source](self.settings, self.store, self.catalog, **self._client_kw)
        return self.adapters[source]

    def close(self) -> None:
        for a in self.adapters.values():
            a.close()

    # ------------------------------------------------------------ schedule
    def sync(self, sources: list[str] | None = None, *, kind: str = "sync", past_days: int = 30,
             future_days: int = 90, now: datetime | None = None) -> dict[str, Any]:
        now = now or now_utc()
        sources = sources or list(ADAPTERS)
        start, end = now - timedelta(days=past_days), now + timedelta(days=future_days)
        run_id = self.store.start_run(kind, sources, now)
        jlog("collector_started", run_id=run_id, kind=kind, sources=sources)
        totals = {"seen": 0, "created": 0, "changed": 0, "rescheduled": 0, "conflicts": 0}
        errors: list[str] = []
        per_source: dict[str, Any] = {}
        ok_all = True
        for src in sources:
            try:
                res = self.adapter(src).sync_schedule(start, end)
            except Exception as e:  # never let one adapter kill the run
                log.exception("adapter %s crashed", src)
                res = None
                errors.append(f"{src}: adapter error {type(e).__name__}: {e}")
            if res is None:
                self.store.mark_schedule_stale(src, "adapter error")
                ok_all = False
                per_source[src] = {"complete": False}
                continue
            stats = self.store.upsert_schedule(res.observations, now) if res.observations else {
                "seen": 0, "created": 0, "changed": 0, "rescheduled": 0, "conflicts": 0}
            for k in totals:
                totals[k] += stats[k]
            if res.unmapped:
                self.store.record_unmapped(src, sorted(set(res.unmapped)), now)
            seen_ids = {self.catalog.event_id(o.event_key, o.period, o.release_type) for o in res.observations}
            if res.complete and res.observations:
                missing = self.store.mark_missing_from_source(src, seen_ids, (start, end), now)
                self.store.set_schedule_state(src, "OK")
            else:
                missing = []
                stale = self.store.mark_schedule_stale(src, "; ".join(res.errors)[:500] or "no observations", now,
                                                       exclude=seen_ids)
                ok_all = False
                errors.append(f"{src}: schedule incomplete -> {stale} future events marked STALE")
            errors += [f"{src}: {e}" for e in res.errors]
            per_source[src] = {"complete": res.complete, "observations": len(res.observations),
                               "unmapped": len(set(res.unmapped)), "errors": len(res.errors), "missing": missing,
                               **stats}
        self.store.resolve_conflicts_if_agreeing()
        self.refresh_statuses(now)
        self.store.finish_run(run_id, success=ok_all, seen=totals["seen"], created=totals["created"],
                              changed=totals["changed"], errors=errors, now=now_utc())
        jlog("collector_completed", run_id=run_id, success=ok_all, **totals)
        return {"run_id": run_id, "success": ok_all, "totals": totals, "sources": per_source, "errors": errors}

    # ------------------------------------------------------------ statuses
    def refresh_statuses(self, now: datetime | None = None) -> None:
        """Past events without a trusted parser -> RELEASED_NO_PARSER."""
        now = now or now_utc()
        for ev in self.store.events_between(now - timedelta(days=400), now):
            if ev["status"] in (EventStatus.SCHEDULED, EventStatus.VERIFIED, EventStatus.EVENT_PENDING):
                if self.catalog.parser_for(ev["event_key"]) is None:
                    self.store.set_status(ev["event_id"], EventStatus.RELEASED_NO_PARSER, now=now)

    # ------------------------------------------------------------ releases
    def capture(self, event_id: str, now: datetime | None = None) -> str:
        """One attempt to read the official release. Returns an outcome string:
        captured | not_yet | no_longer_available | parse_failed | fetch_failed | unsupported."""
        now = now or now_utc()
        ev = self.store.get_event(event_id)
        if ev is None:
            raise KeyError(event_id)
        if self.catalog.parser_for(ev["event_key"]) is None:
            return "unsupported"
        src = AGENCY_SOURCE[ev["agency"]]
        self.store.touch_poll(event_id, now)
        try:
            obs = self.adapter(src).fetch_release(ev)
        except ReleaseNotYetAvailable as e:
            log.info("%s not yet available: %s", event_id, e)
            return "not_yet"
        except ReleaseNoLongerAvailable as e:
            self.store.set_status(event_id, EventStatus.RELEASED_NO_PARSER, now=now)
            self._note(event_id, "backfill", f"not available from source endpoint: {e}")
            return "no_longer_available"
        except ParseFailure as e:
            self.store.record_parse_failure(src, "release", str(e), event_id=event_id, now=now)
            self.store.set_status(event_id, EventStatus.RELEASE_PUBLISHED_PARSE_FAILED, str(e), now=now,
                                  extra={"actual": None})
            return "parse_failed"
        except FetchError as e:
            log.warning("%s release fetch failed: %s", event_id, e)
            return "fetch_failed"
        result = self.store.apply_release(obs, now)
        return "captured" if result["status"] in ("captured", "unchanged") else result["status"]

    def _note(self, event_id: str, key: str, value: Any) -> None:
        import json

        with self.store.tx() as c:
            r = c.execute("SELECT notes_json FROM events WHERE event_id=?", (event_id,)).fetchone()
            notes = json.loads(r[0] or "{}")
            notes[key] = value
            c.execute("UPDATE events SET notes_json=? WHERE event_id=?", (json.dumps(notes, sort_keys=True),
                                                                          event_id))

    def backfill(self, past_days: int = 30, now: datetime | None = None) -> dict[str, str]:
        """Try once to capture actuals for already-released events (supported parsers only)."""
        now = now or now_utc()
        out: dict[str, str] = {}
        for ev in self.store.events_between(now - timedelta(days=past_days), now):
            if ev["actual"] is not None or ev["status"] in (EventStatus.RELEASE_CAPTURED, EventStatus.SUPERSEDED):
                continue
            if self.catalog.parser_for(ev["event_key"]) is None:
                continue
            if parse_iso(ev["release_time_utc"]) > now:
                continue
            out[ev["event_id"]] = self.capture(ev["event_id"], now)
        return out


__all__ = ["Collector", "make_catalog", "iso_utc"]
