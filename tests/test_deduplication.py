"""Identity, deduplication, rescheduling and cross-source conflicts."""

from datetime import datetime, timedelta, timezone

from econ_calendar.models import EventStatus, ScheduleObservation, SourceConfidence

T0 = datetime(2026, 12, 10, 13, 30, tzinfo=timezone.utc)
NOW = datetime(2026, 11, 30, tzinfo=timezone.utc)


def ob(key="cpi", period="2026-11", when=T0, source="bls", agency="BLS", verified=True, rtype=None, title=None):
    return ScheduleObservation(source=source, agency=agency, event_key=key, period=period, release_type=rtype,
                               release_time_utc=when, time_verified=verified,
                               source_title=title or f"{key} {period}", source_url=f"https://{source}.gov/x",
                               source_confidence=SourceConfidence.PRIMARY_STRUCTURED)


def test_same_observation_twice_is_one_event(store):
    store.upsert_schedule([ob()], NOW)
    s = store.upsert_schedule([ob()], NOW)
    assert s["created"] == 0
    assert len(store.all_events()) == 1


def test_same_name_different_period_are_distinct(store):
    store.upsert_schedule([ob(period="2026-10"), ob(period="2026-11")], NOW)
    assert {e["event_id"] for e in store.all_events()} == {"BLS:CPI:2026-10", "BLS:CPI:2026-11"}


def test_gdp_estimates_are_distinct(store):
    store.upsert_schedule([ob("gdp", "2026-Q3", source="bea", agency="BEA", rtype=r) for r in
                           ("ADVANCE", "SECOND", "THIRD")], NOW)
    ids = {e["event_id"] for e in store.all_events()}
    assert ids == {"BEA:GDP:2026-Q3:ADVANCE", "BEA:GDP:2026-Q3:SECOND", "BEA:GDP:2026-Q3:THIRD"}
    assert store.get_event("BEA:GDP:2026-Q3:ADVANCE")["importance"] == 5
    assert store.get_event("BEA:GDP:2026-Q3:SECOND")["importance"] == 4


def test_reschedule_updates_same_event_and_preserves_old_time(store):
    store.upsert_schedule([ob()], NOW)
    new_time = T0 + timedelta(days=2)
    s = store.upsert_schedule([ob(when=new_time)], NOW + timedelta(hours=1))
    assert s["rescheduled"] == 1
    events = store.all_events()
    assert len(events) == 1
    e = events[0]
    assert e["release_time_utc"] == "2026-12-12T13:30:00Z"
    assert e["release_time_et"] == "2026-12-12T08:30:00-05:00"
    hist = [h for h in store.history("BLS:CPI:2026-11") if h["field_name"] == "release_time_utc"]
    assert hist and hist[-1]["old_value"] == "2026-12-10T13:30:00Z" and hist[-1]["new_value"] == "2026-12-12T13:30:00Z"
    # both observations kept
    obs = store.table("schedule_observations", "obs_id")
    assert [o["release_time_utc"] for o in obs] == ["2026-12-10T13:30:00Z", "2026-12-12T13:30:00Z"]


def test_reschedule_resets_verified_state(store):
    store.upsert_schedule([ob()], NOW)
    store.set_status("BLS:CPI:2026-11", EventStatus.VERIFIED, now=NOW)
    store.upsert_schedule([ob(when=T0 + timedelta(hours=1))], NOW)
    assert store.get_event("BLS:CPI:2026-11")["status"] == "SCHEDULED"


def test_two_official_sources_disagree_is_conflict(store):
    key, per = "international_trade", "2026-10"
    store.upsert_schedule([ob(key, per, source="bea", agency="BEA")], NOW)
    store.upsert_schedule([ob(key, per, source="census", agency="BEA", when=T0 + timedelta(hours=1))], NOW)
    e = store.get_event("BEA:INTERNATIONAL_TRADE:2026-10")
    assert e["status"] == "SOURCE_CONFLICT"
    assert e["release_time_utc"] == "2026-12-10T13:30:00Z"   # not auto-chosen
    conflicts = store.table("source_conflicts")
    assert len(conflicts) == 1 and "census" in conflicts[0]["observations_json"]
    # Once both agree the conflict clears and status is restored.
    store.upsert_schedule([ob(key, per, source="census", agency="BEA")], NOW)
    assert store.resolve_conflicts_if_agreeing() == 1
    assert store.get_event("BEA:INTERNATIONAL_TRADE:2026-10")["status"] == "SCHEDULED"


def test_unverified_time_upgrade_is_not_a_reschedule(store):
    store.upsert_schedule([ob("fomc_decision", "2026-12-09", source="fed", agency="FED", verified=False)], NOW)
    s = store.upsert_schedule([ob("fomc_decision", "2026-12-09", source="fed", agency="FED",
                                  when=T0 + timedelta(minutes=30))], NOW)
    assert s["rescheduled"] == 0
    e = store.get_event("FED:FOMC_DECISION:2026-12-09")
    assert e["time_verified"] == 1 and e["release_time_utc"] == "2026-12-10T14:00:00Z"


def test_unverified_never_overrides_verified(store):
    store.upsert_schedule([ob("fomc_decision", "2026-12-09", source="fed", agency="FED")], NOW)
    store.upsert_schedule([ob("fomc_decision", "2026-12-09", source="fed", agency="FED", verified=False,
                              when=T0 + timedelta(hours=3))], NOW)
    assert store.get_event("FED:FOMC_DECISION:2026-12-09")["release_time_utc"] == "2026-12-10T13:30:00Z"


def test_missing_from_source_flagged_not_deleted(store):
    store.upsert_schedule([ob(period="2026-11"), ob(period="2026-12", when=T0 + timedelta(days=30))], NOW)
    flagged = store.mark_missing_from_source("bls", {"BLS:CPI:2026-11"}, (NOW, NOW + timedelta(days=90)), NOW)
    assert flagged == ["BLS:CPI:2026-12"]
    assert store.get_event("BLS:CPI:2026-12")["schedule_verification"] == "MISSING_FROM_SOURCE"
    assert len(store.all_events()) == 2


def test_untyped_event_superseded_by_typed_identity(store):
    """An event stored earlier without its estimate suffix (older build) is the same
    release: it is marked SUPERSEDED, kept for audit, and hidden from listings."""
    from econ_calendar.views import Views

    when = datetime(2026, 12, 8, 13, 30, tzinfo=timezone.utc)
    store.upsert_schedule([ob("productivity_costs", "2026-Q3", when=when)], NOW)
    store.upsert_schedule([ob("productivity_costs", "2026-Q3", when=when, rtype="REVISED")], NOW)
    old = store.get_event("BLS:PRODUCTIVITY_COSTS:2026-Q3")
    assert old["status"] == EventStatus.SUPERSEDED
    assert "BLS:PRODUCTIVITY_COSTS:2026-Q3:REVISED" in old["notes_json"]
    assert any(h["field_name"] == "status" for h in store.history("BLS:PRODUCTIVITY_COSTS:2026-Q3"))
    rows = Views(store).week(datetime(2026, 12, 7, tzinfo=timezone.utc))
    assert [r["event_id"] for r in rows] == ["BLS:PRODUCTIVITY_COSTS:2026-Q3:REVISED"]


def test_untyped_event_from_other_source_not_superseded(store):
    store.upsert_schedule([ob("gdp", "2026-Q3", source="bea", agency="BEA"),
                           ob("gdp", "2026-Q3", source="census", agency="BEA")], NOW)
    store.upsert_schedule([ob("gdp", "2026-Q3", source="bea", agency="BEA", rtype="SECOND")], NOW)
    assert store.get_event("BEA:GDP:2026-Q3")["status"] != EventStatus.SUPERSEDED


def test_existing_typed_event_still_supersedes_untyped(store):
    when = datetime(2026, 12, 8, 13, 30, tzinfo=timezone.utc)
    typed = ob("productivity_costs", "2026-Q3", when=when, rtype="REVISED")
    store.upsert_schedule([typed], NOW)
    store.upsert_schedule([ob("productivity_costs", "2026-Q3", when=when)], NOW)  # older build's row
    assert store.get_event("BLS:PRODUCTIVITY_COSTS:2026-Q3")["status"] == EventStatus.SCHEDULED
    store.upsert_schedule([typed], NOW)  # next sync
    assert store.get_event("BLS:PRODUCTIVITY_COSTS:2026-Q3")["status"] == EventStatus.SUPERSEDED
