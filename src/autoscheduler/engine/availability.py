"""Convert local working hours and calendar exclusions into free UTC intervals."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from ..config import WEEKDAYS, BreakRule, SchedulingConfig, TimeRange
from ..domain import Interval

_DAY = timedelta(days=1)
_TICK = timedelta(microseconds=1)


def _midnight(day: date, tz: ZoneInfo) -> datetime:
    return datetime.combine(day, time.min, tzinfo=tz).astimezone(UTC)


def _utc(moment: datetime) -> datetime:
    if moment.utcoffset() is None:
        raise ValueError("Scheduling datetimes must be timezone-aware")
    return moment.astimezone(UTC)


def _utc_interval(interval: Interval) -> Interval:
    return Interval(_utc(interval.start), _utc(interval.end))


def _merge(intervals: Sequence[Interval]) -> list[Interval]:
    merged: list[Interval] = []
    for interval in sorted(intervals):
        if interval.start == interval.end:
            continue
        if merged and merged[-1].end >= interval.start:
            previous = merged[-1]
            merged[-1] = Interval(previous.start, max(previous.end, interval.end))
        else:
            merged.append(interval)
    return merged


def _subtract(intervals: Sequence[Interval], blockers: Sequence[Interval]) -> list[Interval]:
    """Subtract sorted, disjoint blockers from sorted, disjoint intervals."""
    remaining = []
    blocker_index = 0
    for interval in intervals:
        start = interval.start
        while blocker_index < len(blockers):
            blocker = blockers[blocker_index]
            if blocker.start >= interval.end:
                break
            if start < blocker.start:
                remaining.append(Interval(start, blocker.start))
            start = max(start, blocker.end)
            if start >= interval.end:
                break
            blocker_index += 1
        if start < interval.end:
            remaining.append(Interval(start, interval.end))
    return remaining


def _wall_ranges(
    day: date, ranges: Sequence[TimeRange | BreakRule], tz: ZoneInfo
) -> list[Interval]:
    """Map a day's wall-clock ranges to UTC, including both folds of repeated times."""
    if not ranges:
        return []
    day_start = _midnight(day, tz)
    day_end = _midnight(day + _DAY, tz)
    if day_start >= day_end:
        return []

    local_start = day_start.astimezone(tz)
    initial_offset = local_start.utcoffset()
    last_offset = (day_end - _TICK).astimezone(tz).utcoffset()
    if initial_offset == last_offset and local_start.time() == time.min:
        return [
            Interval(
                datetime.combine(day, rule.start, tzinfo=tz).astimezone(UTC),
                datetime.combine(day, rule.end, tzinfo=tz).astimezone(UTC),
            )
            for rule in ranges
            if rule.start < rule.end
        ]

    assert initial_offset is not None and last_offset is not None
    periods = [(day_start, day_end, initial_offset)]
    if initial_offset != last_offset:
        # Find the transition and interpret wall times separately under each offset.
        low, transition = day_start, day_end
        while transition - low > _TICK:
            middle = low + (transition - low) // 2
            if middle.astimezone(tz).utcoffset() == initial_offset:
                low = middle
            else:
                transition = middle
        periods = [(day_start, transition, initial_offset), (transition, day_end, last_offset)]

    intervals = []
    for start, end, offset in periods:
        for rule in ranges:
            rule_start = datetime.combine(day, rule.start, tzinfo=UTC) - offset
            rule_end = datetime.combine(day, rule.end, tzinfo=UTC) - offset
            clipped_start, clipped_end = max(start, rule_start), min(end, rule_end)
            if clipped_start < clipped_end:
                intervals.append(Interval(clipped_start, clipped_end))
    return intervals


def free_intervals(
    window: Interval,
    busy: Sequence[Interval],
    cfg: SchedulingConfig,
    tz: ZoneInfo,
    *,
    fixed: Sequence[Interval] = (),
) -> list[Interval]:
    """Return merged, sorted working time after removing exclusions from the window."""
    window = _utc_interval(window)
    before = timedelta(minutes=cfg.buffer_before_events_minutes)
    after = timedelta(minutes=cfg.buffer_after_events_minutes)
    gap = timedelta(minutes=cfg.gap_between_tasks_minutes)
    blockers = [Interval(event.start - before, event.end + after) for event in map(_utc_interval, busy)]
    blockers.extend(
        Interval(block.start - gap, block.end + gap) for block in map(_utc_interval, fixed)
    )

    working = []
    day = window.start.astimezone(tz).date()
    while _midnight(day, tz) < window.end:
        weekday = WEEKDAYS[day.weekday()]
        for interval in _wall_ranges(day, cfg.working_hours.get(weekday, []), tz):
            start, end = max(interval.start, window.start), min(interval.end, window.end)
            if start < end:
                working.append(Interval(start, end))
        breaks = [rule for rule in cfg.breaks if weekday in rule.days]
        blockers.extend(_wall_ranges(day, breaks, tz))
        day += _DAY
    return _subtract(_merge(working), _merge(blockers))
