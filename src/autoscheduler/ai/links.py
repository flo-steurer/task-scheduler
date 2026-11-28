"""Link tasks to the calendar events they belong to.

"Flugvorbereitung" only makes sense before the flight, "Reisekosten abrechnen" only after the
trip. Once per cycle, ``AILinkService.refresh`` sends the open tasks together with the titles
and times of the upcoming calendar events to the model and asks which tasks clearly depend on
one specific event. The answers are cached in ``ai_event_links`` per task and are asked again
only when the task or the event list changes (the list is taken from local midnight, so it
stays stable during a day).

``apply_link`` turns a link into planning constraints:

* ``before`` – every block must end before the event starts (``PlannableTask.latest_end``,
  minus the buffer before events). Urgency is raised as for a deadline on that day.
* ``after`` – no block before the event ends (``earliest_start``).

Only event titles and times are sent (never descriptions, locations or attendees).
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from ..config import AIConfig, Settings
from ..db import AIEventLinkRow, Database
from ..domain import BusyEvent, PlannableTask, TodoistTask
from .claude_code import LLMError, StructuredLLM
from .estimates import DESCRIPTION_CHARS, MAX_BACKOFF, ai_input_hash, context_fields

log = logging.getLogger(__name__)

RELATIONS = ("before", "after")
KV_BACKOFF_UNTIL = "ai.links.backoff_until"
KV_FAILURES = "ai.links.consecutive_failures"

SYSTEM_PROMPT = """You connect one person's to-do tasks with the calendar events they depend \
on, so an automatic planner can schedule each task at a sensible time.

For every task in the input decide whether it is clearly tied to ONE specific event in the \
"events" list:
- "before": the task must be done before the event starts – preparing, packing, studying \
for an exam, buying a present for a party, preparing a meeting or presentation, checking in \
for a flight.
- "after": the task only makes sense after the event has ended – follow-ups, notes or \
minutes of a meeting, expense reports for a trip, unpacking, feedback.
- "none": no clear connection. This is the usual answer; most tasks are not tied to an event.

Link only when title, description, project or due date clearly refer to that event (same \
trip, flight, exam, course, person, meeting or occasion). Shared generic words are not enough. \
If several occurrences match (e.g. a weekly lecture), pick the occurrence that fits the task \
best, usually the next one, taking the task's due date into account. Titles can be in any \
language and often use abbreviations: "glossary" explains the person's own (e.g. course types \
or event codes), "about_the_user" gives background. A task named after a course type (e.g. an \
exercise sheet) usually belongs before the next event of that type for the same course.

Return exactly one entry per input task with the same id: "event" is the event id, or "" for \
"none"; "confidence" is 0 to 1."""

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "links": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "relation": {"type": "string", "enum": [*RELATIONS, "none"]},
                    "event": {"type": "string"},
                    "confidence": {"type": "number"},
                },
                "required": ["id", "relation", "event", "confidence"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["links"],
    "additionalProperties": False,
}


def event_key(event: BusyEvent) -> str:
    """Identifies one occurrence (recurring events share their uid)."""
    return f"{event.uid}@{event.interval.start.astimezone(UTC).isoformat()}"


def _fmt(moment: datetime, tz: ZoneInfo, all_day: bool) -> str:
    local = moment.astimezone(tz)
    return local.strftime("%a %Y-%m-%d") if all_day else local.strftime("%a %Y-%m-%d %H:%M")


def link_label(event: BusyEvent, tz: ZoneInfo) -> str:
    return f"{event.summary.strip() or '(untitled event)'} ({_fmt(event.interval.start, tz, event.all_day)})"


@dataclass(frozen=True, slots=True)
class EventLink:
    relation: str  # "before" | "after"
    event: BusyEvent
    confidence: float


class AILinkService:
    def __init__(
        self,
        db: Database,
        llm: StructuredLLM,
        cfg: AIConfig,
        tz: ZoneInfo,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.db = db
        self.llm = llm
        self.cfg = cfg
        self.tz = tz
        self.clock = clock
        self._rows: dict[str, AIEventLinkRow] = db.ai_event_links()

    # ------------------------------------------------------------------ hashing
    def _task_hash(self, task: TodoistTask) -> str:
        due = task.due_date.isoformat() if task.due_date else ""
        return hashlib.sha256(
            f"{ai_input_hash(task, self.cfg.send_descriptions)}|{due}".encode()
        ).hexdigest()[:16]

    def _events_payload(self, events: Sequence[BusyEvent]) -> list[dict[str, Any]]:
        items = []
        for index, event in enumerate(events, 1):
            item: dict[str, Any] = {
                "id": f"e{index}",
                "title": event.summary.strip() or "(untitled event)",
                "start": _fmt(event.interval.start, self.tz, event.all_day),
            }
            if event.all_day:
                last_day = (event.interval.end - timedelta(seconds=1)).astimezone(self.tz).date()
                if last_day != event.interval.start.astimezone(self.tz).date():
                    item["last_day"] = last_day.strftime("%a %Y-%m-%d")
                item["all_day"] = True
            else:
                item["end"] = _fmt(event.interval.end, self.tz, False)
            items.append(item)
        return items

    def _events_hash(self, today: date, events_payload: list[dict[str, Any]]) -> str:
        # Includes the background, so editing user_context or glossary asks again.
        raw = json.dumps(
            [today.isoformat(), events_payload, context_fields(self.cfg)],
            sort_keys=True, ensure_ascii=False,
        )
        return hashlib.sha256(raw.encode()).hexdigest()[:16]

    # ------------------------------------------------------------------ backoff
    def _backing_off(self) -> bool:
        raw = self.db.get_kv(KV_BACKOFF_UNTIL)
        return bool(raw) and self.clock() < datetime.fromisoformat(raw)

    def _record_failure(self) -> timedelta:
        failures = int(self.db.get_kv(KV_FAILURES, "0") or 0) + 1
        delay = min(timedelta(minutes=5) * 2 ** (failures - 1), MAX_BACKOFF)
        self.db.set_kv(KV_FAILURES, str(failures))
        self.db.set_kv(KV_BACKOFF_UNTIL, (self.clock() + delay).isoformat())
        return delay

    def _record_success(self) -> None:
        self.db.set_kv(KV_FAILURES, "0")
        self.db.set_kv(KV_BACKOFF_UNTIL, "")

    # ------------------------------------------------------------------ main
    def refresh(
        self,
        tasks: Sequence[TodoistTask],
        events: Sequence[BusyEvent],
        projects: dict[str, str],
        today: date,
    ) -> list[str]:
        """Ask about tasks whose task or event context changed. Returns warnings."""
        if not events:
            return []
        events = list(events)[: self.cfg.link_max_events]
        events_payload = self._events_payload(events)
        events_hash = self._events_hash(today, events_payload)
        missing = [
            task for task in tasks
            if (row := self._rows.get(task.id)) is None
            or row.task_hash != self._task_hash(task)
            or row.events_hash != events_hash
        ][: self.cfg.max_tasks_per_cycle]
        if not missing or self._backing_off():
            return []

        by_event_id = {item["id"]: event for item, event in zip(events_payload, events, strict=True)}
        linked = 0
        for start in range(0, len(missing), self.cfg.batch_size):
            batch = missing[start : start + self.cfg.batch_size]
            payload = self._payload(batch, events_payload, projects, today)
            try:
                output = self.llm.complete(SYSTEM_PROMPT, payload, SCHEMA)
            except LLMError as exc:
                minutes = int(self._record_failure().total_seconds() // 60)
                return [f"AI event linking failed: {exc} (next attempt in {minutes} min)"]
            answers = {
                str(entry.get("id")): entry
                for entry in output.get("links", [])
                if isinstance(entry, dict)
            }
            rows = []
            for task in batch:
                entry = answers.get(task.id, {})
                relation = entry.get("relation")
                event = by_event_id.get(str(entry.get("event") or ""))
                if relation not in RELATIONS or event is None:
                    relation, event = "none", None
                try:
                    confidence = max(0.0, min(1.0, float(entry.get("confidence") or 0)))
                except (TypeError, ValueError):
                    confidence = 0.0
                rows.append(
                    AIEventLinkRow(
                        task_id=task.id,
                        task_hash=self._task_hash(task),
                        events_hash=events_hash,
                        relation=relation,
                        event_uid=event.uid if event else "",
                        event_start=event.interval.start if event else None,
                        confidence=confidence,
                        model=self.llm.name,
                        created_at=self.clock(),
                    )
                )
                linked += event is not None
            self.db.save_ai_event_links(rows)
            self._rows.update({row.task_id: row for row in rows})
        self._record_success()
        log.info("AI checked %d tasks against the calendar, %d linked to an event",
                 len(missing), linked)
        return []

    def _payload(
        self,
        tasks: Sequence[TodoistTask],
        events_payload: list[dict[str, Any]],
        projects: dict[str, str],
        today: date,
    ) -> str:
        items = []
        for task in tasks:
            item: dict[str, Any] = {"id": task.id, "title": task.content.strip()}
            if self.cfg.send_descriptions and task.description.strip():
                item["description"] = task.description.strip()[:DESCRIPTION_CHARS]
            if project := projects.get(task.project_id or ""):
                item["project"] = project
            if task.labels:
                item["labels"] = list(task.labels)
            if task.due_date:
                item["due"] = task.due_date.strftime("%a %Y-%m-%d")
            items.append(item)
        payload: dict[str, Any] = {
            "today": today.strftime("%a %Y-%m-%d"),
            "events": events_payload,
            "tasks": items,
        }
        payload.update(context_fields(self.cfg))
        return json.dumps(payload, ensure_ascii=False)

    def link_for(self, task: TodoistTask, events: dict[str, BusyEvent]) -> EventLink | None:
        """The cached link of ``task`` if it is current and its event still exists."""
        row = self._rows.get(task.id)
        if (
            row is None
            or row.relation not in RELATIONS
            or not row.event_uid
            or row.event_start is None
            or row.task_hash != self._task_hash(task)
            or row.confidence < self.cfg.link_min_confidence
        ):
            return None
        event = events.get(f"{row.event_uid}@{row.event_start.astimezone(UTC).isoformat()}")
        return EventLink(row.relation, event, row.confidence) if event else None


def apply_link(
    task: PlannableTask, link: EventLink, settings: Settings, now: datetime
) -> str | None:
    """Constrain ``task`` (in place) by its link. Returns a note for the event, or None."""
    if task.fixed_start is not None:
        return None
    sched, tz, event = settings.scheduling, settings.tz, link.event
    if link.relation == "before":
        limit = event.interval.start
        if not event.all_day:
            limit -= timedelta(minutes=sched.buffer_before_events_minutes)
        if limit <= now:
            return None  # the event has started; plan the task as if unlinked
        task.latest_end = limit
        if task.earliest_start is not None and (
            task.earliest_start + timedelta(minutes=task.duration_minutes) > limit
        ):
            # A start date on the event day (or later) would leave no room before the event.
            task.earliest_start = None
        return f"Before: {link_label(event, tz)}"
    start = event.interval.end
    if not event.all_day:
        start += timedelta(minutes=sched.buffer_after_events_minutes)
    if start > now:
        task.earliest_start = max(task.earliest_start or start, start)
    return f"After: {link_label(event, tz)}"
