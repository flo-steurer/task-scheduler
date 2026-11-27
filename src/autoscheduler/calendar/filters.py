"""Decide which events from the user's calendars actually block time."""

from __future__ import annotations

import re
from functools import lru_cache

from ..config import CalendarConfig
from ..domain import BusyEvent


@lru_cache(maxsize=256)
def _pattern(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern, re.IGNORECASE)


def ignore_reason(event: BusyEvent, cfg: CalendarConfig) -> str | None:
    """Return why ``event`` does not block time, or ``None`` if it does."""
    if event.all_day and not cfg.all_day_events_block:
        return "all-day"
    if event.transparent and not cfg.transparent_events_block:
        return "shown as free"
    if event.tentative and not cfg.tentative_events_block:
        return "tentative"
    if event.interval.end <= event.interval.start:
        return "no duration"  # point-in-time markers such as "registration opens"

    rule = cfg.calendar_rules.get(event.calendar)
    patterns = list(cfg.ignore_event_titles) + (rule.ignore_titles if rule else [])
    for pattern in patterns:
        if _pattern(pattern).search(event.summary):
            return f"title matches {pattern!r}"

    max_hours = cfg.ignore_events_longer_than_hours
    if rule and rule.ignore_longer_than_hours is not None:
        max_hours = rule.ignore_longer_than_hours
    if not event.all_day and max_hours is not None:
        hours = (event.interval.end - event.interval.start).total_seconds() / 3600
        if hours > max_hours:
            return f"longer than {max_hours:g} h"
    return None
