"""Task-side helpers: eligibility filters, content hashing, plannable-task and event building."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from zoneinfo import ZoneInfo

from .config import DueDateMode, Settings
from .domain import EventDraft, Interval, PlannableTask, TodoistTask
from .estimation import Estimate

PRIORITY_LABELS = {4: "P1", 3: "P2", 2: "P3", 1: "P4"}


_REMAINING_HINT = re.compile(
    r"\b(?:rest|left|remaining|noch)\s+(?P<number>\d+(?:[.,]\d+)?)\s*"
    r"(?:(?P<hours>h|hrs?|hours?|std|stunden?)|m|mins?|minutes?|minuten)\b",
    re.IGNORECASE,
)


def remaining_hint(task: TodoistTask) -> int | None:
    """Read the first remaining-time hint in the title, then the description."""
    for text in (task.content, task.description):
        if match := _REMAINING_HINT.search(text):
            amount = Decimal(match["number"].replace(",", "."))
            return round(amount * 60 if match["hours"] else amount)
    return None


def task_hash(task: TodoistTask, ignore_labels: set[str] | None = None) -> str:
    """Hash of the user-controlled fields that matter for scheduling."""
    labels = sorted(l for l in task.labels if l not in (ignore_labels or set()))
    payload = {
        "content": task.content,
        "description": task.description,
        "priority": task.priority,
        "due_date": task.due_date.isoformat() if task.due_date else None,
        "due_datetime": task.due_datetime.isoformat() if task.due_datetime else None,
        "deadline": task.deadline.isoformat() if task.deadline else None,
        "duration": task.duration_minutes,
        "labels": labels,
        "project": task.project_id,
    }
    raw = json.dumps(payload, sort_keys=True).encode()
    return hashlib.sha256(raw).hexdigest()[:16]


def event_content_hash(summary: str, description: str, url: str, timezone: str) -> str:
    # The timezone is included so changing it refreshes existing calendar blocks in place.
    raw = f"{summary}\x00{description}\x00{url}\x00{timezone}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


@dataclass(slots=True)
class Eligibility:
    eligible: bool
    reason: str = ""


def check_eligibility(
    task: TodoistTask,
    settings: Settings,
    project_names: dict[str, str],
    user_id: str | None,
    today: date | None = None,
) -> Eligibility:
    cfg = settings.todoist
    if not task.is_open:
        return Eligibility(False, "closed")
    labels = {l.lower() for l in task.labels}
    if cfg.exclude_labels and labels & {l.lower() for l in cfg.exclude_labels}:
        return Eligibility(False, "excluded label")
    if cfg.require_labels and not labels & {l.lower() for l in cfg.require_labels}:
        return Eligibility(False, "missing required label")
    project = project_names.get(task.project_id or "", "")
    if cfg.include_projects and project not in cfg.include_projects:
        return Eligibility(False, "project not included")
    if project and project in cfg.exclude_projects:
        return Eligibility(False, "project excluded")
    if not cfg.include_subtasks and task.parent_id:
        return Eligibility(False, "subtask")
    if not cfg.include_undated and not task.due_date and not task.deadline:
        return Eligibility(False, "undated")
    if cfg.max_days_until_due is not None and today is not None:
        dates = [d for d in (task.due_date, task.deadline) if d is not None]
        if dates and (min(dates) - today).days > cfg.max_days_until_due:
            return Eligibility(False, "due too far ahead")
    if (
        cfg.only_assigned_to_me
        and task.responsible_uid
        and user_id
        and task.responsible_uid != user_id
    ):
        return Eligibility(False, "assigned to someone else")
    return Eligibility(True)


def local_midnight(d: date, tz: ZoneInfo) -> datetime:
    return datetime.combine(d, time(0), tzinfo=tz)


def build_plannable(
    task: TodoistTask,
    estimate: Estimate,
    remaining_minutes: int,
    settings: Settings,
    now: datetime,
    blocked_dates: set[date],
    hour_preference: tuple[float, ...] | None = None,
) -> PlannableTask:
    sched = settings.scheduling
    tz = settings.tz
    fixed_start = None
    earliest_start = None
    due_date = task.due_date

    if task.due_datetime and sched.respect_due_times and task.due_datetime > now:
        fixed_start = task.due_datetime
    # Recurring tasks are always planned on/after their (next) due date – otherwise
    # completing an occurrence would immediately schedule the next one for today.
    start_date_mode = sched.due_date_mode is DueDateMode.START_DATE or task.due_is_recurring
    if start_date_mode and task.due_date:
        # Not before the due date – but the date still drives urgency, so overdue tasks and
        # tasks due today are placed before ones that only became available later.
        earliest_start = task.due_datetime or local_midnight(task.due_date, tz)
    elif sched.due_date_mode is DueDateMode.IGNORE:
        due_date = None

    return PlannableTask(
        task_id=task.id,
        title=task.content,
        duration_minutes=remaining_minutes,
        priority=task.priority,
        due_date=due_date,
        deadline=task.deadline,
        earliest_start=earliest_start,
        fixed_start=fixed_start,
        splittable=sched.allow_splitting and fixed_start is None,
        labels=list(task.labels),
        order_hint=task.child_order,
        blocked_dates=blocked_dates,
        estimated=estimate.source not in ("todoist",),
        hour_preference=hour_preference,
    )


def event_text(
    task: TodoistTask,
    *,
    project_name: str | None,
    estimate: Estimate | None,
    chunk_index: int,
    chunk_count: int,
    extra: str | None = None,
    remaining_note: str | None = None,
    link_note: str | None = None,
    due_date_slip: date | None = None,
    mark_late_blocks: bool = True,
) -> tuple[str, str]:
    """Return (summary, description) for a calendar block."""
    summary = task.content.strip() or "(untitled task)"
    if chunk_count > 1:
        summary = f"{summary} ({chunk_index + 1}/{chunk_count})"
    lines = [f"Todoist: {task.url}"]
    if project_name:
        lines.append(f"Project: {project_name}")
    lines.append(f"Priority: {PRIORITY_LABELS.get(task.priority, task.priority)}")
    if task.deadline:
        lines.append(f"Deadline: {task.deadline.isoformat()}")
    if task.due_string or task.due_date:
        lines.append(f"Due: {task.due_string or task.due_date}")
    if due_date_slip is not None:
        lines.append(f"⚠ After due date ({due_date_slip:%a %Y-%m-%d}).")
        if mark_late_blocks:
            summary = f"⚠ {summary}"
    if estimate:
        source = "AI estimate" if estimate.source == "ai" else estimate.source
        if estimate.adjustment:
            source += f", ×{estimate.adjustment:g} from your history"
        line = f"Estimated duration: {estimate.minutes} min ({source})"
        if estimate.category:
            line += f" · {estimate.category}"
        lines.append(line)
    if remaining_note:
        lines.append(remaining_note)
    if link_note:
        lines.append(link_note)
    if task.description.strip():
        desc = task.description.strip()
        lines += ["", desc[:2000] + ("…" if len(desc) > 2000 else "")]
    if extra:
        lines += ["", extra]
    lines += [
        "",
        "— Planned by autoscheduler. Drag this event to pin it; delete it to skip it.",
    ]
    return summary, "\n".join(lines)


def make_draft(
    *,
    uid: str,
    task: TodoistTask,
    interval: Interval,
    timezone: str,
    chunk_index: int,
    chunk_count: int,
    project_name: str | None,
    estimate: Estimate | None,
    extra: str | None = None,
    remaining_note: str | None = None,
    link_note: str | None = None,
    due_date_slip: date | None = None,
    mark_late_blocks: bool = True,
) -> EventDraft:
    summary, description = event_text(
        task,
        project_name=project_name,
        estimate=estimate,
        chunk_index=chunk_index,
        chunk_count=chunk_count,
        extra=extra,
        remaining_note=remaining_note,
        link_note=link_note,
        due_date_slip=due_date_slip,
        mark_late_blocks=mark_late_blocks,
    )
    return EventDraft(
        uid=uid,
        task_id=task.id,
        chunk_index=chunk_index,
        chunk_count=chunk_count,
        summary=summary,
        description=description,
        url=task.url,
        interval=interval,
        content_hash=event_content_hash(summary, description, task.url, timezone),
    )
