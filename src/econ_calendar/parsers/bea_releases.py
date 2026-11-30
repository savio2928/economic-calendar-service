"""BEA official news-release page parsers (www.bea.gov/news/YYYY/...).

Values are read from the release's own highlight table (e.g. "Personal
Income and Related Measures" / "Real GDP and Related Measures"). Column and
row labels are matched exactly against known labels; an unknown layout fails
closed (ParseFailure) instead of guessing.
"""

from __future__ import annotations

import re
from datetime import date, datetime

from bs4 import BeautifulSoup

from .. import PARSER_VERSION
from ..models import Measure, ParseFailure, ReleaseNotYetAvailable, ReleaseObservation, SourceConfidence
from ..normalize import MONTHS, clean_title

_EMBARGO_RE = re.compile(
    r"EMBARGOED UNTIL RELEASE AT\s+(\d{1,2}:\d{2})\s*([ap])\.m\.\s*E[SD]T,\s*\w+,\s*"
    r"(January|February|March|April|May|June|July|August|September|October|November|December)\s+(\d{1,2}),\s*(\d{4})",
    re.I)

PIO_ROWS = {
    "PCE price index": ("pce_price_mom", "PCE Price Index MoM"),
    "PCE price index excluding food and energy": ("core_pce_price_mom", "Core PCE Price Index MoM"),
    "Current-dollar personal income": ("personal_income_mom", "Personal Income MoM"),
    "Current-dollar PCE": ("personal_spending_mom", "Personal Spending MoM"),
    "Real PCE": ("real_pce_mom", "Real Personal Spending MoM"),
    "Current-dollar DPI": ("dpi_mom", "Disposable Personal Income MoM"),
}
GDP_ROWS = {
    "Real GDP": ("real_gdp_saar", "Real GDP QoQ SAAR"),
    "PCE price index": ("gdp_pce_price_saar", "GDP PCE Price Index QoQ SAAR"),
    "PCE price index excluding food and energy": ("gdp_core_pce_price_saar", "GDP Core PCE Price Index QoQ SAAR"),
    "Real final sales to private domestic purchasers": ("real_final_sales_private_saar",
                                                         "Real Final Sales to Private Domestic Purchasers"),
    "Gross domestic purchases price index": ("gross_domestic_purchases_price_saar",
                                             "Gross Domestic Purchases Price Index"),
    "Real GDI": ("real_gdi_saar", "Real GDI QoQ SAAR"),
}
ESTIMATE_COLUMN = {"ADVANCE": "Advance Estimate", "SECOND": "Second Estimate", "THIRD": "Third Estimate"}


def embargo_date(soup: BeautifulSoup) -> date | None:
    m = _EMBARGO_RE.search(soup.get_text(" ", strip=True))
    if not m:
        return None
    return date(int(m.group(5)), MONTHS[m.group(3).lower()], int(m.group(4)))


def _table_title(table) -> str:
    if table.caption:
        return clean_title(table.caption.get_text(" ", strip=True))
    thead = table.find("thead")
    first = thead.find("tr") if thead else None
    return clean_title(first.get_text(" ", strip=True)) if first else ""


def _table_rows(table) -> tuple[str, list[str], dict[str, list[str]]]:
    caption = _table_title(table)
    header: list[str] = []
    body: dict[str, list[str]] = {}
    rows = table.find_all("tr")[1:] if table.find("thead") else table.find_all("tr")
    for tr in rows:
        cells = [clean_title(c.get_text(" ", strip=True)) for c in tr.find_all(["td", "th"])]
        if not cells:
            continue
        if not header and cells[0] == "" and len(cells) >= 2:
            header = cells[1:]
            continue
        if header and len(cells) >= 2:
            body[cells[0]] = cells[1:]
    if not header:
        raise ParseFailure(f"BEA table {caption!r}: header row not found")
    return caption, header, body


def _num(v: str) -> float | None:
    v = v.replace("−", "-").strip()
    if v in ("…", "...", "---", "(D)", ""):
        return None
    try:
        return float(v)
    except ValueError as e:
        raise ParseFailure(f"non-numeric cell {v!r}") from e


def _find_table(soup: BeautifulSoup, caption_prefix: str):
    for t in soup.find_all("table"):
        if _table_title(t).lower().startswith(caption_prefix.lower()):
            return t
    raise ParseFailure(f"BEA release: table '{caption_prefix}' not found (unexpected layout)")


def _check_release(soup: BeautifulSoup, release_date: date) -> None:
    ed = embargo_date(soup)
    if ed is None:
        raise ParseFailure("BEA release: embargo/release date line not found")
    if ed < release_date:
        raise ReleaseNotYetAvailable(f"page is the release of {ed}")
    if ed != release_date:
        raise ParseFailure(f"page release date {ed} != scheduled {release_date}")


def parse_personal_income_outlays(content: bytes, *, event_id: str, period: str, release_date: date,
                                  source_url: str, content_hash: str | None = None,
                                  snapshot_path: str | None = None) -> ReleaseObservation:
    soup = BeautifulSoup(content, "lxml")
    _check_release(soup, release_date)
    caption, header, body = _table_rows(_find_table(soup, "Personal Income and Related Measures"))
    if "percent change from preceding month" not in caption.lower():
        raise ParseFailure(f"unexpected PIO table caption {caption!r}")
    month_names = [h.lower() for h in header]
    target = list(MONTHS)[int(period[5:]) - 1]
    if not month_names or month_names[-1] != target:
        raise ParseFailure(f"PIO table columns {header} do not end with {target}")
    prior_name = list(MONTHS)[(int(period[5:]) - 2) % 12]
    prior_idx = month_names.index(prior_name) if prior_name in month_names else None
    measures = []
    for label, (key, name) in PIO_ROWS.items():
        vals = body.get(label)
        if vals is None:
            if key == "pce_price_mom":
                raise ParseFailure("PIO headline row 'PCE price index' missing")
            continue
        if len(vals) != len(header):
            raise ParseFailure(f"PIO row {label!r} has {len(vals)} values for {len(header)} columns")
        measures.append(Measure(key=key, name=name, actual=_num(vals[-1]),
                                previous=_num(vals[prior_idx]) if prior_idx is not None else None,
                                unit="%", derivation="official_published"))
    if measures[0].actual is None:
        raise ParseFailure("PIO headline value empty")
    return ReleaseObservation(
        event_id=event_id, period=period, measures=measures, source_url=source_url,
        source_confidence=SourceConfidence.PRIMARY_OFFICIAL_PAGE, source_hash=content_hash,
        snapshot_path=snapshot_path, parser_version=PARSER_VERSION,
        extra={"table_caption": caption, "columns": header})


_QCAP_RE = re.compile(r"from\s+(\d{4}):Q([1-4])\s+to\s+(\d{4}):Q([1-4])", re.I)


def parse_gdp(content: bytes, *, event_id: str, period: str, release_type: str | None, release_date: date,
              source_url: str, content_hash: str | None = None,
              snapshot_path: str | None = None) -> ReleaseObservation:
    soup = BeautifulSoup(content, "lxml")
    _check_release(soup, release_date)
    caption, header, body = _table_rows(_find_table(soup, "Real GDP and Related Measures"))
    m = _QCAP_RE.search(caption)
    if not m or f"{m.group(3)}-Q{m.group(4)}" != period:
        raise ParseFailure(f"GDP table caption {caption!r} does not cover {period}")
    col_name = ESTIMATE_COLUMN.get(release_type or "")
    if col_name is None:
        raise ParseFailure(f"GDP parser does not support release type {release_type!r}")
    if col_name not in header:
        raise ParseFailure(f"GDP table columns {header} lack {col_name!r} (layout not validated)")
    idx = header.index(col_name)
    prev_idx = idx - 1 if idx > 0 else None
    measures = []
    for label, (key, name) in GDP_ROWS.items():
        vals = body.get(label)
        if vals is None:
            if key == "real_gdp_saar":
                raise ParseFailure("GDP headline row 'Real GDP' missing")
            continue
        if len(vals) != len(header):
            raise ParseFailure(f"GDP row {label!r} has {len(vals)} values for {len(header)} columns")
        measures.append(Measure(key=key, name=name, actual=_num(vals[idx]),
                                previous=_num(vals[prev_idx]) if prev_idx is not None else None,
                                unit="%", derivation="official_published"))
    if measures[0].actual is None:
        raise ParseFailure("GDP headline empty")
    return ReleaseObservation(
        event_id=event_id, period=period, measures=measures, source_url=source_url,
        source_confidence=SourceConfidence.PRIMARY_OFFICIAL_PAGE, source_hash=content_hash,
        snapshot_path=snapshot_path, parser_version=PARSER_VERSION,
        extra={"table_caption": caption, "columns": header,
               "previous_is": header[prev_idx] if prev_idx is not None else None})


def find_release_link(index_html: bytes, title: str, base: str) -> str | None:
    """Locate the release page link on BEA's current-releases index by exact title."""
    soup = BeautifulSoup(index_html, "lxml")
    want = clean_title(title).lower()
    for a in soup.find_all("a", href=True):
        if clean_title(a.get_text(" ", strip=True)).lower() == want and "/news/" in a["href"]:
            href = a["href"]
            return href if href.startswith("http") else base.rstrip("/") + href
    return None


__all__ = ["parse_personal_income_outlays", "parse_gdp", "find_release_link", "embargo_date", "datetime"]
