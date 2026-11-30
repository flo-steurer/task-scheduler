"""``due_date_mode: target_date`` – plan on the due date, earlier if needed, later as a last resort."""

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from autoscheduler.config import SchedulingConfig
from autoscheduler.domain import ExistingBlock, Interval, PlannableTask
from autoscheduler.engine import plan

VIENNA = ZoneInfo("Europe/Vienna")
NOW = datetime(2026, 2, 2, 8, tzinfo=UTC)  # Monday 09:00 local
MONDAY = date(2026, 2, 2)


def local(day: date, hm: str) -> datetime:
    hour, minute = map(int, hm.split(":"))
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=VIENNA)


def config(**overrides: object) -> SchedulingConfig:
    return SchedulingConfig.model_validate(
        {
            "working_hours": {d: ["09:00-17:00"] for d in ("mon", "tue", "wed", "thu", "fri")},
            "breaks": [],
            "lead_time_minutes": 0,
            "gap_between_tasks_minutes": 0,
            "buffer_before_events_minutes": 0,
            "buffer_after_events_minutes": 0,
            "granularity_minutes": 15,
            "min_block_minutes": 15,
            "max_block_minutes": 120,
            "due_date_mode": "target_date",
            **overrides,
        }
    )


def days_of(result, task_id: str) -> list[date]:
    return [
        p.interval.start.astimezone(VIENNA).date()
        for p in result.placements
        if p.task_id == task_id
    ]


def whole_day(day: date) -> Interval:
    return Interval(local(day, "09:00"), local(day, "17:00"))


THU = MONDAY + timedelta(days=3)
FRI = MONDAY + timedelta(days=4)


def test_planned_on_the_due_date_not_today() -> None:
    task = PlannableTask("a", "Task", 60, due_date=THU)
    result = plan([task], [], [], config(), VIENNA, NOW)
    assert days_of(result, "a") == [THU]
    assert result.placements[0].interval.start == local(THU, "09:00")
    assert result.due_date_slips == {}


def test_soft_deadline_mode_still_plans_as_early_as_possible() -> None:
    task = PlannableTask("a", "Task", 60, due_date=THU)
    result = plan([task], [], [], config(due_date_mode="soft_deadline"), VIENNA, NOW)
    assert days_of(result, "a") == [MONDAY]


def test_full_due_date_moves_to_the_closest_earlier_day() -> None:
    task = PlannableTask("a", "Task", 60, due_date=THU)
    result = plan([task], [whole_day(THU)], [], config(), VIENNA, NOW)
    assert days_of(result, "a") == [THU - timedelta(days=1)]
    assert result.due_date_slips == {}


@pytest.mark.parametrize(
    ("mode", "slips"),
    [
        ("target_date", {"a": THU}),
        ("soft_deadline", {"a": THU}),
        ("start_date", {"a": THU}),
        ("ignore", {}),
    ],
)
def test_unavailable_due_date_is_reported_by_mode(mode, slips) -> None:
    task = PlannableTask("a", "Task", 60, due_date=THU)
    busy = [whole_day(MONDAY + timedelta(days=d)) for d in range(4)]
    result = plan([task], busy, [], config(due_date_mode=mode), VIENNA, NOW)
    assert days_of(result, "a") == [FRI]
    assert result.due_date_slips == slips
    assert result.deadline_misses == {}


def test_placement_after_due_day_is_checked_in_local_time() -> None:
    tuesday = MONDAY + timedelta(days=1)
    task = PlannableTask("a", "Task", 30, due_date=MONDAY)
    cfg = config(working_hours={"tue": ["00:00-01:00"]})
    result = plan([task], [], [], cfg, VIENNA, NOW)
    assert days_of(result, "a") == [tuesday]
    assert result.placements[0].interval.end.date() == MONDAY  # UTC is still Monday
    assert result.due_date_slips == {"a": MONDAY}

    # The due date has already passed in Vienna even though it is still Monday in UTC.
    result = plan([task], [], [], cfg, VIENNA, local(tuesday, "00:00"))
    assert days_of(result, "a") == [tuesday]
    assert result.due_date_slips == {}


def test_fixed_start_after_due_date_does_not_count_as_a_slip() -> None:
    task = PlannableTask("a", "Task", 60, due_date=THU, fixed_start=local(FRI, "10:00"))
    result = plan([task], [], [], config(), VIENNA, NOW)
    assert days_of(result, "a") == [FRI]
    assert result.due_date_slips == {}


def test_whole_block_on_an_earlier_day_beats_splitting_the_due_date() -> None:
    # Only 30 minutes free on Thursday: do the hour on Wednesday instead of 30 + 30.
    busy = [Interval(local(THU, "09:30"), local(THU, "17:00"))]
    task = PlannableTask("a", "Task", 60, due_date=THU)
    result = plan([task], busy, [], config(), VIENNA, NOW)
    assert days_of(result, "a") == [THU - timedelta(days=1)]


def test_overdue_task_targets_today() -> None:
    task = PlannableTask("a", "Task", 60, due_date=MONDAY - timedelta(days=3))
    result = plan([task], [], [], config(), VIENNA, NOW)
    assert days_of(result, "a") == [MONDAY]
    assert result.due_date_slips == {}


def test_earlier_deadline_or_event_wins_over_the_due_date() -> None:
    by_deadline = PlannableTask("a", "Task", 60, due_date=FRI, deadline=THU - timedelta(days=1))
    before_event = PlannableTask("b", "Prep", 60, due_date=FRI, latest_end=local(THU, "12:00"))
    result = plan([by_deadline, before_event], [], [], config(), VIENNA, NOW)
    assert days_of(result, "a") == [THU - timedelta(days=1)]
    assert days_of(result, "b") == [THU]
    assert result.placements[-1].interval.end <= local(THU, "12:00")


def test_block_on_an_earlier_day_returns_to_the_due_date_when_it_has_room() -> None:
    task = PlannableTask("a", "Task", 60, due_date=THU)
    earlier = ExistingBlock(1, "a", 0, Interval(local(MONDAY, "10:00"), local(MONDAY, "11:00")), False)
    result = plan([task], [], [earlier], config(), VIENNA, NOW)
    assert days_of(result, "a") == [THU]
    on_target = ExistingBlock(1, "a", 0, Interval(local(THU, "14:00"), local(THU, "15:00")), False)
    result = plan([task], [], [on_target], config(), VIENNA, NOW)
    assert result.placements[0].reused_block_id == 1


def test_due_after_the_horizon_is_not_planned_yet() -> None:
    task = PlannableTask("a", "Task", 60, due_date=MONDAY + timedelta(days=30))
    result = plan([task], [], [], config(horizon_days=7), VIENNA, NOW)
    assert result.placements == []
    assert [u.task_id for u in result.unscheduled] == ["a"]
    assert result.due_date_slips == {}
