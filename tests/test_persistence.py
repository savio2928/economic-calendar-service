"""Releases: previous / revised / forecast rules, history, provenance."""

from datetime import datetime, timedelta, timezone

import pytest

from econ_calendar.models import EventStatus, Measure, ReleaseObservation, SourceConfidence
from tests.test_deduplication import ob

NOW = datetime(2026, 11, 30, tzinfo=timezone.utc)


def rel(event_id, period, actual, previous=None, flagged=False, conf=SourceConfidence.PRIMARY_OFFICIAL_PAGE):
    return ReleaseObservation(event_id=event_id, period=period,
                              measures=[Measure(key="headline_mom", name="x", actual=actual, previous=previous,
                                                unit="%")],
                              source_url="https://www.census.gov/economic-indicators/retail_sales.xml",
                              source_confidence=conf, parser_version="1.0.0", source_hash="abc",
                              published_prior_flagged_revised=flagged)


def setup(store):
    t = datetime(2026, 10, 16, 12, 30, tzinfo=timezone.utc)
    store.upsert_schedule([ob("retail_sales", "2026-09", when=t, source="census", agency="CENSUS"),
                           ob("retail_sales", "2026-10", when=t + timedelta(days=32), source="census",
                              agency="CENSUS")], NOW)


def test_previous_from_release_when_nothing_stored(store):
    setup(store)
    store.apply_release(rel("CENSUS:RETAIL_SALES:2026-10", "2026-10", 0.2, previous=0.8), NOW)
    e = store.get_event("CENSUS:RETAIL_SALES:2026-10")
    assert e["actual"] == 0.2 and e["previous"] == 0.8 and e["revised_previous"] is None
    assert e["status"] == "RELEASE_CAPTURED"
    assert e["forecast"] is None and e["surprise_absolute"] is None and e["surprise_pct"] is None


def test_flagged_revised_prior_without_stored_original(store):
    setup(store)
    store.apply_release(rel("CENSUS:RETAIL_SALES:2026-10", "2026-10", 0.2, previous=0.8, flagged=True), NOW)
    e = store.get_event("CENSUS:RETAIL_SALES:2026-10")
    assert e["previous"] is None and e["revised_previous"] == 0.8


def test_revision_against_stored_prior(store):
    setup(store)
    store.apply_release(rel("CENSUS:RETAIL_SALES:2026-09", "2026-09", 0.6), NOW)
    store.apply_release(rel("CENSUS:RETAIL_SALES:2026-10", "2026-10", 0.2, previous=0.8, flagged=True), NOW)
    e = store.get_event("CENSUS:RETAIL_SALES:2026-10")
    assert e["previous"] == 0.6 and e["revised_previous"] == 0.8
    # The old figure stays on the prior event; the revision is in its history.
    prior = store.get_event("CENSUS:RETAIL_SALES:2026-09")
    assert prior["actual"] == 0.6
    h = [x for x in store.history("CENSUS:RETAIL_SALES:2026-09") if x["field_name"].startswith("revised_by")]
    assert h and h[0]["old_value"] == "0.6" and h[0]["new_value"] == "0.8"


def test_unrevised_prior_matches_stored(store):
    setup(store)
    store.apply_release(rel("CENSUS:RETAIL_SALES:2026-09", "2026-09", 0.6), NOW)
    store.apply_release(rel("CENSUS:RETAIL_SALES:2026-10", "2026-10", 0.2, previous=0.6), NOW)
    e = store.get_event("CENSUS:RETAIL_SALES:2026-10")
    assert e["previous"] == 0.6 and e["revised_previous"] is None


def test_non_primary_source_refused(store):
    setup(store)
    with pytest.raises(ValueError):
        store.apply_release(rel("CENSUS:RETAIL_SALES:2026-10", "2026-10", 9.9,
                                conf=SourceConfidence.SECONDARY_VERIFIED), NOW)
    assert store.get_event("CENSUS:RETAIL_SALES:2026-10")["actual"] is None


def test_surprise_only_with_forecast(store):
    setup(store)
    store.conn.execute("UPDATE events SET forecast=0.4, forecast_source='test' WHERE event_id=?",
                       ("CENSUS:RETAIL_SALES:2026-10",))
    store.conn.commit()
    store.apply_release(rel("CENSUS:RETAIL_SALES:2026-10", "2026-10", 0.2), NOW)
    e = store.get_event("CENSUS:RETAIL_SALES:2026-10")
    assert e["surprise_absolute"] == pytest.approx(-0.2) and e["surprise_pct"] == pytest.approx(-0.5)


def test_surprise_pct_skipped_for_zero_forecast(store):
    setup(store)
    store.conn.execute("UPDATE events SET forecast=0.0 WHERE event_id=?", ("CENSUS:RETAIL_SALES:2026-10",))
    store.conn.commit()
    store.apply_release(rel("CENSUS:RETAIL_SALES:2026-10", "2026-10", 0.2), NOW)
    e = store.get_event("CENSUS:RETAIL_SALES:2026-10")
    assert e["surprise_absolute"] == pytest.approx(0.2) and e["surprise_pct"] is None


def test_conflicting_second_capture_flags_conflict(store):
    setup(store)
    store.apply_release(rel("CENSUS:RETAIL_SALES:2026-10", "2026-10", 0.2), NOW)
    store.apply_release(rel("CENSUS:RETAIL_SALES:2026-10", "2026-10", 0.3), NOW)
    e = store.get_event("CENSUS:RETAIL_SALES:2026-10")
    assert e["status"] == "SOURCE_CONFLICT" and e["actual"] == 0.2
    assert store.table("source_conflicts")[0]["field_name"] == "actual"


def test_state_machine_refuses_illegal_transition(store):
    setup(store)
    eid = "CENSUS:RETAIL_SALES:2026-10"
    store.apply_release(rel(eid, "2026-10", 0.2), NOW)
    assert store.set_status(eid, EventStatus.SCHEDULED, now=NOW) is False
    assert store.get_event(eid)["status"] == "RELEASE_CAPTURED"


def test_state_changes_recorded_in_history(store):
    setup(store)
    eid = "CENSUS:RETAIL_SALES:2026-10"
    for s in (EventStatus.VERIFIED, EventStatus.EVENT_PENDING, EventStatus.POLLING_RELEASE,
              EventStatus.RELEASE_DELAYED_OR_UNAVAILABLE):
        assert store.set_status(eid, s, now=NOW)
    statuses = [h["new_value"] for h in store.history(eid) if h["field_name"] == "status"]
    assert statuses == ["VERIFIED", "EVENT_PENDING", "POLLING_RELEASE", "RELEASE_DELAYED_OR_UNAVAILABLE"]


def test_persistence_across_reopen(settings, catalog, store):
    setup(store)
    store.close()
    from econ_calendar.db import open_store

    s2 = open_store(settings.db_path, catalog)
    assert len(s2.all_events()) == 2
    s2.close()
