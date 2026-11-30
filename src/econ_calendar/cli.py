"""econ-calendar command line."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from typing import Any

from .config import load_settings


def _store(settings, catalog=None):
    from .collector import make_catalog
    from .db import open_store

    settings.ensure_dirs()
    return open_store(settings.db_path, catalog or make_catalog(settings))


def _print(obj: Any) -> None:
    print(json.dumps(obj, indent=2, sort_keys=True, default=str))


def cmd_init_db(settings, args) -> int:
    st = _store(settings)
    print(f"database ready: {settings.db_path} (schema v{st.schema_version()}, journal_mode={st.journal_mode()})")
    return 0


def _collector(settings, st):
    from .collector import Collector

    return Collector(settings, st)


def cmd_sync(settings, args) -> int:
    st = _store(settings)
    col = _collector(settings, st)
    try:
        out = col.sync([args.source] if args.source else None, kind="manual_sync", past_days=args.past_days,
                       future_days=args.future_days)
        if args.backfill:
            out["backfill"] = col.backfill(past_days=args.past_days)
    finally:
        col.close()
    _print(out)
    return 0 if out["success"] else 2


def cmd_verify(settings, args) -> int:
    st = _store(settings)
    col = _collector(settings, st)
    try:
        out = col.sync(None, kind="manual_verify", past_days=1, future_days=14)
    finally:
        col.close()
    _print({"success": out["success"], "sources": out["sources"], "errors": out["errors"]})
    return 0 if out["success"] else 2


def cmd_backfill(settings, args) -> int:
    st = _store(settings)
    col = _collector(settings, st)
    try:
        _print(col.backfill(past_days=args.past_days))
    finally:
        col.close()
    return 0


def cmd_daemon(settings, args) -> int:  # pragma: no cover
    from .logging_setup import setup_logging
    from .scheduler import Daemon

    settings.ensure_dirs()
    setup_logging(settings.logs_dir, name="app", jsonl_name="events.jsonl")
    Daemon(settings, serve_api=not args.no_api).run()
    return 0


def cmd_api(settings, args) -> int:  # pragma: no cover
    from .api import serve

    serve(settings)
    return 0


def cmd_export(settings, args) -> int:
    from .exports import export_review, verify_bundle

    st = _store(settings)
    out = export_review(settings, st)
    problems = verify_bundle(out["zip"])
    print(f"review folder: {out['dir']}\nzip: {out['zip']}\nexport_hash: {out['export_hash']}\n"
          f"manifest verification: {'OK' if not problems else problems}")
    return 0 if not problems else 2


def cmd_verify_bundle(settings, args) -> int:
    from pathlib import Path

    from .exports import verify_bundle

    problems = verify_bundle(Path(args.zip))
    print("OK" if not problems else "\n".join(problems))
    return 0 if not problems else 2


def cmd_status(settings, args) -> int:
    from .health import read_heartbeat_file
    from .normalize import now_utc
    from .scheduler import next_watchers
    from .views import Views

    st = _store(settings)
    now = now_utc()
    v = Views(st, settings.event_defs())
    q, warnings = v.data_quality(now)
    nxt = v.next_event(now, 3)
    _print({
        "now_utc": now, "data_quality": q, "warnings": warnings, "daemon_heartbeat_file": read_heartbeat_file(settings),
        "last_run": st.last_run(), "events": len(st.all_events()),
        "next_event": {k: nxt[k] for k in ("event_id", "release_time_et", "importance", "status")} if nxt else None,
        "next_release_watchers": next_watchers(st, st.catalog, now, 10),
        "source_health": st.table("source_health", "source"),
    })
    return 0


def cmd_watchdog_status(settings, args) -> int:
    from .health import WATCHDOG_LABEL, launchd_state

    path = settings.health_dir / "watchdog_state.json"
    state = json.loads(path.read_text()) if path.exists() else None
    running, detail = launchd_state(WATCHDOG_LABEL)
    log = settings.logs_dir / "watchdog.jsonl"
    tail = log.read_text().splitlines()[-5:] if log.exists() else []
    _print({"launchd": {"running": running, "detail": detail}, "state": state,
            "recent_log": [json.loads(x) for x in tail]})
    return 0


def cmd_alert_test(settings, args) -> int:
    from .alerts import TEST_MESSAGE, AlertError, IMessageSender

    s = IMessageSender(settings)
    try:
        s.send(TEST_MESSAGE)
    except AlertError as e:
        print(f"alert-test FAILED: {e}")
        return 2
    print("alert-test sent (check your phone). No market data was modified.")
    return 0


def cmd_doctor(settings, args) -> int:
    import importlib
    import platform
    import shutil
    from zoneinfo import ZoneInfo

    from .health import MAIN_LABEL, WATCHDOG_LABEL, launchd_state, read_heartbeat_file
    from .normalize import now_utc, parse_iso

    results: list[tuple[str, bool, str, bool]] = []

    def add(name: str, ok: bool, detail: str, optional: bool = False) -> None:
        results.append((name, ok, detail, optional))

    add("python", sys.version_info >= (3, 12), sys.version.split()[0])
    for mod in ("httpx", "pydantic", "icalendar", "bs4", "lxml", "yaml", "fastapi", "uvicorn"):
        try:
            importlib.import_module(mod)
            add(f"import {mod}", True, "ok")
        except ImportError as e:
            add(f"import {mod}", False, str(e))
    try:
        st = _store(settings)
        st.heartbeat("doctor_probe", 0, {}, now=now_utc())
        add("db writable", True, f"{settings.db_path} journal_mode={st.journal_mode()}")
    except Exception as e:
        st = None
        add("db writable", False, f"{type(e).__name__}: {e}")
    et = ZoneInfo("America/New_York")
    jan = datetime(2026, 1, 15, 12, tzinfo=timezone.utc).astimezone(et).utcoffset()
    jul = datetime(2026, 7, 15, 12, tzinfo=timezone.utc).astimezone(et).utcoffset()
    add("timezone America/New_York", jan == timedelta(hours=-5) and jul == timedelta(hours=-4),
        f"winter UTC{jan.total_seconds() / 3600:+.0f}, summer UTC{jul.total_seconds() / 3600:+.0f}; "
        f"system local tz {datetime.now().astimezone().tzname()}")
    ua = settings.user_agent
    add("User-Agent has contact", "@" in ua or "contact:" in ua.lower(),
        "set ECON_CAL_USER_AGENT in .env (BLS blocks anonymous bots)" if "@" not in ua else "configured")
    for k in ("BLS_API_KEY", "BEA_API_KEY", "CENSUS_API_KEY", "ECON_CAL_IMESSAGE_TO"):
        add(f"{k} set", bool(settings.get(k)), "present" if settings.get(k) else "not set (optional)" if
            k != "ECON_CAL_IMESSAGE_TO" else "not set: watchdog cannot alert", optional=True)
    hb = read_heartbeat_file(settings)
    if hb:
        age = (now_utc() - parse_iso(hb["timestamp_utc"])).total_seconds()
        add("daemon heartbeat", age < 180, f"age {age:.0f}s pid {hb.get('pid')} scheduler_ok={hb.get('scheduler_ok')}")
    else:
        add("daemon heartbeat", False, "no heartbeat file (daemon not running?)")
    state = settings.health_dir / "scheduler_state.json"
    add("scheduler state", state.exists(), str(state) if state.exists() else "missing (daemon never ran)")
    for label in (MAIN_LABEL, WATCHDOG_LABEL):
        running, detail = launchd_state(label)
        add(f"launchd {label}", bool(running), detail, optional=running is None)
    if st is not None:
        for h in st.table("source_health", "source"):
            add(f"source {h['source']}", h["consecutive_failures"] == 0 and h["schedule_state"] != "STALE",
                f"last success {h['last_success_at']}; state {h['schedule_state']}; failures "
                f"{h['consecutive_failures']}; {h['last_error'] or ''}"[:200])
        stale = [e["event_id"] for e in st.all_events() if e["schedule_verification"] != "OK"
                 and parse_iso(e["release_time_utc"]) > now_utc()]
        add("stale events", not stale, f"{len(stale)} stale/missing future events {stale[:5]}")
        pf = st.recent_failures("parser_failures", now_utc() - timedelta(days=1))
        add("parser failures (24h)", pf == 0, str(pf))
    if not args.offline:
        from .sources.base import FetchError, SourceClient

        st2 = st or _store(settings)
        for src, url in (("bls", settings.sources["sources"]["bls"]["schedule"]["ics"]),
                         ("bea", settings.sources["sources"]["bea"]["schedule"]["current_year"]),
                         ("census", settings.sources["sources"]["census"]["schedule"]["listview"].format(
                             year=datetime.now().year)),
                         ("fed", settings.sources["sources"]["fed"]["schedule"]["fomc_calendar"])):
            c = SourceClient(settings, st2, src)
            try:
                fr = c.fetch(url, purpose="doctor_connectivity", max_retries=0, snapshot=False)
                add(f"connectivity {src}", True, f"HTTP {fr.status} {len(fr.content)} bytes")
            except FetchError as e:
                add(f"connectivity {src}", False, str(e))
            finally:
                c.close()
    disk = shutil.disk_usage(settings.data_dir)
    add("disk free", disk.free / 1e9 > 5, f"{disk.free / 1e9:.1f} GB")
    add("platform", True, platform.platform())
    width = max(len(r[0]) for r in results)
    for name, ok, detail, optional in results:
        print(f"{'OK  ' if ok else 'WARN' if optional else 'FAIL'}  {name.ljust(width)}  {detail}")
    return 0 if all(ok or optional for _, ok, _, optional in results) else 1


def cmd_smoke(settings, args) -> int:
    """LIVE smoke test: one request per official schedule source. Not part of unit tests."""
    import tempfile
    from pathlib import Path

    import shutil

    from .collector import Collector, make_catalog
    from .config import load_settings as ls
    from .db import open_store

    with tempfile.TemporaryDirectory() as tmp:
        shutil.copytree(settings.home / "config", Path(tmp) / "config")
        s = ls(tmp)
        s.env = settings.env
        s.ensure_dirs()
        st = open_store(s.db_path, make_catalog(s))
        col = Collector(s, st)
        out = col.sync(kind="smoke", past_days=7, future_days=30)
        col.close()
        summary = {k: {"complete": v.get("complete"), "observations": v.get("observations")}
                   for k, v in out["sources"].items()}
        _print({"live_smoke_test": summary, "errors": out["errors"][:20]})
        return 0 if all(v["complete"] and v["observations"] for v in summary.values()) else 2


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="econ-calendar", description=__doc__)
    p.add_argument("--home", help="project directory (default: package root or $ECON_CAL_HOME)")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init-db")
    sp = sub.add_parser("sync")
    sp.add_argument("--source", choices=["bls", "bea", "census", "fed"])
    sp.add_argument("--past-days", type=int, default=30)
    sp.add_argument("--future-days", type=int, default=90)
    sp.add_argument("--backfill", action="store_true", help="also try to capture actuals for past events")
    sub.add_parser("verify")
    bp = sub.add_parser("backfill")
    bp.add_argument("--past-days", type=int, default=30)
    dp = sub.add_parser("daemon")
    dp.add_argument("--no-api", action="store_true")
    sub.add_parser("api")
    sub.add_parser("export-review")
    vb = sub.add_parser("verify-bundle")
    vb.add_argument("zip")
    dr = sub.add_parser("doctor")
    dr.add_argument("--offline", action="store_true", help="skip the source connectivity requests")
    sub.add_parser("status")
    sub.add_parser("watchdog-status")
    sub.add_parser("alert-test")
    sub.add_parser("smoke-test", help="LIVE: hit each official schedule once (separate from unit tests)")
    args = p.parse_args(argv)
    settings = load_settings(args.home)
    handlers = {"init-db": cmd_init_db, "sync": cmd_sync, "verify": cmd_verify, "backfill": cmd_backfill,
                "daemon": cmd_daemon, "api": cmd_api, "export-review": cmd_export, "verify-bundle": cmd_verify_bundle,
                "doctor": cmd_doctor, "status": cmd_status, "watchdog-status": cmd_watchdog_status,
                "alert-test": cmd_alert_test, "smoke-test": cmd_smoke}
    return handlers[args.cmd](settings, args)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
