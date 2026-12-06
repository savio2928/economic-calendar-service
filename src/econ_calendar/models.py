"""Canonical schema (pydantic) for schedule/release observations and events."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field, field_validator


class SourceConfidence(StrEnum):
    PRIMARY_STRUCTURED = "PRIMARY_STRUCTURED"
    PRIMARY_OFFICIAL_PAGE = "PRIMARY_OFFICIAL_PAGE"
    PRIMARY_OFFICIAL_PDF = "PRIMARY_OFFICIAL_PDF"
    SECONDARY_VERIFIED = "SECONDARY_VERIFIED"
    UNVERIFIED = "UNVERIFIED"


PRODUCTION_CONFIDENCE = {
    SourceConfidence.PRIMARY_STRUCTURED,
    SourceConfidence.PRIMARY_OFFICIAL_PAGE,
    SourceConfidence.PRIMARY_OFFICIAL_PDF,
}


class EventStatus(StrEnum):
    SCHEDULED = "SCHEDULED"
    VERIFIED = "VERIFIED"
    EVENT_PENDING = "EVENT_PENDING"
    POLLING_RELEASE = "POLLING_RELEASE"
    RELEASE_CAPTURED = "RELEASE_CAPTURED"
    RELEASE_DELAYED_OR_UNAVAILABLE = "RELEASE_DELAYED_OR_UNAVAILABLE"
    RELEASE_PUBLISHED_PARSE_FAILED = "RELEASE_PUBLISHED_PARSE_FAILED"
    SOURCE_CONFLICT = "SOURCE_CONFLICT"
    # Release time has passed and no validated actual parser exists for it.
    RELEASED_NO_PARSER = "RELEASED_NO_PARSER"
    CANCELLED = "CANCELLED"
    # Replaced by an event with a more specific identity (e.g. a release-type
    # suffix added later). Kept for audit, hidden from calendar listings.
    SUPERSEDED = "SUPERSEDED"


ALLOWED_TRANSITIONS: dict[EventStatus, set[EventStatus]] = {
    EventStatus.SCHEDULED: {EventStatus.VERIFIED, EventStatus.EVENT_PENDING, EventStatus.POLLING_RELEASE,
                            EventStatus.RELEASED_NO_PARSER, EventStatus.RELEASE_CAPTURED,
                            EventStatus.RELEASE_DELAYED_OR_UNAVAILABLE,
                            EventStatus.RELEASE_PUBLISHED_PARSE_FAILED},
    EventStatus.VERIFIED: {EventStatus.EVENT_PENDING, EventStatus.SCHEDULED, EventStatus.POLLING_RELEASE,
                           EventStatus.RELEASED_NO_PARSER, EventStatus.RELEASE_CAPTURED,
                           EventStatus.RELEASE_DELAYED_OR_UNAVAILABLE,
                           EventStatus.RELEASE_PUBLISHED_PARSE_FAILED},
    EventStatus.EVENT_PENDING: {EventStatus.POLLING_RELEASE, EventStatus.SCHEDULED, EventStatus.VERIFIED,
                                EventStatus.RELEASED_NO_PARSER},
    EventStatus.POLLING_RELEASE: {EventStatus.RELEASE_CAPTURED, EventStatus.RELEASE_DELAYED_OR_UNAVAILABLE,
                                  EventStatus.RELEASE_PUBLISHED_PARSE_FAILED},
    EventStatus.RELEASE_DELAYED_OR_UNAVAILABLE: {EventStatus.POLLING_RELEASE, EventStatus.RELEASE_CAPTURED,
                                                 EventStatus.RELEASE_PUBLISHED_PARSE_FAILED,
                                                 EventStatus.SCHEDULED, EventStatus.VERIFIED},
    EventStatus.RELEASE_PUBLISHED_PARSE_FAILED: {EventStatus.RELEASE_CAPTURED, EventStatus.POLLING_RELEASE},
    EventStatus.RELEASE_CAPTURED: set(),
    EventStatus.RELEASED_NO_PARSER: {EventStatus.RELEASE_CAPTURED, EventStatus.RELEASE_PUBLISHED_PARSE_FAILED},
    EventStatus.SOURCE_CONFLICT: set(EventStatus) - {EventStatus.SOURCE_CONFLICT},
    EventStatus.CANCELLED: {EventStatus.SCHEDULED},
    EventStatus.SUPERSEDED: set(),
}
# A rescheduled event may go back to SCHEDULED from most pre-release states;
# ANY state may move to SOURCE_CONFLICT.
for _s in list(ALLOWED_TRANSITIONS):
    if _s not in (EventStatus.RELEASE_CAPTURED, EventStatus.SUPERSEDED):
        ALLOWED_TRANSITIONS[_s].add(EventStatus.SUPERSEDED)
    if _s not in (EventStatus.SOURCE_CONFLICT, EventStatus.SUPERSEDED):
        ALLOWED_TRANSITIONS[_s].add(EventStatus.SOURCE_CONFLICT)


def transition_allowed(old: EventStatus | str, new: EventStatus | str) -> bool:
    old, new = EventStatus(old), EventStatus(new)
    return old == new or new in ALLOWED_TRANSITIONS[old]


def _require_aware(v: datetime | None) -> datetime | None:
    if v is not None and (v.tzinfo is None or v.utcoffset() is None):
        raise ValueError("datetime must be timezone-aware")
    return v


class ScheduleObservation(BaseModel):
    """One official source's statement that an event is scheduled at a time."""

    source: str                      # bls | bea | census | fed
    agency: str                      # owning agency of the event
    event_key: str
    period: str                      # 2026-11, 2026-Q3, 2026-12-09
    release_type: str | None = None  # ADVANCE / SECOND / THIRD / None
    release_time_utc: datetime
    time_verified: bool = True       # False when only a date (or convention) is known
    source_title: str
    source_url: str
    source_event_id: str | None = None
    source_confidence: SourceConfidence
    source_hash: str | None = None
    snapshot_path: str | None = None
    period_inferred: bool = False
    extra: dict[str, Any] = Field(default_factory=dict)

    @field_validator("release_time_utc")
    @classmethod
    def _aware(cls, v: datetime) -> datetime:
        return _require_aware(v)


class Measure(BaseModel):
    key: str
    name: str
    actual: float | None = None
    previous: float | None = None
    revised_previous: float | None = None
    unit: str | None = None
    derivation: str | None = None    # e.g. "official_published", "computed_from_official_index"


class ReleaseObservation(BaseModel):
    """An official release's values for one event, as parsed."""

    event_id: str
    period: str
    measures: list[Measure]          # measures[0] is the headline
    source_url: str
    source_confidence: SourceConfidence
    source_hash: str | None = None
    snapshot_path: str | None = None
    parser_version: str
    published_prior_flagged_revised: bool = False
    document_url: str | None = None  # e.g. minutes HTML
    extra: dict[str, Any] = Field(default_factory=dict)

    @property
    def headline(self) -> Measure | None:
        return self.measures[0] if self.measures else None


class ParseFailure(Exception):
    """Raised when an official document cannot be parsed confidently."""


class ReleaseNotYetAvailable(Exception):
    """The official source does not (yet) contain the release for the period."""


class ReleaseNoLongerAvailable(Exception):
    """The source has moved on to a later release; this historical release cannot
    be read from the endpoint we use (backfill unsupported, not a parse error)."""
