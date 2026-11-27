"""Interfaces (ports) between the core scheduler and external systems.

The reconciler only depends on these protocols, which keeps it testable with in-memory fakes
and makes it possible to add other task sources (e.g. Things, TickTick) or calendar backends
(Google, Exchange, generic CalDAV) later.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

from .domain import BusyEvent, EventDraft, Interval, ManagedEvent, TodoistTask


class GatewayError(RuntimeError):
    """Raised by gateways for failures that should abort the current cycle."""


class ConflictError(GatewayError):
    """The server object changed since we read it (ETag mismatch, HTTP 412)."""


@dataclass(slots=True)
class ProjectInfo:
    id: str
    name: str
    is_deleted: bool = False


@dataclass(slots=True)
class TodoistSyncResult:
    sync_token: str
    full_sync: bool
    # Every task contained in the response, including completed (checked=True) and deleted
    # (is_deleted=True) ones. On a full sync this is the complete set of active tasks.
    tasks: list[TodoistTask] = field(default_factory=list)
    projects: list[ProjectInfo] = field(default_factory=list)
    user_id: str | None = None


@runtime_checkable
class TaskSource(Protocol):
    def sync(self, sync_token: str | None) -> TodoistSyncResult:
        """Incremental sync. ``None`` (or "*") performs a full sync."""
        ...

    def set_labels(self, task_id: str, labels: list[str]) -> None:
        """Replace the label list of a task (used by optional write-back)."""
        ...

    def close(self) -> None: ...


@runtime_checkable
class BusySource(Protocol):
    """Extra read-only source of busy events (e.g. ICS subscriptions)."""

    warnings: list[str]  # problems from the last ``list_busy_events`` call (non-fatal)

    def list_busy_events(self, window: Interval) -> list[BusyEvent]: ...

    def close(self) -> None: ...


@runtime_checkable
class CalendarGateway(Protocol):
    def ensure_target_calendar(self) -> None:
        """Find (or create, if configured) the scheduler-owned target calendar."""
        ...

    def list_busy_events(self, window: Interval) -> list[BusyEvent]:
        """Events (recurrences expanded) from all busy calendars overlapping ``window``.

        Must NOT include events of the target calendar. Filtering of all-day/transparent/
        tentative events according to config is done by the caller, so return them all with
        the flags set correctly.
        """
        ...

    def list_managed_events(self, window: Interval) -> list[ManagedEvent]:
        """All events in the target calendar overlapping ``window``."""
        ...

    def get_managed_event(self, href: str) -> ManagedEvent | None:
        """Fetch one event of the target calendar by href; ``None`` if it no longer exists."""
        ...

    def create_event(self, draft: EventDraft) -> ManagedEvent: ...

    def update_event(self, href: str, draft: EventDraft, etag: str | None) -> ManagedEvent:
        """Overwrite the event. Raise ``ConflictError`` if ``etag`` no longer matches."""
        ...

    def delete_event(self, href: str, etag: str | None) -> None:
        """Delete the event. A missing event is not an error."""
        ...

    def close(self) -> None: ...
