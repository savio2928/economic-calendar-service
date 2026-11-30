"""HTTP behaviour: timeouts, 403/429/500, Retry-After, throttling, snapshots."""

import httpx
import pytest

from econ_calendar.sources.base import FetchError, SourceClient, backoff_delay, parse_retry_after
from tests.helpers import FixtureTransport

URL = "https://www.census.gov/economic-indicators/retail_sales.xml"


class Sleeps(list):
    def __call__(self, s):
        self.append(s)


def client(settings, store, transport, sleeps=None):
    return SourceClient(settings, store, "census", transport=transport, sleep=sleeps if sleeps is not None else Sleeps())


def test_success_records_fetch_and_snapshot(settings, store):
    t = FixtureTransport().add(URL, "census/rss_retail_sales.xml", headers={"content-type": "application/xml"})
    fr = client(settings, store, t).fetch(URL, purpose="release", event_key="retail_sales")
    assert fr.status == 200 and len(fr.content_hash) == 64
    snap = settings.home / fr.snapshot_path
    assert snap.read_bytes() == fr.content
    assert "/census/retail_sales/" in fr.snapshot_path and fr.snapshot_path.endswith(".xml")
    row = store.table("source_fetches")[0]
    assert row["success"] == 1 and row["content_hash"] == fr.content_hash and row["snapshot_path"]


def test_403_not_retried(settings, store):
    t = FixtureTransport().add(URL, "blocked", status=403)
    with pytest.raises(FetchError) as e:
        client(settings, store, t).fetch(URL, purpose="schedule")
    assert e.value.status == 403 and t.counts[URL] == 1


def test_500_retried_with_backoff_then_fails(settings, store):
    t = FixtureTransport().add(URL, "err", status=500)
    sleeps = Sleeps()
    with pytest.raises(FetchError):
        client(settings, store, t, sleeps).fetch(URL, purpose="schedule")
    assert t.counts[URL] == 4  # 1 + max_retries(3)
    assert len([s for s in sleeps if s >= 2]) >= 3
    assert len(store.table("source_fetches")) == 4


def test_429_honours_retry_after(settings, store):
    calls = {"n": 0}

    def route(req):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "37"}, request=req)
        return httpx.Response(200, content=b"<rss/>", request=req)

    t = FixtureTransport({URL: route})
    sleeps = Sleeps()
    fr = client(settings, store, t, sleeps).fetch(URL, purpose="schedule")
    assert fr.status == 200
    assert any(s >= 37 for s in sleeps)


def test_timeout_is_retried_and_recorded(settings, store):
    calls = {"n": 0}

    def route(req):
        calls["n"] += 1
        if calls["n"] < 3:
            raise httpx.ReadTimeout("slow", request=req)
        return httpx.Response(200, content=b"ok", request=req)

    fr = client(settings, store, FixtureTransport({URL: route})).fetch(URL, purpose="schedule")
    assert fr.status == 200
    errs = [r["error"] for r in store.table("source_fetches") if not r["success"]]
    assert len(errs) == 2 and all("timeout" in e for e in errs)


def test_404_accepted_quietly(settings, store):
    with pytest.raises(FetchError) as e:
        client(settings, store, FixtureTransport()).fetch(URL, purpose="release", accept_404=True)
    assert e.value.status == 404


def test_retry_after_parsing():
    assert parse_retry_after("120") == 120
    assert parse_retry_after(None) is None
    assert parse_retry_after("garbage") is None
    assert parse_retry_after("Wed, 21 Oct 2015 07:28:00 GMT") == 0.0


def test_backoff_bounded():
    import random

    r = random.Random(1)
    assert backoff_delay(0, 2, 120, 1, r) < 3
    assert backoff_delay(10, 2, 120, 1, r) <= 121


def test_secrets_redacted_in_fetch_log(settings, store):
    url = "https://api.census.gov/data/x?get=a&key=SECRET123"
    t = FixtureTransport().add(url, "x")
    client(settings, store, t).fetch(url, purpose="release")
    assert "SECRET123" not in store.table("source_fetches")[0]["url"]
