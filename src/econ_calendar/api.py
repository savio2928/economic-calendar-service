"""Local read-only API (FastAPI). Binds to 127.0.0.1:8765 by default.

No mutation endpoints. Every request opens the SQLite database read-only.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Callable

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse

from . import __version__
from .config import Settings, settings as default_settings
from .db import Store
from .normalize import iso_utc, now_utc, parse_iso
from .views import Views, full_record


def create_app(cfg: Settings | None = None, now_fn: Callable[[], datetime] = now_utc) -> FastAPI:
    cfg = cfg or default_settings()
    app = FastAPI(title="Economic Calendar (official U.S. sources)", version=__version__,
                  docs_url=None, redoc_url=None, openapi_url=None)
    defs = cfg.event_defs()

    def views() -> tuple[Store, Views]:
        if not cfg.db_path.exists():
            raise HTTPException(503, "database not initialised; run econ-calendar init-db")
        st = Store(cfg.db_path, readonly=True)
        return st, Views(st, defs)

    def respond(fn: Callable[[Views, datetime], Any]) -> Any:
        st, v = views()
        try:
            return fn(v, now_fn())
        finally:
            st.close()

    @app.get("/health")
    def health() -> JSONResponse:
        try:
            st, v = views()
        except HTTPException as e:
            return JSONResponse({"status": "DOWN", "db_ok": False, "error": e.detail}, status_code=503)
        try:
            now = now_fn()
            st.conn.execute("SELECT 1").fetchone()
            hb = st.get_heartbeat("daemon")
            sched = st.get_heartbeat("scheduler")
            quality, warnings = v.data_quality(now)
            hb_age = (now - parse_iso(hb["timestamp_utc"])).total_seconds() if hb else None
            last = st.last_run()
            status = "OK" if hb_age is not None and hb_age < 180 else "DEGRADED"
            return JSONResponse({
                "status": status, "version": __version__, "now": iso_utc(now), "db_ok": True,
                "daemon_heartbeat_age_seconds": hb_age,
                "scheduler_heartbeat": sched["timestamp_utc"] if sched else None,
                "data_quality": quality, "warnings": warnings,
                "last_collector_run": {k: last[k] for k in ("run_id", "kind", "started_at", "finished_at",
                                                            "success")} if last else None,
            })
        finally:
            st.close()

    @app.get("/calendar/today")
    def today() -> Any:
        return respond(lambda v, now: {"generated_at": iso_utc(now), "events": v.day(now)})

    @app.get("/calendar/tomorrow")
    def tomorrow() -> Any:
        return respond(lambda v, now: {"generated_at": iso_utc(now), "events": v.day(now, 1)})

    @app.get("/calendar/week")
    def week() -> Any:
        return respond(lambda v, now: {"generated_at": iso_utc(now), "events": v.week(now)})

    @app.get("/calendar/high-impact")
    def high_impact() -> Any:
        return respond(lambda v, now: {"generated_at": iso_utc(now), "events": v.high_impact(now)})

    @app.get("/calendar/next")
    def next_event() -> Any:
        def f(v: Views, now: datetime) -> Any:
            e = v.next_event(now)
            if e is None:
                return {"generated_at": iso_utc(now), "event": None}
            from .views import compact_rows
            return {"generated_at": iso_utc(now), "event": compact_rows(e, defs)[0],
                    "minutes_until_release": int((parse_iso(e["release_time_utc"]) - now) / timedelta(minutes=1))}
        return respond(f)

    @app.get("/calendar/events/{event_id}")
    def event(event_id: str) -> Any:
        def f(v: Views, now: datetime) -> Any:
            e = v.store.get_event(event_id)
            if e is None:
                raise HTTPException(404, f"unknown event_id {event_id}")
            return {"event": full_record(e), "history": v.store.history(event_id)}
        return respond(f)

    @app.get("/calendar/released-today")
    def released_today() -> Any:
        return respond(lambda v, now: {"generated_at": iso_utc(now), "events": v.released_today(now)})

    @app.get("/calendar/claude-context")
    def claude_context() -> Any:
        return respond(lambda v, now: v.claude_context(now))

    return app


def serve(cfg: Settings | None = None) -> None:  # pragma: no cover - exercised on the Mac
    import uvicorn

    cfg = cfg or default_settings()
    uvicorn.run(create_app(cfg), host=cfg.api_host, port=cfg.api_port, log_level="warning")
