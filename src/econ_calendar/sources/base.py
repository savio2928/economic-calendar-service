"""Source-friendly HTTP client shared by all adapters.

- per-host throttling and a per-host lock (no parallel hammering);
- exponential backoff with jitter on timeouts, 429 and 5xx;
- Retry-After honoured (capped);
- 403 is never retried (treated as a policy block) and 404 means "not there";
- every attempt is written to source_fetches; successful bodies are hashed
  (SHA-256) and snapshotted under data/raw/YYYY-MM-DD/<agency>/<event_key>/;
- the HTTP Date header is compared to the local clock (P0 if skewed).
"""

from __future__ import annotations

import email.utils
import hashlib
import logging
import random
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

import httpx

from ..config import Settings
from ..db import Store
from ..logging_setup import jlog, redact
from ..normalize import UTC, now_utc

log = logging.getLogger("econ_calendar.http")

_host_locks: dict[str, threading.Lock] = {}
_host_last: dict[str, float] = {}
_global_lock = threading.Lock()
clock_state: dict[str, Any] = {"last_skew_seconds": None, "checked_at": None, "source": None}


class FetchError(Exception):
    def __init__(self, url: str, status: int | None, message: str, retry_after: float | None = None):
        super().__init__(f"{status} {message} ({redact(url)})")
        self.url = url
        self.status = status
        self.retry_after = retry_after


@dataclass
class FetchResult:
    url: str
    status: int
    content: bytes
    headers: dict[str, str]
    content_hash: str
    snapshot_path: str | None
    fetch_id: int
    fetched_at: datetime
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", errors="replace")


def _host_lock(host: str) -> threading.Lock:
    with _global_lock:
        return _host_locks.setdefault(host, threading.Lock())


def parse_retry_after(value: str | None, now: datetime | None = None) -> float | None:
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        dt = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return max(0.0, (dt - (now or datetime.now(UTC))).total_seconds())


def backoff_delay(attempt: int, base: float, cap: float, jitter: float, rng: random.Random | None = None) -> float:
    r = (rng or random).uniform(0, jitter) if jitter > 0 else 0.0
    return min(cap, base * (2 ** attempt)) + r


class SourceClient:
    def __init__(self, settings: Settings, store: Store, source: str, *,
                 transport: httpx.BaseTransport | None = None,
                 sleep: Callable[[float], None] = time.sleep,
                 monotonic: Callable[[], float] = time.monotonic,
                 rng: random.Random | None = None):
        self.settings = settings
        self.store = store
        self.source = source
        cfg = settings.sources
        self.http_cfg = cfg["http"]
        self.src_cfg = cfg["sources"][source]
        self.sleep = sleep
        self.monotonic = monotonic
        self.rng = rng or random.Random()
        self.client = httpx.Client(
            transport=transport,
            timeout=httpx.Timeout(float(self.http_cfg["timeout_seconds"])),
            headers={"User-Agent": settings.user_agent, "Accept-Encoding": "gzip, deflate"},
            follow_redirects=True,
        )

    def close(self) -> None:
        self.client.close()

    # ------------------------------------------------------------------
    def _throttle(self, host: str, min_interval: float) -> None:
        last = _host_last.get(host)
        if last is not None:
            wait = min_interval - (self.monotonic() - last)
            if wait > 0:
                self.sleep(wait)
        _host_last[host] = self.monotonic()

    def _snapshot(self, content: bytes, url: str, event_key: str | None, fetched_at: datetime,
                  content_type: str) -> str:
        ext = "html"
        ct = content_type.lower()
        path = urlparse(url).path.lower()
        if "json" in ct or path.endswith(".json"):
            ext = "json"
        elif "calendar" in ct or path.endswith(".ics"):
            ext = "ics"
        elif "xml" in ct or path.endswith(".xml"):
            ext = "xml"
        elif "pdf" in ct or path.endswith(".pdf"):
            ext = "pdf"
        rel = Path("data/raw") / fetched_at.strftime("%Y-%m-%d") / self.src_cfg["agency"].lower() / (
            event_key or "schedule") / f"{fetched_at.strftime('%Y%m%dT%H%M%S')}_{hashlib.sha256(url.encode()).hexdigest()[:8]}.{ext}"
        full = self.settings.home / rel
        full.parent.mkdir(parents=True, exist_ok=True)
        if not full.exists():
            full.write_bytes(content)
        return str(rel)

    def _check_clock(self, date_header: str | None) -> None:
        if not date_header:
            return
        try:
            remote = email.utils.parsedate_to_datetime(date_header)
        except (TypeError, ValueError):
            return
        skew = (datetime.now(UTC) - remote).total_seconds()
        clock_state.update(last_skew_seconds=skew, checked_at=now_utc().isoformat(), source=self.source)
        limit = float(self.settings.sources.get("clock", {}).get("max_skew_seconds", 30))
        if abs(skew) > limit:
            log.error("P0 clock skew %.1fs versus %s Date header", skew, self.source)
            jlog("health_error", severity="P0", check="clock_skew", skew_seconds=skew, source=self.source)

    def fetch(self, url: str, *, purpose: str, event_key: str | None = None, event_id: str | None = None,
              method: str = "GET", json_body: Any = None, snapshot: bool = True,
              max_retries: int | None = None, min_interval: float | None = None,
              accept_404: bool = False) -> FetchResult:
        host = urlparse(url).netloc
        retries = int(self.http_cfg["max_retries"] if max_retries is None else max_retries)
        interval = float(min_interval if min_interval is not None else
                         self.src_cfg.get("min_interval_seconds", self.http_cfg["default_min_interval_seconds"]))
        base = float(self.http_cfg["backoff_base_seconds"])
        cap = float(self.http_cfg["backoff_max_seconds"])
        jitter = float(self.http_cfg["jitter_seconds"])
        safe_url = redact(url)
        attempt = 0
        with _host_lock(host):
            while True:
                self._throttle(host, interval)
                started = now_utc()
                jlog("source_fetch_started", source=self.source, url=safe_url, purpose=purpose, attempt=attempt)
                status: int | None = None
                retry_after: float | None = None
                try:
                    resp = self.client.request(method, url, json=json_body)
                    status = resp.status_code
                    self._check_clock(resp.headers.get("date"))
                    if status == 200:
                        content = resp.content
                        h = hashlib.sha256(content).hexdigest()
                        finished = now_utc()
                        snap = self._snapshot(content, url, event_key, finished,
                                              resp.headers.get("content-type", "")) if snapshot else None
                        fid = self.store.record_fetch(
                            source=self.source, url=safe_url, started_at=started, finished_at=finished,
                            http_status=status, success=True, content_hash=h, content_length=len(content),
                            snapshot_path=snap, purpose=purpose, event_id=event_id,
                            http_date=resp.headers.get("date"))
                        jlog("source_fetch_success", source=self.source, url=safe_url, status=status,
                             bytes=len(content), sha256=h, purpose=purpose)
                        return FetchResult(url=str(resp.url), status=status, content=content,
                                           headers=dict(resp.headers), content_hash=h, snapshot_path=snap,
                                           fetch_id=fid, fetched_at=finished)
                    retry_after = parse_retry_after(resp.headers.get("retry-after"))
                    err = f"HTTP {status}"
                except httpx.TimeoutException as e:
                    err = f"timeout: {type(e).__name__}"
                except httpx.HTTPError as e:
                    err = f"transport error: {type(e).__name__}: {e}"
                finished = now_utc()
                self.store.record_fetch(source=self.source, url=safe_url, started_at=started, finished_at=finished,
                                        http_status=status, success=False, error=err, purpose=purpose,
                                        event_id=event_id)
                retryable = status is None or status == 429 or (status is not None and status >= 500)
                if not (status == 404 and accept_404):
                    jlog("source_fetch_failed", source=self.source, url=safe_url, status=status, error=err,
                         attempt=attempt, purpose=purpose)
                if not retryable or attempt >= retries:
                    raise FetchError(url, status, err, retry_after)
                delay = backoff_delay(attempt, base, cap, jitter, self.rng)
                if retry_after is not None:
                    delay = min(cap, max(delay, retry_after))
                self.sleep(delay)
                attempt += 1


@dataclass
class ScheduleResult:
    source: str
    observations: list = field(default_factory=list)   # list[ScheduleObservation]
    unmapped: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    complete: bool = True        # every required page fetched and parsed
    window: tuple[datetime, datetime] | None = None


class BaseAdapter:
    """One adapter per agency. Schedule parsing is pure (see parse_* functions);
    adapters only orchestrate fetching, snapshots and error handling."""

    source: str = ""

    def __init__(self, settings: Settings, store: Store, catalog, client: SourceClient | None = None, **kw: Any):
        self.now: Callable[[], datetime] = kw.pop("now_fn", now_utc)
        self.settings = settings
        self.store = store
        self.catalog = catalog
        self.client = client or SourceClient(settings, store, self.source, **kw)
        self.cfg = settings.sources["sources"][self.source]

    def sync_schedule(self, start: datetime, end: datetime) -> ScheduleResult:  # pragma: no cover - abstract
        raise NotImplementedError

    def fetch_release(self, event: dict[str, Any]):  # pragma: no cover - abstract
        """Return ReleaseObservation, raise ReleaseNotYetAvailable or ParseFailure."""
        raise NotImplementedError

    def close(self) -> None:
        self.client.close()
