"""Daily review bundle for independent (ChatGPT) review.

data/exports/review_YYYY-MM-DD/ + data/exports/economic_calendar_review_YYYY-MM-DD.zip
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import platform
import shutil
import sqlite3
import subprocess
import sys
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from . import PARSER_VERSION, __version__
from .config import Settings
from .db import SCHEMA_VERSION, Store, sha256_file
from .logging_setup import jlog
from .normalize import EventCatalog, iso_utc, now_utc, parse_iso, utc_to_et
from .views import Views, compact_rows, full_record

FILES = ["README.md", "events.csv", "events.jsonl", "event_history.csv", "source_fetches.csv", "source_health.json",
         "parser_failures.jsonl", "upcoming_14_days.json", "claude_context_sample.json", "manifest.json"]
EVENT_COLUMNS = ["event_id", "event_key", "event_name", "agency", "period", "release_type", "release_time_et",
                 "release_time_utc", "time_verified", "importance", "status", "schedule_verification", "actual",
                 "forecast", "previous", "revised_previous", "unit", "surprise_absolute", "surprise_pct",
                 "source_confidence", "source_url", "source_title", "source_event_id", "schedule_sources",
                 "release_source_url", "release_source_confidence", "release_source_hash", "release_snapshot_path",
                 "release_captured_at", "document_url", "first_seen_at", "last_checked_at", "last_changed_at",
                 "parser_version", "raw_snapshot_path", "notes_json"]


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _csv(rows: list[dict[str, Any]], columns: list[str] | None = None) -> bytes:
    buf = io.StringIO()
    cols = columns or (list(rows[0].keys()) if rows else [])
    w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore", lineterminator="\n")
    w.writeheader()
    for r in rows:
        w.writerow(r)
    return buf.getvalue().encode()


def _jsonl(rows: list[dict[str, Any]]) -> bytes:
    return "".join(json.dumps(r, sort_keys=True, default=str) + "\n" for r in rows).encode()


def _git_commit(home: Path) -> str:
    try:
        r = subprocess.run(["git", "-C", str(home), "rev-parse", "HEAD"], capture_output=True, text=True, timeout=10)
        dirty = subprocess.run(["git", "-C", str(home), "status", "--porcelain", "--untracked-files=no"],
                               capture_output=True, text=True, timeout=10).stdout.strip()
        return r.stdout.strip() + ("-dirty" if dirty else "") if r.returncode == 0 else "unknown"
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"


def _db_snapshot_hash(store: Store, tmp_dir: Path) -> str:
    """Hash a consistent backup copy (the live file changes under WAL)."""
    tmp = tmp_dir / ".db_snapshot.sqlite3"
    dst = sqlite3.connect(tmp)
    with store._lock:
        store.conn.backup(dst)
    dst.close()
    h = sha256_file(tmp)
    tmp.unlink()
    return h


def export_review(settings: Settings, store: Store, now: datetime | None = None,
                  catalog: EventCatalog | None = None) -> dict[str, Any]:
    now = now or now_utc()
    started = now_utc()
    catalog = catalog or store.catalog or EventCatalog(settings.event_defs())
    day = utc_to_et(now).date().isoformat()
    out_dir = settings.exports_dir / f"review_{day}"
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True)
    views = Views(store, settings.event_defs())

    events = store.all_events()
    history = store.history()
    fetches = store.table("source_fetches", "fetch_id")
    failures = store.table("parser_failures", "failure_id")
    conflicts = store.table("source_conflicts", "conflict_id")
    unmapped = store.table("unmapped_titles", "source, title")
    health = store.table("source_health", "source")
    runs = store.table("collector_runs", "run_id")
    since = now - timedelta(hours=24)
    since_s = iso_utc(since)

    upcoming = [e for e in events if now <= parse_iso(e["release_time_utc"]) < now + timedelta(days=14)]
    stale = [e for e in events if e["schedule_verification"] != "OK" and parse_iso(e["release_time_utc"]) >= now]
    unresolved = [c for c in conflicts if not c["resolved"]]
    added = [e for e in events if e["first_seen_at"] >= since_s]
    resched = sorted({h["event_id"] for h in history if h["field_name"] == "release_time_utc"
                      and h["observed_at"] >= since_s and h["old_value"] is not None})
    changed = sorted({h["event_id"] for h in history if h["observed_at"] >= since_s and h["field_name"] != "__created__"})
    captured = [e for e in events if e["status"] == "RELEASE_CAPTURED"]
    fetch_fail = [f for f in fetches if not f["success"]]
    forecasts = [e for e in events if e["forecast"] is not None]
    high = [e for e in events if parse_iso(e["release_time_utc"]) >= now and e["importance"] >= 4][:10]

    support: dict[str, list[str]] = {"supported": [], "implemented_unvalidated": [], "unsupported": []}
    for key, d in settings.event_defs().items():
        support[catalog.parser_status(key)].append(f"{d['name']} ({key})")

    files: dict[str, bytes] = {}
    files["events.csv"] = _csv(events, EVENT_COLUMNS)
    files["events.jsonl"] = _jsonl([full_record(e) for e in events])
    files["event_history.csv"] = _csv(history, ["history_id", "event_id", "observed_at", "field_name", "old_value",
                                                "new_value", "source_url", "source_hash", "parser_version"])
    files["source_fetches.csv"] = _csv(fetches, ["fetch_id", "source", "purpose", "event_id", "url", "started_at",
                                                 "finished_at", "http_status", "success", "content_hash",
                                                 "content_length", "http_date", "error", "snapshot_path"])
    files["source_health.json"] = json.dumps({
        "generated_at": iso_utc(now), "sources": health, "unmapped_source_titles": unmapped,
        "unresolved_conflicts": unresolved, "collector_runs_last_24h": [r for r in runs if r["started_at"] >= since_s],
        "fetches_by_source": {s: {"ok": sum(1 for f in fetches if f["source"] == s and f["success"]),
                                  "failed": sum(1 for f in fetches if f["source"] == s and not f["success"])}
                              for s in sorted({f["source"] for f in fetches})},
    }, indent=1, sort_keys=True, default=str).encode()
    files["parser_failures.jsonl"] = _jsonl(failures)
    files["upcoming_14_days.json"] = json.dumps(
        [r for e in upcoming for r in compact_rows(e, settings.event_defs())], indent=1, sort_keys=True).encode()
    files["claude_context_sample.json"] = json.dumps(views.claude_context(now), indent=1, sort_keys=True).encode()

    db_hash = _db_snapshot_hash(store, out_dir)
    commit = _git_commit(settings.home)

    def fmt_ev(e: dict[str, Any]) -> str:
        t = utc_to_et(parse_iso(e["release_time_utc"])).strftime("%a %Y-%m-%d %H:%M ET")
        flag = "" if e["time_verified"] else " (time not yet confirmed by agency calendar)"
        return f"| {t}{flag} | {e['event_id']} | {e['importance']} | {e['status']} |"

    readme = [
        f"# Economic calendar review bundle — {day}", "",
        "Official U.S. sources only (BLS, BEA, Census, Federal Reserve). Data collection only; no trading.", "",
        "## Run", "",
        f"- Export started: {iso_utc(started)}  (reference time {iso_utc(now)})",
        f"- Last collector run: {runs[-1]['started_at'] if runs else 'none'} -> {runs[-1]['finished_at'] if runs else ''} "
        f"(success={runs[-1]['success'] if runs else None})",
        f"- Sources configured: 4 (bls, bea, census, fed); sources with a successful fetch: "
        f"{sum(1 for h in health if h['last_success_at'])}",
        f"- Events stored: {len(events)} (upcoming 14 days: {len(upcoming)})",
        f"- Events added in last 24h: {len(added)}",
        f"- Events changed in last 24h: {len(changed)}; rescheduled: {len(resched)} {resched[:20]}",
        f"- Releases captured (all time): {len(captured)}",
        f"- Parser failures (all time): {len(failures)}; source fetch failures: {len(fetch_fail)}",
        f"- Stale / missing-from-source future events: {len(stale)}",
        f"- Unresolved source conflicts: {len(unresolved)}", "",
        "## Source health", "",
        "| source | last success | consecutive failures | schedule state | last error |", "|---|---|---|---|---|",
        *[f"| {h['source']} | {h['last_success_at']} | {h['consecutive_failures']} | {h['schedule_state']} | "
          f"{(h['last_error'] or '')[:120]} |" for h in health],
        "", "## Next 10 high-impact events (importance >= 4)", "", "| time | event_id | importance | status |",
        "|---|---|---|---|", *[fmt_ev(e) for e in high], "",
        "## Forecasts", "",
        (f"{len(forecasts)} events have a forecast value; sources: {sorted({e['forecast_source'] for e in forecasts})}"
         if forecasts else "No forecast values exist. No verified consensus provider is configured; `forecast` is "
                           "null everywhere and no surprise is calculated."), "",
        "## Actual-value parser coverage", "",
        "- Supported (validated against a real official capture): " + ", ".join(support["supported"]),
        "- Implemented but NOT armed (only synthetic fixtures so far): " + ", ".join(support["implemented_unvalidated"]),
        "- Unsupported (schedule only, actual stays null): " + ", ".join(support["unsupported"]), "",
        "## Unmapped official titles (seen on schedules, intentionally not tracked)", "",
        *[f"- {u['source']}: {u['title']}" for u in unmapped[:80]], "",
        "## Build", "",
        f"- git commit: {commit}", f"- package version: {__version__}; parser version: {PARSER_VERSION}",
        f"- Python: {sys.version.split()[0]} on {platform.platform()}", f"- schema version: {SCHEMA_VERSION}",
        f"- DB hash (sha256 of consistent backup): {db_hash}", "- export hash: see manifest.json `export_hash`", "",
        "## How to verify", "",
        "Every event row carries `source_url`, `source_confidence`, `parser_version` and (for actuals)",
        "`release_source_url` + `release_source_hash`. `source_fetches.csv` lists every HTTP request with its",
        "SHA-256; raw snapshots stay on the Mac under `data/raw/` at the listed `snapshot_path`.",
    ]
    files["README.md"] = "\n".join(readme).encode()

    hashes = {name: _sha(data) for name, data in files.items()}
    export_hash = _sha("".join(f"{k}:{hashes[k]}\n" for k in sorted(hashes)).encode())
    manifest = {
        "bundle": f"economic_calendar_review_{day}", "generated_at": iso_utc(now_utc()), "reference_time": iso_utc(now),
        "git_commit": commit, "package_version": __version__, "parser_version": PARSER_VERSION,
        "schema_version": SCHEMA_VERSION, "python": sys.version.split()[0], "platform": platform.platform(),
        "db_path": str(settings.db_path.relative_to(settings.home)), "db_sha256": db_hash,
        "files": {k: {"sha256": v, "bytes": len(files[k])} for k, v in sorted(hashes.items())},
        "export_hash": export_hash, "export_hash_method": "sha256 over sorted 'name:sha256\\n' lines of files",
        "counts": {"events": len(events), "history": len(history), "fetches": len(fetches),
                   "parser_failures": len(failures), "captured": len(captured), "unresolved_conflicts": len(unresolved)},
        "provenance": {"sources": ["https://www.bls.gov", "https://api.bls.gov", "https://www.bea.gov",
                                   "https://www.census.gov", "https://www.federalreserve.gov"],
                       "allowed_confidence": ["PRIMARY_STRUCTURED", "PRIMARY_OFFICIAL_PAGE", "PRIMARY_OFFICIAL_PDF"],
                       "forecast_provider": None},
    }
    files["manifest.json"] = json.dumps(manifest, indent=1, sort_keys=True).encode()
    for name, data in files.items():
        (out_dir / name).write_bytes(data)

    zip_path = settings.exports_dir / f"economic_calendar_review_{day}.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as z:
        for name in FILES:
            z.write(out_dir / name, arcname=f"review_{day}/{name}")
    jlog("export_created", path=str(zip_path), export_hash=export_hash, events=len(events))
    return {"dir": out_dir, "zip": zip_path, "export_hash": export_hash, "manifest": manifest}


def verify_bundle(zip_path: Path) -> list[str]:
    """Re-hash every file in a bundle against its manifest. Returns problems (empty = OK)."""
    problems: list[str] = []
    with zipfile.ZipFile(zip_path) as z:
        names = z.namelist()
        prefix = names[0].split("/")[0]
        manifest = json.loads(z.read(f"{prefix}/manifest.json"))
        for name, meta in manifest["files"].items():
            data = z.read(f"{prefix}/{name}")
            if _sha(data) != meta["sha256"]:
                problems.append(f"hash mismatch: {name}")
        recomputed = _sha("".join(f"{k}:{manifest['files'][k]['sha256']}\n" for k in sorted(manifest["files"])).encode())
        if recomputed != manifest["export_hash"]:
            problems.append("export_hash mismatch")
        missing = [f for f in FILES if f"{prefix}/{f}" not in names]
        problems += [f"missing: {m}" for m in missing]
    return problems
