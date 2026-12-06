"""BLS API (timeseries v2) release parsers.

Values come from api.bls.gov. When the request carries a registration key
and `calculations=true`, BLS itself returns the percent / net changes and we
use those (derivation=official_published). Without a key, changes are
computed deterministically from the official published index levels
(derivation=computed_from_official_index), rounded half-up to the published
precision. Nothing is estimated or guessed: a missing data point means the
release is not available yet or the parse fails closed.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from .. import PARSER_VERSION
from ..models import Measure, ParseFailure, ReleaseNotYetAvailable, ReleaseObservation, SourceConfidence


@dataclass(frozen=True)
class SeriesSpec:
    series_id: str
    measure_key: str
    name: str
    kind: str          # pct_change_1 | pct_change_12 | net_change_1 | level
    unit: str
    decimals: int = 1


@dataclass(frozen=True)
class ReleaseSpec:
    series: tuple[SeriesSpec, ...]
    headline: str


SPECS: dict[str, ReleaseSpec] = {
    "bls_cpi": ReleaseSpec(headline="cpi_mom", series=(
        SeriesSpec("CUSR0000SA0", "cpi_mom", "CPI MoM", "pct_change_1", "%"),
        SeriesSpec("CUSR0000SA0L1E", "core_cpi_mom", "Core CPI MoM", "pct_change_1", "%"),
        SeriesSpec("CUUR0000SA0", "cpi_yoy", "CPI YoY", "pct_change_12", "%"),
        SeriesSpec("CUUR0000SA0L1E", "core_cpi_yoy", "Core CPI YoY", "pct_change_12", "%"),
    )),
    "bls_employment_situation": ReleaseSpec(headline="nfp", series=(
        SeriesSpec("CES0000000001", "nfp", "Nonfarm Payrolls", "net_change_1", "K", 0),
        SeriesSpec("LNS14000000", "unemployment_rate", "Unemployment Rate", "level", "%"),
        SeriesSpec("CES0500000003", "ahe_mom", "Average Hourly Earnings MoM", "pct_change_1", "%"),
    )),
    "bls_ppi": ReleaseSpec(headline="ppi_mom", series=(
        SeriesSpec("WPSFD4", "ppi_mom", "PPI Final Demand MoM", "pct_change_1", "%"),
        SeriesSpec("WPSFD49116", "core_ppi_mom", "PPI ex Food, Energy, Trade MoM", "pct_change_1", "%"),
    )),
    "bls_jolts": ReleaseSpec(headline="job_openings", series=(
        SeriesSpec("JTS000000000000000JOL", "job_openings", "JOLTS Job Openings", "level", "K", 0),
    )),
}


def _period_code(period: str) -> tuple[str, str]:
    """'2026-10' -> ('2026', 'M10')."""
    if len(period) != 7 or period[4] != "-":
        raise ParseFailure(f"BLS monthly parser cannot handle period {period!r}")
    return period[:4], "M" + period[5:]


def _shift(period: str, months: int) -> str:
    y, m = int(period[:4]), int(period[5:])
    idx = y * 12 + (m - 1) - months
    return f"{idx // 12:04d}-{idx % 12 + 1:02d}"


def _dec(v: Any) -> Decimal:
    try:
        return Decimal(str(v))
    except (InvalidOperation, TypeError) as e:
        raise ParseFailure(f"non-numeric BLS value {v!r}") from e


def _published(point: dict[str, Any] | None) -> bool:
    """BLS marks a value it did not publish (e.g. Oct 2025, lapse in appropriations) as '-'."""
    if point is None:
        return False
    try:
        Decimal(str(point.get("value")))
        return True
    except (InvalidOperation, TypeError):
        return False


def _round(d: Decimal, places: int) -> float:
    q = Decimal(1).scaleb(-places) if places else Decimal(1)
    return float(d.quantize(q, rounding=ROUND_HALF_UP))


def _value_for(points: dict[str, dict[str, Any]], spec: SeriesSpec, period: str) -> tuple[float | None, str]:
    """Return (value, derivation) for `period`, or (None, reason) if unavailable."""
    p = points.get(period)
    if p is None:
        return None, "missing"
    if not _published(p):
        return None, f"{period} not published by BLS"
    calc = p.get("calculations") or {}
    if spec.kind == "level":
        return _round(_dec(p["value"]), spec.decimals), "official_published"
    if spec.kind in ("pct_change_1", "pct_change_12"):
        n = "1" if spec.kind == "pct_change_1" else "12"
        official = (calc.get("pct_changes") or {}).get(n)
        if official not in (None, "", "-"):
            return _round(_dec(official), spec.decimals), "official_published"
        base = points.get(_shift(period, int(n)))
        if base is None:
            return None, "missing_base"
        if not _published(base):
            return None, f"base period {_shift(period, int(n))} not published by BLS"
        cur, prev = _dec(p["value"]), _dec(base["value"])
        if prev == 0:
            raise ParseFailure(f"{spec.series_id}: zero base index")
        return _round((cur / prev - 1) * 100, spec.decimals), "computed_from_official_index"
    if spec.kind == "net_change_1":
        official = (calc.get("net_changes") or {}).get("1")
        if official not in (None, "", "-"):
            return _round(_dec(official), spec.decimals), "official_published"
        base = points.get(_shift(period, 1))
        if base is None:
            return None, "missing_base"
        if not _published(base):
            return None, f"base period {_shift(period, 1)} not published by BLS"
        return _round(_dec(p["value"]) - _dec(base["value"]), spec.decimals), "computed_from_official_level"
    raise ParseFailure(f"unknown series kind {spec.kind}")


def parse_api_release(payload: dict[str, Any], parser_name: str, *, event_id: str, period: str,
                      source_url: str, content_hash: str | None = None,
                      snapshot_path: str | None = None) -> ReleaseObservation:
    spec = SPECS.get(parser_name)
    if spec is None:
        raise ParseFailure(f"unknown BLS parser {parser_name}")
    status = payload.get("status")
    if status != "REQUEST_SUCCEEDED":
        msg = "; ".join(payload.get("message") or [])
        # Throttled / not processed: not evidence of anything about the release.
        raise ReleaseNotYetAvailable(f"BLS API status {status}: {msg}")
    series = {s.get("seriesID"): s for s in (payload.get("Results") or {}).get("series") or []}
    year, code = _period_code(period)
    measures: list[Measure] = []
    skipped: list[str] = []
    for s in spec.series:
        raw = series.get(s.series_id)
        if raw is None or not raw.get("data"):
            if s.measure_key == spec.headline:
                raise ParseFailure(f"headline series {s.series_id} absent from BLS API response")
            skipped.append(s.series_id)
            continue
        points: dict[str, dict[str, Any]] = {}
        latest = None
        for d in raw["data"]:
            per = d.get("period", "")
            if not per.startswith("M") or per == "M13":
                continue
            key = f"{d['year']}-{per[1:]}"
            points[key] = d
            if latest is None or key > latest:
                latest = key
        if period not in points:
            if latest is not None and latest < period:
                raise ReleaseNotYetAvailable(f"{s.series_id}: latest period {latest} < {period}")
            raise ParseFailure(f"{s.series_id}: period {period} missing although later data exist")
        actual, how = _value_for(points, s, period)
        if actual is None:
            if s.measure_key == spec.headline:
                raise ParseFailure(f"{s.series_id}: cannot derive {s.kind} for {period} ({how})")
            # A secondary measure BLS's own data cannot support (e.g. YoY against an
            # unpublished month) is left out and noted, never estimated.
            skipped.append(f"{s.series_id}: {how}")
            continue
        try:
            prev_val, _ = _value_for(points, s, _shift(period, 1))
        except ParseFailure:
            prev_val = None
        measures.append(Measure(key=s.measure_key, name=s.name, actual=actual, previous=prev_val,
                                unit=s.unit, derivation=how))
    measures.sort(key=lambda m: m.key != spec.headline)
    return ReleaseObservation(
        event_id=event_id, period=period, measures=measures, source_url=source_url,
        source_confidence=SourceConfidence.PRIMARY_STRUCTURED, source_hash=content_hash,
        snapshot_path=snapshot_path, parser_version=PARSER_VERSION,
        extra={"series": [s.series_id for s in spec.series], "missing_series": skipped})
