"""Provider-independent domain model shared by all modules.

All datetimes in this module are timezone-aware. Internally we normalise to UTC; conversion
to the user's local timezone only happens when reasoning about working hours / days.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from enum import StrEnum


@dataclass(frozen=True, slots=True, order=True)
class Interval:
    start: datetime
    end: datetime

    def __post_init__(self) -> None:
        if self.start.tzinfo is None or self.end.tzinfo is None:
            raise ValueError("Interval datetimes must be timezone-aware")
        if self.end < self.start:
            raise ValueError(f"Interval end {self.end} before start {self.start}")

    @property
    def duration(self) -> timedelta:
        return self.end - self.start

    @property
    def minutes(self) -> int:
        return int(self.duration.total_seconds() // 60)

    def overlaps(self, other: Interval) -> bool:
        return self.start < other.end and other.start < self.end

    def contains(self, moment: datetime) -> bool:
        return self.start <= moment < self.end


# --------------------------------------------------------------------------------------
# Todoist side
# --------------------------------------------------------------------------------------


@dataclass(slots=True)
class TodoistTask:
    """Normalised snapshot of a Todoist task (Todoist API v1 "item")."""

    id: str
    content: str
    description: str = ""
    project_id: str | None = None
    section_id: str | None = None
    parent_id: str | None = None
    labels: list[str] = field(default_factory=list)
    priority: int = 1  # Todoist API: 4 = most urgent (p1 in UI), 1 = normal
    # "due" = when the user intends to do it (may be date-only or have a time)
    due_date: date | None = None
    due_datetime: datetime | None = None  # set only when the due has a time (aware, UTC)
    due_string: str | None = None
    due_is_recurring: bool = False
    # "deadline" = hard latest date. Kept separate from scheduled execution times.
    deadline: date | None = None
    duration_minutes: int | None = None  # Todoist duration converted to minutes
    responsible_uid: str | None = None
    checked: bool = False
    is_deleted: bool = False
    added_at: datetime | None = None
    updated_at: datetime | None = None
    completed_at: datetime | None = None
    child_order: int = 0

    @property
    def url(self) -> str:
        return f"https://app.todoist.com/app/task/{self.id}"

    @property
    def is_open(self) -> bool:
        return not self.checked and not self.is_deleted


# --------------------------------------------------------------------------------------
# Calendar side
# --------------------------------------------------------------------------------------


@dataclass(slots=True)
class BusyEvent:
    """An event from a user calendar that blocks time."""

    uid: str
    calendar: str
    summary: str
    interval: Interval
    all_day: bool = False
    transparent: bool = False
    tentative: bool = False


@dataclass(slots=True)
class ManagedEvent:
    """An event in the scheduler-owned target calendar, as found on the server."""

    uid: str
    href: str  # server URL of the calendar object resource
    etag: str | None
    interval: Interval
    summary: str
    task_id: str | None  # from X-AUTOSCHEDULER-TASK-ID
    chunk_index: int = 0  # from X-AUTOSCHEDULER-CHUNK
    content_hash: str | None = None  # from X-AUTOSCHEDULER-HASH
    description: str = ""
    url: str = ""


@dataclass(slots=True)
class EventDraft:
    """What we want an event in the target calendar to look like."""

    uid: str
    task_id: str
    chunk_index: int
    chunk_count: int | None  # unknown when updating a historical event
    summary: str
    description: str
    url: str
    interval: Interval
    content_hash: str
    apply_title_prefix: bool = True


# --------------------------------------------------------------------------------------
# Scheduling side
# --------------------------------------------------------------------------------------


class BlockStatus(StrEnum):
    PLANNED = "planned"  # created/moved by the scheduler, may be moved again
    LOCKED = "locked"  # moved by the user (or pinned); never moved by the scheduler
    DONE = "done"  # task completed
    MISSED = "missed"  # block ended but task still open -> task is rescheduled
    REMOVED = "removed"  # removed by the scheduler (event deleted)
    USER_DELETED = "user_deleted"  # the user deleted the event


ACTIVE_BLOCK_STATUSES = (BlockStatus.PLANNED, BlockStatus.LOCKED)


@dataclass(slots=True)
class PlannableTask:
    """Input to the scheduling engine."""

    task_id: str
    title: str
    duration_minutes: int  # remaining minutes still to schedule
    priority: int = 1  # Todoist scale, 4 = most urgent
    due_date: date | None = None
    deadline: date | None = None  # hard deadline (end of that local day)
    earliest_start: datetime | None = None  # do not schedule before this
    fixed_start: datetime | None = None  # must be placed exactly here (due with time)
    splittable: bool = True
    labels: list[str] = field(default_factory=list)
    order_hint: int = 0  # stable tie-breaker (e.g. Todoist child_order)
    blocked_dates: set[date] = field(default_factory=set)  # local dates to avoid
    estimated: bool = False  # True when the duration came from an estimator
    # Preference per local hour of day (24 values in [-1, 1]; +1 = preferred, -1 = avoid).
    # None = no preference: the engine then behaves exactly as without preferences.
    hour_preference: tuple[float, ...] | None = None
    # Hard limit: every block must end by then (e.g. before the event a task prepares for).
    latest_end: datetime | None = None


@dataclass(slots=True)
class ExistingBlock:
    """A scheduler block that already exists in the calendar (input to the engine)."""

    block_id: int
    task_id: str
    chunk_index: int
    interval: Interval
    locked: bool


@dataclass(slots=True)
class Placement:
    task_id: str
    chunk_index: int
    interval: Interval
    reused_block_id: int | None = None


@dataclass(slots=True)
class UnscheduledTask:
    task_id: str
    reason: str
    scheduled_minutes: int = 0


@dataclass(slots=True)
class PlanResult:
    placements: list[Placement] = field(default_factory=list)
    unscheduled: list[UnscheduledTask] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    # task_id -> True if the plan finishes after the task's deadline
    deadline_misses: dict[str, date] = field(default_factory=dict)
    # task_id -> due date for tasks with a placement past the due day
    due_date_slips: dict[str, date] = field(default_factory=dict)
