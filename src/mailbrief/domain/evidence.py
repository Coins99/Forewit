"""A read-only, minimized view. A cited change is never itself an owner decision."""

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from mailbrief.domain.actions import ActionStatus
from mailbrief.domain.analysis import DeadlineFields, FollowUpKind
from mailbrief.domain.common import normalize_utc


@dataclass(frozen=True, slots=True)
class DeadlineValue:
    day: date | None = None
    instant: datetime | None = None
    unresolved: bool = False

    @classmethod
    def of(cls, value: DeadlineFields) -> "DeadlineValue":
        return cls(
            value.deadline_date,
            value.deadline_at_utc,
            bool(value.deadline_text and not (value.deadline_date or value.deadline_at_utc)),
        )

    def local_day(self, zone: ZoneInfo) -> date | None:
        return self.instant.astimezone(zone).date() if self.instant else self.day

    def display(self, zone: ZoneInfo) -> str:
        if self.instant:
            return self.instant.astimezone(zone).isoformat(sep=" ", timespec="minutes")
        if self.day:
            return self.day.isoformat()
        return "Date unclear" if self.unresolved else "No deadline"


@dataclass(frozen=True, slots=True, repr=False)
class Citation:
    message_id: str
    thread_id: str
    received_at_utc: datetime
    excerpts: tuple[str, ...]
    web_link: str


@dataclass(frozen=True, slots=True)
class Change:
    kind: FollowUpKind
    value: DeadlineValue
    sources: tuple[Citation, ...]
    # Agreement is read-only context. Only pending proposals have an Apply control elsewhere.
    agreement: bool = False


type Coverage = Literal["local", "partial", "checked"]


@dataclass(frozen=True, slots=True)
class TaskEvidence:
    task_id: str = field(repr=False)
    title: str = field(repr=False)
    revision: int
    status: ActionStatus
    accepted: DeadlineValue
    coverage: Coverage
    reason: str
    linked: tuple[Citation, ...] = ()
    changes: tuple[Change, ...] = ()
    conflict: bool = False

    @property
    def can_summarize(self) -> bool:
        return self.coverage == "checked" and not self.conflict


@dataclass(frozen=True, slots=True)
class DueTomorrow:
    day: date
    accepted: tuple[TaskEvidence, ...]
    tentative: tuple[TaskEvidence, ...]


def due_tomorrow(
    records: tuple[TaskEvidence, ...], *, now: datetime, zone: ZoneInfo
) -> DueTomorrow:
    """Partition open records in the owner's zone. A proposed move never erases a due item."""
    day = normalize_utc(now).astimezone(zone).date() + timedelta(days=1)
    tasks = [t for t in records if t.status is ActionStatus.OPEN]
    return DueTomorrow(
        day,
        tuple(t for t in tasks if t.accepted.local_day(zone) == day),
        tuple(t for t in tasks if any(c.value.local_day(zone) == day for c in t.changes)),
    )
