import json
import zipfile
from datetime import datetime, timezone

from econ_calendar.collector import Collector
from econ_calendar.exports import FILES, export_review, verify_bundle
from tests.helpers import full_fixture_transport, no_sleep

NOW = datetime(2026, 11, 30, 4, 0, tzinfo=timezone.utc)


def build(settings, store):
    t = full_fixture_transport()
    t.add("https://www.census.gov/economic-indicators/retail_sales.xml", "census/rss_retail_sales.xml")
    c = Collector(settings, store, transport=t, sleep=no_sleep, now_fn=lambda: NOW)
    c.sync(now=NOW)
    c.backfill(now=NOW)
    return export_review(settings, store, now=NOW)


def test_bundle_contents_and_manifest(settings, store):
    out = build(settings, store)
    assert out["zip"].name == "economic_calendar_review_2026-11-29.zip"   # 23:00 ET on Nov 29
    with zipfile.ZipFile(out["zip"]) as z:
        names = {n.split("/", 1)[1] for n in z.namelist()}
    assert names == set(FILES)
    assert verify_bundle(out["zip"]) == []
    m = out["manifest"]
    assert m["db_sha256"] and len(m["export_hash"]) == 64 and m["schema_version"] >= 1
    assert set(m["files"]) == set(FILES) - {"manifest.json"}
    readme = (out["dir"] / "README.md").read_text()
    for needle in ("Events stored", "Releases captured", "Parser failures", "Unresolved source conflicts",
                   "Next 10 high-impact", "No forecast values exist", "git commit", "Python", "schema version",
                   "DB hash", "export hash", "Implemented but NOT armed"):
        assert needle in readme, needle
    rows = [json.loads(x) for x in (out["dir"] / "events.jsonl").read_text().splitlines()]
    assert rows and all(r["source_url"] and r["parser_version"] for r in rows)
    up = json.loads((out["dir"] / "upcoming_14_days.json").read_text())
    assert up and all(r["forecast"] is None for r in up)
    ctx = json.loads((out["dir"] / "claude_context_sample.json").read_text())
    assert ctx["market_timezone"] == "America/New_York"


def test_tampering_detected(settings, store, tmp_path):
    out = build(settings, store)
    bad = tmp_path / "bad.zip"
    with zipfile.ZipFile(out["zip"]) as src, zipfile.ZipFile(bad, "w") as dst:
        for n in src.namelist():
            data = src.read(n)
            if n.endswith("events.csv"):
                data += b"forged,row\n"
            dst.writestr(n, data)
    assert verify_bundle(bad) == ["hash mismatch: events.csv"]


def test_parser_errors_visible_in_review(settings, store):
    out = build(settings, store)
    failures = (out["dir"] / "parser_failures.jsonl").read_text()
    # real BLS ICS: JOLTS on 2026-11-03 predates the schedule page's first row,
    # so its reference period is unknown and it is reported, not stored
    assert "no reference period stated for 'Job Openings and Labor Turnover Survey' on 2026-11-03" in failures
