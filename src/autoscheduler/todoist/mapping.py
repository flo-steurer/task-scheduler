"""Convert Todoist Sync API resources to scheduler domain objects."""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..domain import TodoistTask
from ..ports import ProjectInfo

logger = logging.getLogger(__name__)

# A day of estimated work represents eight working hours.
DAY_DURATION_MINUTES = 480


def _optional_id(value: object) -> str | None:
    return None if value is None else str(value)


def _as_int(value: object, default: int) -> int:
    if isinstance(value, (int, str)):
        try:
            return int(value)
        except ValueError:
            pass
    return default


def _parse_date(value: object) -> date | None:
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    return None


def _parse_timestamp(value: object) -> datetime | None:
    if isinstance(value, str):
        try:
            timestamp = datetime.fromisoformat(value)
            if timestamp.tzinfo is None:
                timestamp = timestamp.replace(tzinfo=UTC)
            return timestamp.astimezone(UTC)
        except (ValueError, OverflowError):
            pass
    return None


def _due_timezone(name: object, fallback: ZoneInfo) -> ZoneInfo:
    if isinstance(name, str) and name:
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            pass
    return fallback


def _parse_due(due: dict, tz: ZoneInfo) -> tuple[date, datetime | None]:
    value = due.get("date")
    if not isinstance(value, str):
        raise ValueError("expected a due date string")

    all_day = _parse_date(value)
    if all_day is not None:
        return all_day, None

    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None:
        # ZoneInfo's default fold uses the earlier occurrence during a fall overlap
        # and the pre-transition offset during a spring gap (shifting the time forward).
        return moment.date(), moment.replace(tzinfo=tz).astimezone(UTC)

    local_tz = _due_timezone(due.get("timezone"), tz)
    return moment.astimezone(local_tz).date(), moment.astimezone(UTC)


def _duration_minutes(duration: object) -> int | None:
    if isinstance(duration, dict):
        amount = duration.get("amount")
        if type(amount) is int:
            match duration.get("unit"):
                case "minute":
                    return amount
                case "day":
                    return amount * DAY_DURATION_MINUTES
    return None


def item_to_task(item: dict, tz: ZoneInfo) -> TodoistTask:
    """Map a task snapshot, including completed tasks and deletion records."""
    deadline = item.get("deadline")
    task = TodoistTask(
        id=_optional_id(item.get("id")) or "",
        content=item.get("content") or "",
        description=item.get("description") or "",
        project_id=_optional_id(item.get("project_id")),
        section_id=_optional_id(item.get("section_id")),
        parent_id=_optional_id(item.get("parent_id")),
        labels=list(item.get("labels") or []),
        priority=_as_int(item.get("priority"), 1),
        deadline=_parse_date(deadline.get("date")) if isinstance(deadline, dict) else None,
        duration_minutes=_duration_minutes(item.get("duration")),
        responsible_uid=_optional_id(item.get("responsible_uid")),
        checked=bool(item.get("checked")),
        is_deleted=bool(item.get("is_deleted")),
        added_at=_parse_timestamp(item.get("added_at")),
        updated_at=_parse_timestamp(item.get("updated_at")),
        completed_at=_parse_timestamp(item.get("completed_at")),
        child_order=_as_int(item.get("child_order"), 0),
    )

    due = item.get("due")
    if due is not None:
        try:
            if not isinstance(due, dict):
                raise ValueError("expected a due object")
            task.due_date, task.due_datetime = _parse_due(due, tz)
        except (ValueError, OverflowError):
            logger.warning("Ignoring malformed Todoist due date for task %s", task.id)
        else:
            task.due_string = due.get("string")
            task.due_is_recurring = bool(due.get("is_recurring"))
    return task


def project_from_json(p: dict) -> ProjectInfo:
    return ProjectInfo(
        id=_optional_id(p.get("id")) or "",
        name=p.get("name") or "",
        is_deleted=bool(p.get("is_deleted")),
    )
