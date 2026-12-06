# Economic Calendar Service

A local, boring, inspectable service that collects the scheduled U.S. macro calendar and official
release values **only from primary government sources** (BLS, BEA, Census Bureau, Federal Reserve),
stores them in SQLite with a permanent audit trail, serves them on `127.0.0.1:8765`, and writes a daily
review bundle for independent checking.

**Data collection only.** No brokerage connection, no orders, no trading logic, no Claude calls. It
never invents consensus: `forecast` is `null` unless a verified provider is configured (none is).

## Layout

```
config/events.yaml     event catalogue: names, importance, title matching, parser trust level
config/sources.yaml    official URLs, throttling, retry policy, BLS API budget
config/watchdog.yaml   watchdog thresholds
src/econ_calendar/     code (sources/ = schedule adapters, parsers/ = release parsers)
tests/fixtures/        real official pages captured 2026-11-30 / 2026-12-06 (+ clearly labelled synthetic/ files)
launchd/               LaunchAgent templates (paths filled in by scripts/install_launchd.sh)
data/                  SQLite DB, raw snapshots, health files, exports (git-ignored)
logs/                  app.log, events.jsonl, watchdog.jsonl, launchd stdout/stderr (git-ignored)
```

## Install on the Mac Studio

```bash
cd ~ && git clone <repo-url> economic-calendar-service && cd economic-calendar-service
python3.12 -m venv .venv            # or: uv venv -p 3.12 .venv
.venv/bin/pip install -e '.[dev]'
cp .env.example .env && open -e .env # fill in locally, never commit
.venv/bin/pytest                     # unit tests (no network)
.venv/bin/econ-calendar init-db
.venv/bin/econ-calendar doctor
.venv/bin/econ-calendar sync --backfill   # first live collection (-30 / +90 days)
.venv/bin/econ-calendar export-review
scripts/install_launchd.sh           # main daemon + independent watchdog, no sudo
```

`.env` values (all local, all optional except the first two for full function):

| key | why |
|---|---|
| `ECON_CAL_USER_AGENT` | BLS blocks anonymous bots. Use e.g. `economic-calendar-service/0.1 (contact: you@example.com)`. |
| `ECON_CAL_IMESSAGE_TO` | phone number / Apple ID the watchdog messages. Never logged. |
| `BLS_API_KEY` | free BLS registration key: raises the API budget from 20 to 450 requests/day and returns BLS's own % changes. |
| `BEA_API_KEY`, `CENSUS_API_KEY` | reserved for future structured parsers; current parsers read official pages/feeds. |

For iMessage: sign the Mac into Messages, then run `.venv/bin/econ-calendar alert-test` and approve the
macOS Automation prompt (… → Messages). macOS ties that grant to the process that asked, so a grant
given to Terminal may not cover the watchdog LaunchAgent. This must be confirmed on the Mac by a
simulated outage (acceptance step), not assumed.

## Commands

```
econ-calendar init-db | sync [--source bls|bea|census|fed] [--backfill] | verify | backfill
econ-calendar daemon | api | export-review | verify-bundle <zip>
econ-calendar doctor [--offline] | status | watchdog-status | alert-test
econ-calendar smoke-test        # LIVE check of each official schedule, separate from unit tests
scripts/status.sh  scripts/install_launchd.sh  scripts/uninstall_launchd.sh
```

Stop / start / restart:

```
launchctl bootout   gui/$(id -u)/com.guidingstar.economic-calendar           # stop
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.guidingstar.economic-calendar.plist   # start
launchctl kickstart -k gui/$(id -u)/com.guidingstar.economic-calendar        # restart
```
(same for `com.guidingstar.economic-calendar.watchdog`; `scripts/install_launchd.sh` reinstalls both.)

## API (read-only, localhost)

`/health`, `/calendar/today`, `/calendar/tomorrow`, `/calendar/week`, `/calendar/high-impact`,
`/calendar/next`, `/calendar/events/{event_id}`, `/calendar/released-today`, `/calendar/claude-context`.
Rows are Benzinga-like (`event, date, time, timezone, importance, actual, forecast, previous, revised,
unit, status, source, source_quality, source_url`) and multi-measure releases (CPI, PCE, GDP, FOMC)
expand into one row per measure. The full record with provenance and history is at
`/calendar/events/{event_id}`.

## Event identity

`AGENCY:EVENT_KEY:PERIOD[:ESTIMATE]`, e.g. `BLS:CPI:2026-11`, `BEA:GDP:2026-Q3:SECOND`,
`FED:FOMC_DECISION:2026-12-09`, `FED:FOMC_MINUTES:2026-10-28` (period = meeting end date),
`CENSUS:RETAIL_SALES:2026-11`. Beige Book and G.17 use the **release month** as period
(the Fed calendar does not state a reference period). A reschedule updates the same id and the old
time stays in `event_history`. The joint trade release is one BEA-owned event observed by both BEA and
Census; if they disagree it becomes `SOURCE_CONFLICT` and the time is not changed automatically.

## Sources and parsers

| family | schedule source | actual source | status |
|---|---|---|---|
| CPI | BLS ICS + per-release schedule page | BLS API v2 (index levels; BLS % changes when keyed) | armed (real API fixture; YoY omitted when the year-ago month was never published) |
| Employment Situation, PPI, JOLTS | BLS ICS + schedule page | BLS API v2 | armed (real API fixtures checked against BLS's release text) |
| ECI, Productivity (P/R), Import/Export prices | BLS ICS + schedule page | — | schedule only |
| PCE (Personal Income and Outlays) | BEA schedule page | BEA release page highlight table | armed (real fixture) |
| GDP second / third estimate | BEA schedule page | BEA release page table | armed (real fixture of second estimate) |
| GDP advance | BEA schedule page | BEA release page table | fails closed until an advance-release fixture exists |
| Retail sales, housing starts, new home sales, durable goods, construction, factory orders, business inventories | Census list view (year URL built dynamically) | Census Briefing Room RSS (official XML) | armed (real fixtures) |
| International trade, Advance indicators | BEA + Census | — | schedule only |
| FOMC decision | FOMC calendar + Board monthly calendar | statement press release | armed (real fixtures, hold and hike) |
| FOMC minutes | same | minutes page exists for the meeting | armed (no numeric actual) |
| SEP, press conference, Beige Book, G.17 | same | — | schedule only |

BLS's ICS feed gives date and time but no reference period, so the period comes from the matching
row (same release date) of BLS's per-release schedule page; those pages also supply next year's dates
before the ICS has them. A date or time the two disagree on is reported and not stored.

Parser trust is set per event in `config/events.yaml` (`validated: real_fixture | synthetic_fixture |
none`). Only `real_fixture` parsers are polled. Backfill of older Census releases is not possible from
the RSS feeds (they only carry the latest release); those events say so in `notes_json`.

## Polling policy

Weekly full sync Sunday 18:00 ET; schedule verification 06:00 / 07:30 / 12:00 ET on market days; review
export 16:15 ET daily. Importance 4–5: verify at T-60, T-15, T-2 (→ `EVENT_PENDING`), release polling
from T=0 at 2 s (0–30 s), 5 s (30–120 s), 30 s (2–10 min), then 5 min until captured or 4 h. Importance 3:
verify at T-15, poll 10 s / 60 s / 5 min. Polling stops as soon as the value is captured and validated.
Per-host throttling (≥2 s), exponential backoff with jitter, `Retry-After`, no retries on 403. The BLS API
is capped by a daily budget. Outside event windows the daemon makes no external requests. The
watchdog never contacts an official site.

## Fail-closed rules

Source down or layout changed → known events kept, future ones marked `STALE`, failure recorded in
`parser_failures` / `source_fetches`. Release page present but unparseable → `actual = null`,
`RELEASE_PUBLISHED_PARSE_FAILED`. Not there at release time → `RELEASE_DELAYED_OR_UNAVAILABLE`.
Two official sources disagree → `SOURCE_CONFLICT`, both kept. Only `PRIMARY_*` confidence can set a
value. HTTP `Date` headers are compared to the local clock; >30 s skew logs a P0 `health_error`.

## Watchdog

Separate LaunchAgent (`python -m econ_calendar.watchdog`), checks every 90 s: process, `/health`
(3 consecutive failures), daemon heartbeat (file + DB, >3 min), scheduler tick (>3 min), DB read/write,
WAL/checkpoint, collector staleness, release-poll progress, disk (warn <5 GB, critical <2 GB), launchd
state, parser failures since the last successful sync, fetch failure counts. A critical state is
confirmed only after 2 consecutive checks and never in the first 4 minutes after the watchdog starts.
Then: one controlled `launchctl kickstart -k`, wait 45 s, re-check → `RECOVERED_AUTOMATICALLY` (no
message) or `DOWN` (one iMessage). The re-check decides, so a kickstart that is slow to return but
leaves a healthy daemon counts as recovered. When the critical failure clears, its incident closes with
one `RECOVERED` even if lesser errors remain; those alert separately only if they last 30 min. Same failure mode is never re-sent; a new mode is sent at most every 15 min; one
`RECOVERED` message closes the incident (same incident id). Restart backoff 5/15/60 min.
Log: `logs/watchdog.jsonl`.

## Review bundle

`data/exports/review_YYYY-MM-DD/` (README.md, events.csv/jsonl, event_history.csv, source_fetches.csv,
source_health.json, parser_failures.jsonl, upcoming_14_days.json, claude_context_sample.json,
manifest.json) and `data/exports/economic_calendar_review_YYYY-MM-DD.zip`. `econ-calendar
verify-bundle <zip>` re-checks every hash. The date is the America/New_York date of the export.
