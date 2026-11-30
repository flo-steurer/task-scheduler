"""In-memory fakes for the TaskSource and CalendarGateway ports."""

from __future__ import annotations

import copy
from dataclasses import replace

from autoscheduler.domain import BusyEvent, EventDraft, Interval, ManagedEvent, TodoistTask
from autoscheduler.ports import ConflictError, ProjectInfo, TodoistSyncResult


class FakeTodoist:
    def __init__(self) -> None:
        self.tasks: dict[str, TodoistTask] = {}
        self.projects = [ProjectInfo("p1", "Work"), ProjectInfo("p2", "Private")]
        self._version = 0
        self._changed: dict[str, int] = {}
        self.label_calls: list[tuple[str, list[str]]] = []
        self.sync_calls: list[str | None] = []

    def put(self, task: TodoistTask) -> TodoistTask:
        self._version += 1
        self.tasks[task.id] = task
        self._changed[task.id] = self._version
        return task

    def complete(self, task_id: str) -> None:
        self.put(replace(self.tasks[task_id], checked=True))

    def delete(self, task_id: str) -> None:
        self.put(replace(self.tasks[task_id], is_deleted=True))

    def sync(self, sync_token: str | None) -> TodoistSyncResult:
        self.sync_calls.append(sync_token)
        full = sync_token in (None, "*")
        since = 0 if full else int(sync_token)
        if full:
            tasks = [t for t in self.tasks.values() if t.is_open]
        else:
            tasks = [self.tasks[i] for i, v in self._changed.items() if v > since]
        return TodoistSyncResult(
            sync_token=str(self._version),
            full_sync=full,
            tasks=[copy.deepcopy(t) for t in tasks],
            projects=list(self.projects),
            user_id="u1",
        )

    def set_labels(self, task_id: str, labels: list[str]) -> None:
        self.label_calls.append((task_id, labels))
        self.put(replace(self.tasks[task_id], labels=list(labels)))

    def close(self) -> None:
        pass


class FakeCalendar:
    def __init__(self) -> None:
        self.busy: list[BusyEvent] = []
        self.events: dict[str, ManagedEvent] = {}  # href -> event
        self.drafts: dict[str, EventDraft] = {}  # href -> last written draft
        self.ops: list[tuple[str, str]] = []
        self._etag = 0

    # -- helpers for tests ---------------------------------------------------------
    def add_busy(self, start, end, summary="Meeting", **flags) -> None:
        self.busy.append(
            BusyEvent(f"busy-{len(self.busy)}", "Work", summary, Interval(start, end), **flags)
        )

    def _next_etag(self) -> str:
        self._etag += 1
        return f'"{self._etag}"'

    def by_task(self, task_id: str) -> list[ManagedEvent]:
        return sorted(
            (e for e in self.events.values() if e.task_id == task_id),
            key=lambda e: e.interval.start,
        )

    def user_move(self, href: str, interval: Interval) -> None:
        ev = self.events[href]
        self.events[href] = replace(ev, interval=interval, etag=self._next_etag())

    def user_delete(self, href: str) -> None:
        del self.events[href]

    # -- port implementation ---------------------------------------------------------
    def ensure_target_calendar(self) -> None:
        pass

    def list_busy_events(self, window: Interval) -> list[BusyEvent]:
        return [b for b in self.busy if b.interval.overlaps(window)]

    def list_managed_events(self, window: Interval) -> list[ManagedEvent]:
        return [copy.copy(e) for e in self.events.values() if e.interval.overlaps(window)]

    def get_managed_event(self, href: str) -> ManagedEvent | None:
        ev = self.events.get(href)
        return copy.copy(ev) if ev else None

    def _from_draft(self, href: str, draft: EventDraft) -> ManagedEvent:
        ev = ManagedEvent(
            uid=draft.uid,
            href=href,
            etag=self._next_etag(),
            interval=draft.interval,
            summary=draft.summary,
            task_id=draft.task_id,
            chunk_index=draft.chunk_index,
            content_hash=draft.content_hash,
            description=draft.description,
            url=draft.url,
        )
        self.events[href] = ev
        self.drafts[href] = draft
        return copy.copy(ev)

    def create_event(self, draft: EventDraft) -> ManagedEvent:
        href = f"/cal/{draft.uid}.ics"
        assert href not in self.events, "duplicate create"
        self.ops.append(("create", draft.uid))
        return self._from_draft(href, draft)

    def update_event(self, href: str, draft: EventDraft, etag: str | None) -> ManagedEvent:
        current = self.events.get(href)
        if current is None or (etag and current.etag != etag):
            raise ConflictError(href)
        self.ops.append(("update", draft.uid))
        return self._from_draft(href, draft)

    def delete_event(self, href: str, etag: str | None) -> None:
        self.ops.append(("delete", href))
        self.events.pop(href, None)
        self.drafts.pop(href, None)

    def close(self) -> None:
        pass
