# CP8 handoff: Official U.S. Economic Calendar Service

Status as of 2026-12-06, about 4:00 PM ET. Work stops here for Savio's review.

## Where it is

| item | value |
|---|---|
| Mac Studio path | `~/economic-calendar-service` (Python 3.12, `.venv`) |
| Repository | `savio2928/economic-calendar-service` (private), branch `main` |
| Code commit | `a578613` (this handoff doc is committed on top of it) |
| API | `http://127.0.0.1:8765` (read-only, localhost only) |
| Database | `~/economic-calendar-service/data/economic_calendar.sqlite3` (WAL, append-only history) |
| Logs | `logs/app.log`, `logs/events.jsonl`, `logs/watchdog.jsonl`, launchd stdout/stderr in `logs/` |
| Review bundle | `data/exports/economic_calendar_review_2026-12-06.zip` (`verify-bundle`: OK) |
| Background services | `com.guidingstar.economic-calendar` and `com.guidingstar.economic-calendar.watchdog` (LaunchAgents, no sudo) |
| Tests | 165 unit tests, no network; passed on both the cloud build and the Mac |

## Everyday commands

```
.venv/bin/econ-calendar status            # health, events, next watchers
.venv/bin/econ-calendar watchdog-status
.venv/bin/econ-calendar export-review     # daily at 16:15 ET automatically
.venv/bin/econ-calendar verify-bundle <zip>
scripts/status.sh
launchctl kickstart -k gui/$(id -u)/com.guidingstar.economic-calendar   # restart
```

## What collects what

| release | schedule | actual value |
|---|---|---|
| CPI | BLS ICS + BLS schedule page | **armed** (BLS API) |
| Employment Situation, PPI, JOLTS | BLS ICS + BLS schedule page | **armed** (BLS API; checked against BLS's own release text) |
| ECI, Productivity (P/R), Import/Export prices | BLS | schedule only |
| Personal Income & Outlays (PCE), GDP second/third | BEA | **armed** |
| GDP advance | BEA | fails closed until a real advance release has been checked |
| Retail sales, housing starts, new home sales, durable goods, construction, factory orders, business inventories | Census | **armed** (official RSS) |
| International trade, advance indicators | BEA + Census | schedule only |
| FOMC decision, FOMC minutes | Fed | **armed** |
| SEP, press conference, Beige Book, G.17 industrial production | Fed | schedule only |

`forecast` is always `null` because no verified consensus provider is configured.

## Verified on the Mac (2026-12-06)

- **Live collection:** all four agencies complete, 59 events, data quality GOOD. The only errors are 2027 dates that Census and the Fed haven't published yet.
- **Backfilled actuals match the agencies' own numbers:** CPI Oct 0.4 %, payrolls Nov −6K (Oct revised 144K), PPI Oct 0.3 %, JOLTS Oct 7,739K, plus GDP Q3 second estimate, PIO Oct, the Census releases and the October FOMC minutes.
- **iMessage:** `alert-test` delivered on the first try, sent by the watchdog LaunchAgent itself.
- **Watchdog drill 1, frozen daemon:** the watchdog confirmed the problem on its second check, ran one `kickstart -k` and recovered automatically. No text was sent.
- **Watchdog drill 2, real outage:** exactly one DOWN text, repeat alerts suppressed, then exactly one RECOVERED text with the same incident id. The restart was skipped because of the 5-minute backoff, as designed.
- **Quiet time:** no requests to official sites outside scheduled jobs, including across three restarts. Logs kept growing.
- **Watched next:** FOMC decision Dec 9 at 14:00, CPI Dec 10 at 08:30, PPI Dec 15 at 08:30, retail sales Dec 16 at 08:30, JOLTS Jan 5, jobs report Jan 8.

## Fixed during acceptance

1. BLS's real ICS feed has no reference periods, so periods now come from BLS's per-release schedule pages. Title matching is exact, so "Employment Situation of Veterans" no longer counts as the jobs report.
2. A false DOWN text at install time. The watchdog now has a 4-minute start-up grace, needs 2 consecutive critical checks before acting, lets the health re-check decide after a slow `kickstart`, and closes a critical incident with RECOVERED even while lesser errors remain.
3. The PPI core series is corrected to `WPSFD49116`, which matches BLS's published 0.5 %.
4. CPI year-over-year against October 2025, a month BLS never published, is now left out and noted instead of failing the release.
5. Duplicate Productivity rows left by an older build are marked SUPERSEDED. They're kept for audit and hidden from listings and scheduling.

## Known limitations

- There's no consensus forecast source.
- Census RSS feeds carry only the latest release, so older Census actuals can't be backfilled.
- The GDP advance parser is unproven until a real advance release appears (late January).
- Lower-priority releases are schedule-only.
- The BLS API budget is 450 requests a day with the key. Polling stops when it runs out.
- On Dec 6 an extra local commit and a manual `sync` (20:24 UTC) came from another Claude session on the Mac. They were harmless. The commit is kept on the local branch `backup/local-main-0a78168`, and `fixtures/bls-mac-capture` is also local only. Both can be deleted.

## Integrating with the trading bot (after review)

Use only `GET http://127.0.0.1:8765/calendar/claude-context` (plus `/calendar/next` and `/calendar/high-impact` if needed). If a call fails, or `data_quality` isn't GOOD, the bot should treat the calendar as unknown. Never read the SQLite file directly.

## Confirmation

The service has no brokerage connection, no orders, no trading logic and no Claude calls. No trading bot code or any other folder on the Mac was touched.
