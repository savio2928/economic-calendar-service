# Fixtures

Real responses from official sites, captured 2026-11-30 ~04:15 UTC from the build environment, unmodified.
Tests never touch the live web. `synthetic/` holds hand-written files that are NOT agency data.

| file | source URL |
|---|---|
| bea/schedule_full_2026.html | https://www.bea.gov/news/schedule/full |
| bea/schedule_next_year_2027.html | https://www.bea.gov/news/schedule/next-year |
| bea/schedule_2026-11-30.html | https://www.bea.gov/news/schedule |
| bea/bea_calendar.ics | https://www.bea.gov/news/schedule/ics/online-calendar-subscription.ics |
| bea/current_releases_2026-11-30.html | https://www.bea.gov/news/current-releases |
| bea/release_pio_2026-10.html | https://www.bea.gov/news/2026/personal-income-and-outlays-october-2026 |
| bea/release_gdp_2026-Q3_second.html | https://www.bea.gov/news/2026/gdp-second-estimate-and-corporate-profits-3rd-quarter-2026 |
| census/calendar_listview_2026.html | https://www.census.gov/economic-indicators/calendar-listview-2026.html |
| census/calendar_listview_2027_redirected.html | https://www.census.gov/economic-indicators/calendar-listview-2027.html (served the indicators home page: not published yet) |
| census/rss_*.xml | https://www.census.gov/economic-indicators/<name>.xml |
| fed/fomccalendars_2026-11-30.htm | https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm |
| fed/calendar_index_2026-11-30.htm | https://www.federalreserve.gov/newsevents/calendar.htm |
| fed/calendar_2026-{november,december}.htm | https://www.federalreserve.gov/newsevents/2026-<month>.htm |
| fed/statement_monetary20261028a.htm, statement_monetary20260916a.htm | https://www.federalreserve.gov/newsevents/pressreleases/monetary<date>a.htm |
| fed/fomcminutes20261028.htm | https://www.federalreserve.gov/monetarypolicy/fomcminutes20261028.htm |
| fed/beige_book_default.htm, data_releaseschedule.htm | federalreserve.gov (reference only) |
| bls/bls_api_cpi_CUSR0000SA0_2026-11-30.json | https://api.bls.gov/publicAPI/v2/timeseries/data/CUSR0000SA0 |
| bls/bls_api_threshold_reached.json | api.bls.gov POST response once the shared IP's daily limit was hit |
| bls/bls_ics_403_access_denied.html | https://www.bls.gov/schedule/news_release/bls.ics (403 bot block) |
| bls_real/bls.ics | https://www.bls.gov/schedule/news_release/bls.ics (captured 2026-12-06 with a contact User-Agent) |
| bls_real/schedule_{cpi,empsit,ppi,jolts,eci,prod2,ximpim}.htm | https://www.bls.gov/schedule/news_release/<slug>.htm (2026-12-06) |

The real ICS feed has bare titles ("Consumer Price Index") with no reference period, which is why
periods come from the per-release schedule pages.

| bls_real/api_{cpi,empsit,ppi,jolts}_2026-12-06.json | api.bls.gov v2 POST, 2025–2026, no key (2026-12-06) |
| bls_real/news_release_{empsit,ppi,jolts}.nr0.htm | https://www.bls.gov/news.release/<name>.nr0.htm (2026-12-06) |

The API parser tests assert the numbers BLS printed in those news releases (e.g. payrolls -6,000,
PPI core 0.5 %), so a parser is armed only when it reproduces the agency's own text. The CPI API
capture shows October 2025 as "-" (not published). Also a GDP advance
estimate release page before the advance parser is trusted.
