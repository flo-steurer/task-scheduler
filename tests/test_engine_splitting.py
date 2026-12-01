from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

from autoscheduler.config import SchedulingConfig
from autoscheduler.domain import Interval, PlannableTask
from autoscheduler.engine import plan

VIENNA = ZoneInfo("Europe/Vienna")
NOW = datetime(2026, 2, 2, 8, tzinfo=UTC)  # Monday 09:00 local


def local(day: int, hm: str) -> datetime:
    hour, minute = map(int, hm.split(":"))
    return datetime(2026, 2, day, hour, minute, tzinfo=VIENNA)


def busy(day: int, start: str, end: str) -> Interval:
    return Interval(local(day, start), local(day, end))


def config(**overrides: object) -> SchedulingConfig:
    return SchedulingConfig.model_validate(
        {
            "breaks": [],
            "lead_time_minutes": 0,
            "gap_between_tasks_minutes": 0,
            "buffer_before_events_minutes": 0,
            "buffer_after_events_minutes": 0,
            "granularity_minutes": 15,
            "min_block_minutes": 15,
            "max_block_minutes": 90,
            **overrides,
        }
    )


def blocks(result) -> list[tuple[datetime, datetime]]:
    return [
        (p.interval.start.astimezone(VIENNA), p.interval.end.astimezone(VIENNA))
        for p in result.placements
    ]


# 09:00–09:15 free, then a meeting until 10:00, then free until 17:00.
GAP = [busy(2, "09:15", "10:00")]


def test_waits_for_a_whole_slot_instead_of_a_fragment() -> None:
    task = PlannableTask("a", "Task", 60)
    result = plan([task], GAP, [], config(), VIENNA, NOW)
    assert blocks(result) == [(local(2, "10:00"), local(2, "11:00"))]


def test_zero_penalty_fills_gaps_greedily() -> None:
    task = PlannableTask("a", "Task", 60)
    result = plan([task], GAP, [], config(split_penalty_minutes=0), VIENNA, NOW)
    assert blocks(result) == [
        (local(2, "09:00"), local(2, "09:15")),
        (local(2, "10:00"), local(2, "10:45")),
    ]


def test_splits_when_the_wait_would_skip_too_much_free_time() -> None:
    # The wait is measured in free working time skipped (meetings do not count):
    # 09:00–09:15 and 10:00–10:30 are too short; the first whole hour starts at 11:00, 45 free
    # minutes later. Splitting would give three pieces (15 + 30 + 15), i.e. two extra ones.
    events = [busy(2, "09:15", "10:00"), busy(2, "10:30", "11:00")]
    task = PlannableTask("a", "Task", 60)
    result = plan([task], events, [], config(split_penalty_minutes=20), VIENNA, NOW)
    # Splitting is worth it, but into two halves rather than three pieces.
    assert blocks(result) == [
        (local(2, "10:00"), local(2, "10:30")),
        (local(2, "11:00"), local(2, "11:30")),
    ]
    result = plan([task], events, [], config(split_penalty_minutes=50), VIENNA, NOW)
    assert blocks(result) == [(local(2, "11:00"), local(2, "12:00"))]


def test_task_longer_than_max_block_is_still_split_into_full_blocks() -> None:
    task = PlannableTask("a", "Task", 180)
    result = plan([task], [], [], config(), VIENNA, NOW)
    assert [end - start for start, end in blocks(result)] == [
        (local(2, "10:30") - local(2, "09:00")),
        (local(2, "10:30") - local(2, "09:00")),
    ]


def test_does_not_wait_past_the_due_date() -> None:
    # Due today: only 15 min before the meeting and 30 min after it today.
    events = [busy(2, "09:15", "16:30")]
    task = PlannableTask("a", "Task", 45, due_date=date(2026, 2, 2))
    result = plan([task], events, [], config(), VIENNA, NOW)
    assert all(start.date() == date(2026, 2, 2) for start, _ in blocks(result))
    assert sum((end - start).seconds // 60 for start, end in blocks(result)) == 45


def test_unsplittable_tasks_are_unaffected() -> None:
    task = PlannableTask("a", "Task", 60)
    result = plan([task], GAP, [], config(allow_splitting=False), VIENNA, NOW)
    assert blocks(result) == [(local(2, "10:00"), local(2, "11:00"))]


def test_long_task_is_split_evenly_not_into_a_full_block_and_a_small_rest() -> None:
    cfg = config(max_block_minutes=120, granularity_minutes=5, gap_between_tasks_minutes=5)
    result = plan([PlannableTask("a", "Task", 135)], [], [], cfg, VIENNA, NOW)
    assert [end - start for start, end in blocks(result)] == [
        local(2, "10:10") - local(2, "09:00"),  # 70 min
        local(2, "10:05") - local(2, "09:00"),  # 65 min
    ]


def test_split_penalty_counts_every_extra_piece() -> None:
    # Gaps of 15 + 30 + 15 minutes before a free afternoon: filling them would cut the hour into
    # three pieces. That is two splits, so waiting (60 free minutes) beats 2 × 35 – charging
    # the penalty only once (35) would have split it.
    events = [busy(2, "09:15", "10:00"), busy(2, "10:30", "11:00"), busy(2, "11:15", "13:00")]
    task = PlannableTask("a", "Task", 60)
    result = plan([task], events, [], config(split_penalty_minutes=35), VIENNA, NOW)
    assert blocks(result) == [(local(2, "13:00"), local(2, "14:00"))]
