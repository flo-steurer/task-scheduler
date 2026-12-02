from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import pytest

from autoscheduler.config import SchedulingConfig
from autoscheduler.domain import ExistingBlock, Interval, Placement, PlannableTask, UnscheduledTask
from autoscheduler.engine import plan

VIENNA = ZoneInfo("Europe/Vienna")
MONDAY = date(2026, 2, 2)
TUESDAY = date(2026, 2, 3)
NOW = datetime(2026, 2, 2, 8, tzinfo=UTC)
MONDAY_END = datetime(2026, 2, 2, 23, tzinfo=UTC)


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


def test_single_task_earliest_slot_and_utc_output() -> None:
    task = PlannableTask("a", "Task", 30)
    result = plan([task], [], [], config(), VIENNA, NOW)
    assert result.placements == [Placement("a", 0, daytime("08:00", "08:30"))]
    assert result.placements[0].interval.start.tzinfo is UTC
    assert result.placements[0].interval.end.tzinfo is UTC
    assert result.unscheduled == result.warnings == []


@pytest.mark.parametrize(
    ("now", "lead", "granularity", "hours", "expected"),
    [
        ("2026-02-02T09:02:01+01:00", 10, 5, "09:00-17:00", "2026-02-02T08:15Z"),
        ("2026-02-02T09:02:01+01:00", 0, 7, "09:00-17:00", "2026-02-02T08:06Z"),
        ("2026-03-29T01:59:30+01:00", 0, 5, "01:00-04:00", "2026-03-29T01:00Z"),
        ("2026-10-25T02:58:00+02:00", 0, 5, "01:00-04:00", "2026-10-25T01:00Z"),
    ],
)
def test_rounding_for_lead_time_and_dst(
    now: str, lead: int, granularity: int, hours: str, expected: str
) -> None:
    cfg = config(
        lead_time_minutes=lead,
        granularity_minutes=granularity,
        working_hours={"mon": hours, "sun": hours},
    )
    result = plan([PlannableTask("a", "Task", 20)], [], [], cfg, VIENNA, at(now))
    assert result.placements[0].interval.start == at(expected)


def test_earliest_start_and_blocked_dates() -> None:
    earliest = at("2026-02-02T13:06:01+01:00")
    tasks = [
        PlannableTask("a", "First", 30, earliest_start=earliest),
        PlannableTask("b", "Second", 30, earliest_start=earliest, blocked_dates={MONDAY}),
    ]
    result = plan(tasks, [], [], config(), VIENNA, NOW)
    assert result.placements == [
        Placement("a", 0, daytime("12:10", "12:40")),
        Placement("b", 0, interval("2026-02-03T08:00Z", "2026-02-03T08:30Z")),
    ]


def test_daily_and_weekday_capacity_plus_gaps() -> None:
    tasks = [
        PlannableTask("a", "First", 35),
        PlannableTask("b", "Second", 15),
        PlannableTask("c", "Third", 25),
    ]
    cfg = config(
        daily_capacity_minutes=25,
        weekday_capacity_minutes={"mon": 60},
        gap_between_tasks_minutes=7,
    )
    result = plan(tasks, [], [], cfg, VIENNA, NOW)
    assert result.placements == [
        Placement("a", 0, daytime("08:00", "08:35")),
        Placement("b", 0, daytime("08:45", "09:00")),
        Placement("c", 0, interval("2026-02-03T08:00Z", "2026-02-03T08:25Z")),
    ]


def test_fixed_blocks_consume_capacity_on_both_sides_of_local_midnight() -> None:
    fixed = [interval("2026-02-02T23:45+01:00", "2026-02-03T00:15+01:00")]
    tasks = [PlannableTask("a", "First", 30), PlannableTask("b", "Second", 30)]
    cfg = config(daily_capacity_minutes=45, weekday_capacity_minutes={"mon": 44}, allow_splitting=False)
    result = plan(tasks, [], [], cfg, VIENNA, NOW, fixed=fixed)
    assert [p.interval.start for p in result.placements] == [
        at("2026-02-03T08:00Z"),
        at("2026-02-04T08:00Z"),
    ]


def test_fixed_blocks_enforce_gap_and_use_elapsed_minutes_across_dst() -> None:
    fixed = [interval("2026-03-29T01:30+01:00", "2026-03-29T03:15+02:00")]
    cfg = config(
        working_hours={"sun": "01:00-05:00"},
        weekday_capacity_minutes={"sun": 75},
        gap_between_tasks_minutes=5,
        allow_splitting=False,
    )
    result = plan(
        [PlannableTask("a", "Task", 30)], [], [], cfg, VIENNA, at("2026-03-29T01:00+01:00"),
        fixed=fixed,
    )
    assert result.placements == [
        Placement("a", 0, interval("2026-03-29T01:20Z", "2026-03-29T01:50Z"))
    ]


@pytest.mark.parametrize(
    ("duration", "min_block", "max_block", "expected"),
    # Long tasks are split into even parts, not full blocks plus a small rest.
    [(200, 30, 90, [70, 65, 65]), (105, 35, 40, [35, 35, 35]), (101, 30, 90, [55, 46])],
)
def test_splitting_preserves_minimum_and_total_duration(
    duration: int, min_block: int, max_block: int, expected: list[int]
) -> None:
    task = PlannableTask("a", "Task", duration)
    cfg = config(min_block_minutes=min_block, max_block_minutes=max_block, gap_between_tasks_minutes=5)
    result = plan([task], [], [], cfg, VIENNA, NOW)
    assert [chunk.interval.minutes for chunk in result.placements] == expected
    assert [chunk.chunk_index for chunk in result.placements] == list(range(len(expected)))
    for first, second in zip(result.placements, result.placements[1:], strict=False):
        assert (second.interval.start - first.interval.end).total_seconds() == 300
    assert not result.unscheduled


@pytest.mark.parametrize(("allow_splitting", "splittable"), [(True, False), (False, True)])
def test_nonsplittable_tasks_can_exceed_max_block(allow_splitting: bool, splittable: bool) -> None:
    cfg = config(allow_splitting=allow_splitting, min_block_minutes=30, max_block_minutes=90)
    task = PlannableTask("a", "Task", 200, splittable=splittable)
    busy = [daytime("10:00", "10:30")]
    result = plan([task], busy, [], cfg, VIENNA, NOW)
    assert result.placements == [Placement("a", 0, daytime("10:30", "13:50"))]


def test_task_shorter_than_minimum_is_one_exact_block() -> None:
    result = plan([PlannableTask("a", "Task", 7)], [], [], config(), VIENNA, NOW)
    assert result.placements == [Placement("a", 0, daytime("08:00", "08:07"))]


def test_deadline_miss_falls_back_to_earliest_feasible_time() -> None:
    task = PlannableTask("a", "Task", 55, deadline=MONDAY)
    cfg = config(min_block_minutes=30, daily_capacity_minutes=45)
    result = plan([task], [], [], cfg, VIENNA, NOW)
    assert result.placements == []
    assert result.unscheduled[0].task_id == "a"
    assert result.deadline_misses == {"a": MONDAY}
    assert any("deadline" in warning for warning in result.warnings)

    result = plan([task], [daytime("08:00", "16:00")], [], config(), VIENNA, NOW)
    assert result.placements == [
        Placement("a", 0, interval("2026-02-03T08:00Z", "2026-02-03T08:55Z"))
    ]
    assert result.deadline_misses == {"a": MONDAY}
    assert not result.unscheduled


def test_deadline_ends_at_next_local_midnight_and_default_horizon_includes_tomorrow() -> None:
    tasks = [
        PlannableTask("a", "On deadline", 30, fixed_start=at("2026-02-02T23:30+01:00"), deadline=MONDAY),
        PlannableTask("b", "After deadline", 30, fixed_start=at("2026-02-02T23:31+01:00"), deadline=MONDAY),
        PlannableTask("c", "Last day", 30, fixed_start=at("2026-02-03T23:30+01:00"), deadline=TUESDAY),
        PlannableTask("d", "Outside", 30, fixed_start=at("2026-02-04T00:00+01:00")),
    ]
    result = plan(tasks, [], [], config(horizon_days=1), VIENNA, NOW)
    assert [p.task_id for p in result.placements] == ["a", "b", "c"]
    assert result.deadline_misses == {"b": MONDAY}
    assert result.unscheduled == [
        UnscheduledTask("d", "Fixed-start block falls outside the scheduling horizon.")
    ]


def test_future_fixed_start_overrides_working_hours_lead_and_alignment_with_overlap_warning() -> None:
    tasks = [
        PlannableTask("a", "Fixed", 40, fixed_start=at("2026-02-02T07:43Z")),
        PlannableTask("b", "Normal", 20, priority=4),
    ]
    cfg = config(
        daily_capacity_minutes=60,
        max_block_minutes=30,
        lead_time_minutes=45,
        gap_between_tasks_minutes=5,
    )
    result = plan(
        tasks, [daytime("07:50", "08:00")], [], cfg, VIENNA, at("2026-02-02T07:40Z")
    )
    assert result.placements == [
        Placement("a", 0, daytime("07:43", "08:23")),
        Placement("b", 0, daytime("08:30", "08:50")),
    ]
    assert len(result.warnings) == 1
    assert "overlaps" in result.warnings[0]


def test_past_fixed_start_falls_back_to_normal_placement() -> None:
    task = PlannableTask("a", "Task", 30, fixed_start=at("2026-02-02T07:59Z"))
    result = plan([task], [], [], config(), VIENNA, NOW)
    assert result.placements == [Placement("a", 0, daytime("08:00", "08:30"))]


def test_fixed_start_counts_toward_capacity_even_outside_working_hours() -> None:
    tasks = [
        PlannableTask("a", "Fixed", 50, fixed_start=at("2026-02-02T16:30Z")),
        PlannableTask("b", "Normal", 30, priority=4, splittable=False),
    ]
    result = plan(tasks, [], [], config(daily_capacity_minutes=60), VIENNA, NOW)
    assert result.placements == [
        Placement("a", 0, daytime("16:30", "17:20")),
        Placement("b", 0, interval("2026-02-03T08:00Z", "2026-02-03T08:30Z")),
    ]


def test_priority_under_scarcity_and_meaningful_unscheduled_reason() -> None:
    tasks = [PlannableTask("low", "Low", 30), PlannableTask("high", "High", 30, priority=4)]
    result = plan(tasks, [], [], config(), VIENNA, NOW, horizon_end=at("2026-02-02T08:30Z"))
    assert result.placements == [Placement("high", 0, daytime("08:00", "08:30"))]
    assert len(result.unscheduled) == 1
    assert result.unscheduled[0].task_id == "low"
    assert result.unscheduled[0].scheduled_minutes == 0
    assert "eligible time" in result.unscheduled[0].reason


def test_score_ties_use_deadline_due_order_hint_then_id() -> None:
    early, late = date(2026, 3, 1), date(2026, 3, 2)
    tasks = [
        PlannableTask("no-date", "No date", 15, order_hint=-1),
        PlannableTask("z", "By order", 15, deadline=early, due_date=early, order_hint=-1),
        PlannableTask("b", "Later ID", 15, deadline=early, due_date=early),
        PlannableTask("a", "Earlier ID", 15, deadline=early, due_date=early),
        PlannableTask("due", "Later due", 15, deadline=early, due_date=late),
        PlannableTask("deadline", "Later deadline", 15, deadline=late, due_date=early),
    ]
    result = plan(tasks, [], [], config(), VIENNA, NOW)
    assert [p.task_id for p in result.placements] == ["z", "a", "b", "due", "deadline", "no-date"]


def test_partial_placement_keeps_scheduled_minutes_when_horizon_is_too_short() -> None:
    task = PlannableTask("a", "Task", 120, deadline=MONDAY)
    result = plan([task], [], [], config(), VIENNA, NOW, horizon_end=at("2026-02-02T09:00Z"))
    assert result.placements == [Placement("a", 0, daytime("08:00", "09:00"))]
    assert result.unscheduled[0].scheduled_minutes == 60
    assert "remaining minutes" in result.unscheduled[0].reason
    assert result.deadline_misses == {"a": MONDAY}


def test_stable_reuse_keeps_existing_block_and_reindexes_chronologically() -> None:
    task = PlannableTask("a", "Task", 120)
    saved = ExistingBlock(8, "a", 0, daytime("10:00", "11:30"), locked=False)
    result = plan([task], [], [saved], config(max_block_minutes=90), VIENNA, NOW)
    assert result.placements == [
        Placement("a", 0, daytime("08:00", "08:30")),
        Placement("a", 1, saved.interval, reused_block_id=8),
    ]


def test_undersized_block_is_replanned_instead_of_adding_a_fragment() -> None:
    # The task grew from 30 to 90 minutes (e.g. after a missed block): keeping the 30-minute
    # block would split the task, so it is planned afresh as one block.
    task = PlannableTask("a", "Task", 90)
    saved = ExistingBlock(8, "a", 0, daytime("10:00", "10:30"), locked=False)
    result = plan([task], [], [saved], config(), VIENNA, NOW)
    assert result.placements == [Placement("a", 0, daytime("08:00", "09:30"))]


@pytest.mark.parametrize("invalidated_by", ["busy", "locked", "disabled", "earliest", "blocked", "fixed"])
def test_reuse_requires_a_still_valid_and_eligible_block(invalidated_by: str) -> None:
    task = PlannableTask("a", "Task", 30)
    saved = ExistingBlock(8, "a", 0, daytime("10:00", "10:30"), locked=invalidated_by == "locked")
    cfg = config(stable_replanning=invalidated_by != "disabled", buffer_before_events_minutes=10)
    busy = [daytime("10:35", "11:00")] if invalidated_by == "busy" else []
    fixed = [daytime("10:25", "11:00")] if invalidated_by == "fixed" else []
    if invalidated_by == "earliest":
        task.earliest_start = at("2026-02-02T10:01Z")
    if invalidated_by == "blocked":
        task.blocked_dates.add(MONDAY)
    result = plan([task], busy, [saved], cfg, VIENNA, NOW, fixed=fixed)
    assert len(result.placements) == 1
    assert result.placements[0].reused_block_id is None
    assert result.placements[0].interval != saved.interval


def test_reuse_reserves_higher_scored_block_when_two_conflict() -> None:
    tasks = [PlannableTask("low", "Low", 30), PlannableTask("high", "High", 30, priority=4)]
    saved = [
        ExistingBlock(1, "low", 0, daytime("10:35", "11:05"), locked=False),
        ExistingBlock(2, "high", 0, daytime("10:00", "10:30"), locked=False),
    ]
    result = plan(tasks, [], saved, config(gap_between_tasks_minutes=10), VIENNA, NOW)
    assert result.placements == [
        Placement("low", 0, daytime("08:00", "08:30")),
        Placement("high", 0, daytime("10:00", "10:30"), reused_block_id=2),
    ]


def test_reuse_cannot_exceed_daily_capacity_or_run_past_the_deadline() -> None:
    task = PlannableTask("a", "Task", 30, deadline=TUESDAY)
    saved = [
        ExistingBlock(1, "a", 0, daytime("10:00", "10:30"), locked=False),
        ExistingBlock(
            2, "a", 0, interval("2026-02-04T08:00Z", "2026-02-04T08:30Z"), locked=False
        ),
    ]
    cfg = config(daily_capacity_minutes=30)
    result = plan([task], [], saved, cfg, VIENNA, NOW, fixed=[daytime("07:00", "07:30")])
    assert result.placements == [
        Placement("a", 0, interval("2026-02-03T08:00Z", "2026-02-03T08:30Z"))
    ]
    assert not result.deadline_misses


def test_low_scored_reuse_does_not_split_a_higher_scored_task() -> None:
    # The low task's old block sits in the middle of the only stretch that fits the high task
    # whole. Keeping it would cut the high task into pieces, so the low block moves instead.
    cfg = config(working_hours={"mon": "09:00-11:00", "tue": "09:00-11:00"})
    tasks = [PlannableTask("low", "Low", 30), PlannableTask("high", "High", 60, priority=4)]
    saved = ExistingBlock(1, "low", 0, daytime("08:30", "09:00"), locked=False)
    busy = [daytime("09:30", "10:00")]
    result = plan(tasks, busy, [saved], cfg, VIENNA, NOW)
    assert result.placements == [
        Placement("high", 0, daytime("08:00", "09:00")),
        Placement("low", 0, daytime("09:00", "09:30")),
    ]


def test_low_scored_reuse_moves_only_when_a_higher_scored_task_needs_the_room() -> None:
    cfg = config(working_hours={"mon": "09:00-10:00", "tue": "09:00-11:00"})
    tasks = [
        PlannableTask("low", "Low", 50),
        PlannableTask("high", "Urgent", 50, deadline=MONDAY),
    ]
    saved = ExistingBlock(1, "low", 0, daytime("08:00", "08:50"), locked=False)
    repaired = plan(tasks, [], [saved], cfg, VIENNA, NOW)
    assert repaired.placements == [
        Placement("high", 0, daytime("08:00", "08:50")),
        Placement("low", 0, interval("2026-02-03T08:00Z", "2026-02-03T08:50Z")),
    ]
    assert not repaired.deadline_misses
    assert not repaired.warnings

    tasks[1].earliest_start = at("2026-02-02T09:00Z")
    impossible = plan(tasks, [], [saved], cfg, VIENNA, NOW)
    assert impossible.placements[0] == Placement("low", 0, saved.interval, reused_block_id=1)
    assert impossible.deadline_misses == {"high": MONDAY}


def test_own_reuse_is_replanned_if_it_fragments_available_time() -> None:
    cfg = config(working_hours={"mon": "09:00-10:30"}, min_block_minutes=30, max_block_minutes=60)
    task = PlannableTask("a", "Task", 90, deadline=MONDAY)
    saved = ExistingBlock(1, "a", 0, daytime("08:15", "08:45"), locked=False)
    result = plan([task], [], [saved], cfg, VIENNA, NOW, horizon_end=MONDAY_END)
    assert result.placements == [
        Placement("a", 0, daytime("08:00", "08:45")),
        Placement("a", 1, daytime("08:45", "09:30")),
    ]
    assert not result.deadline_misses


def test_determinism_for_reordered_inputs_and_reserved_hints_argument() -> None:
    tasks = [PlannableTask("b", "Second", 30), PlannableTask("a", "First", 30)]
    busy = [daytime("08:30", "09:00"), daytime("08:00", "08:15")]
    blocks = [
        ExistingBlock(2, "b", 0, daytime("10:00", "10:30"), locked=False),
        ExistingBlock(1, "a", 0, daytime("10:00", "10:30"), locked=False),
    ]
    cfg = config()
    result = plan(tasks, busy, blocks, cfg, VIENNA, NOW)
    assert result == plan(tasks, busy, blocks, cfg, VIENNA, NOW)
    assert result == plan(tasks[::-1], busy[::-1], blocks[::-1], cfg, VIENNA, NOW, hints=object())
