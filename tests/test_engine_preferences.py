from dataclasses import replace
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import pytest

from autoscheduler.config import SchedulingConfig
from autoscheduler.domain import ExistingBlock, Interval, PlannableTask
from autoscheduler.engine import plan

VIENNA = ZoneInfo("Europe/Vienna")
MONDAY = date(2026, 2, 2)
TUESDAY = date(2026, 2, 3)
NOW = datetime(2026, 2, 2, 8, tzinfo=UTC)


def at(value: str) -> datetime:
    return datetime.fromisoformat(value)


def interval(start: str, end: str) -> Interval:
    return Interval(at(start), at(end))


def daytime(start: str, end: str) -> Interval:
    return interval(f"2026-02-02T{start}Z", f"2026-02-02T{end}Z")


def config(**overrides: object) -> SchedulingConfig:
    return SchedulingConfig.model_validate(
        {
            "breaks": [],
            "lead_time_minutes": 0,
            "gap_between_tasks_minutes": 0,
            "buffer_before_events_minutes": 0,
            "buffer_after_events_minutes": 0,
            **overrides,
        }
    )


def preferred(*hours: int) -> tuple[float, ...]:
    return tuple(1.0 if hour in hours else -1.0 for hour in range(24))


def test_none_and_zero_strength_keep_earliest_result() -> None:
    task = PlannableTask("a", "Task", 30)
    baseline = plan([task], [], [], config(preference_strength_minutes=0), VIENNA, NOW)
    assert baseline.placements[0].interval == daytime("08:00", "08:30")
    assert plan([task], [], [], config(), VIENNA, NOW) == baseline
    task = replace(task, hour_preference=preferred(13))
    assert plan([task], [], [], config(preference_strength_minutes=0), VIENNA, NOW) == baseline


@pytest.mark.parametrize(("hour", "start"), [(10, "09:00"), (13, "12:00")])
def test_same_day_preference(hour: int, start: str) -> None:
    task = PlannableTask("a", "Task", 30, hour_preference=preferred(hour))
    cfg = config(preference_strength_minutes=180, preference_max_shift_days=0)
    result = plan([task], [], [], cfg, VIENNA, NOW)
    assert result.placements[0].interval.start == at(f"2026-02-02T{start}Z")
    assert result == plan([task], [], [], cfg, VIENNA, NOW)


@pytest.mark.parametrize(
    ("days", "task_dates", "start"),
    [
        (0, {}, "2026-02-02T12:00Z"),
        (1, {}, "2026-02-03T08:00Z"),
        (1, {"blocked_dates": {TUESDAY}}, "2026-02-02T12:00Z"),
        (2, {"blocked_dates": {TUESDAY}}, "2026-02-04T08:00Z"),
        (1, {"deadline": MONDAY}, "2026-02-02T12:00Z"),
        (1, {"deadline": date(2026, 2, 1)}, "2026-02-02T12:00Z"),
        (1, {"due_date": MONDAY}, "2026-02-02T12:00Z"),
        (2, {"due_date": TUESDAY, "blocked_dates": {TUESDAY}}, "2026-02-02T12:00Z"),
        (2, {"deadline": TUESDAY, "blocked_dates": {TUESDAY}}, "2026-02-02T12:00Z"),
    ],
)
def test_shift_window(days: int, task_dates: dict, start: str) -> None:
    task = PlannableTask("a", "Task", 30, hour_preference=preferred(9), **task_dates)
    cfg = config(preference_strength_minutes=450, preference_max_shift_days=days)
    result = plan([task], [], [], cfg, VIENNA, at("2026-02-02T12:00Z"))
    assert result.placements[0].interval.start == at(start)


def test_skipped_busy_time_does_not_add_delay_and_ties_keep_first_start() -> None:
    task = PlannableTask("a", "Task", 30, hour_preference=preferred(13))
    busy = [daytime("08:30", "12:00")]
    tied = plan([task], busy, [], config(preference_strength_minutes=15), VIENNA, NOW)
    shifted = plan([task], busy, [], config(preference_strength_minutes=16), VIENNA, NOW)
    assert tied.placements[0].interval == daytime("08:00", "08:30")
    assert shifted.placements[0].interval == daytime("12:00", "12:30")


def test_preferred_chunks_respect_capacity_and_gap() -> None:
    task = PlannableTask("a", "Task", 90, hour_preference=preferred(13, 14))
    cfg = config(
        preference_strength_minutes=300,
        gap_between_tasks_minutes=10,
        max_block_minutes=30,
        weekday_capacity_minutes={"mon": 60},
    )
    result = plan([task], [], [], cfg, VIENNA, NOW)
    assert [block.interval for block in result.placements[:2]] == [
        daytime("12:00", "12:30"),
        daytime("12:40", "13:10"),
    ]
    assert result.placements[2].interval.start == at("2026-02-03T12:00Z")
    assert not result.unscheduled


def test_existing_and_fixed_blocks_keep_their_times() -> None:
    preferred_task = PlannableTask("a", "Task", 30, hour_preference=preferred(13))
    fixed_task = replace(preferred_task, task_id="b", fixed_start=at("2026-02-02T09:00Z"))
    existing = ExistingBlock(42, "a", 0, daytime("08:00", "08:30"), False)
    result = plan(
        [preferred_task, fixed_task],
        [],
        [existing],
        config(preference_strength_minutes=400),
        VIENNA,
        NOW,
    )
    assert result.placements[0].reused_block_id == 42
    assert [block.interval for block in result.placements] == [
        existing.interval,
        daytime("09:00", "09:30"),
    ]


@pytest.mark.parametrize(
    ("now", "hour", "expected"),
    [
        ("2026-03-29T00:30Z", 3, "2026-03-29T01:00Z"),
        ("2026-10-25T00:50Z", 2, "2026-10-25T00:50Z"),
    ],
)
def test_minute_weighting_across_dst(now: str, hour: int, expected: str) -> None:
    task = PlannableTask("a", "Task", 30, hour_preference=preferred(hour))
    cfg = config(working_hours={"sun": "01:00-05:00"}, preference_strength_minutes=100)
    result = plan([task], [], [], cfg, VIENNA, at(now))
    assert result.placements[0].interval.start == at(expected)
