"""Learning end to end: feedback → evidence → learned model → estimates and placement."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from autoscheduler.ai import FeedbackKind
from autoscheduler.config import Settings
from autoscheduler.db import Database, FeedbackRow
from autoscheduler.domain import Interval, TodoistTask
from autoscheduler.learning import TaskContext
from autoscheduler.learning.extract import context_to_data, extract_evidence
from autoscheduler.learning.summary import hour_ranges, summarize
from autoscheduler.reconcile import Reconciler

from .fakes import FakeCalendar, FakeTodoist

VIE = ZoneInfo("Europe/Vienna")


def local(day: int, hour: int, minute: int = 0) -> datetime:
    """Vienna wall-clock time ``day`` days after Monday 2026-11-30, as aware UTC."""
    return (datetime(2026, 11, 30, hour, minute, tzinfo=VIE) + timedelta(days=day)).astimezone(UTC)


class Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def make_env(**overrides):
    cfg = {
        "timezone": "Europe/Vienna",
        "todoist": {"include_undated": True},
        "scheduling": {
            "working_hours": {d: ["09:00-17:00"] for d in ["mon", "tue", "wed", "thu", "fri"]},
            "breaks": [],
            "buffer_before_events_minutes": 0,
            "buffer_after_events_minutes": 0,
            "gap_between_tasks_minutes": 0,
            "lead_time_minutes": 0,
            "granularity_minutes": 5,
            "default_duration_minutes": 60,
            "allow_splitting": False,
            "horizon_days": 7,
            "preference_strength_minutes": 400,
        },
        "learning": {"min_samples": 3},
    }
    for section, values in overrides.items():
        cfg.setdefault(section, {}).update(values)
    settings = Settings.model_validate(cfg)
    db = Database(":memory:")
    todoist, cal = FakeTodoist(), FakeCalendar()
    clock = Clock(local(0, 8))
    rec = Reconciler(settings, db, todoist, cal, clock=clock)
    return settings, db, todoist, cal, clock, rec


def task(id: str, **kw) -> TodoistTask:
    return TodoistTask(id=id, content=f"Task {id}", project_id="p1", **kw)


def complete_at(todoist: FakeTodoist, task_id: str, when: datetime) -> None:
    todoist.put(replace(todoist.tasks[task_id], checked=True, completed_at=when))


# ----------------------------------------------------------------------------- durations
def test_tasks_finished_early_shrink_future_estimates():
    settings, db, todoist, cal, clock, rec = make_env()
    for i in range(3):
        todoist.put(task(f"T{i}"))
    rec.run_cycle()
    for i in range(3):
        (block,) = cal.by_task(f"T{i}")
        clock.now = block.interval.start + timedelta(minutes=30)  # done after half the time
        complete_at(todoist, f"T{i}", clock.now)
        rec.run_cycle()

    (row, *_) = db.feedback(FeedbackKind.COMPLETED)
    assert row.data["observed_minutes"] == 30
    assert row.data["base_minutes"] == 60 and row.data["base_source"] == "default"

    todoist.put(task("new"))
    rec.run_cycle()
    (block,) = cal.by_task("new")
    assert block.interval.minutes == 45  # 60 × 0.71, rounded to 5
    assert "×0.71 from your history" in cal.drafts[block.href].description
    # The base estimate (not the adjusted one) is what future observations compare against.
    assert db.task_estimates()["new"].base_minutes == 60
    assert db.task_estimates()["new"].minutes == 45


def test_explicit_todoist_durations_are_not_adjusted():
    settings, db, todoist, cal, clock, rec = make_env()
    for i in range(3):
        todoist.put(task(f"T{i}"))
    rec.run_cycle()
    for i in range(3):
        (block,) = cal.by_task(f"T{i}")
        clock.now = block.interval.start + timedelta(minutes=30)
        complete_at(todoist, f"T{i}", clock.now)
        rec.run_cycle()
    todoist.put(task("explicit", duration_minutes=60))
    rec.run_cycle()
    assert cal.by_task("explicit")[0].interval.minutes == 60


def test_overrun_into_a_missed_block_counts_as_longer_work():
    settings, db, todoist, cal, clock, rec = make_env()
    todoist.put(task("A"))
    rec.run_cycle()
    (first,) = cal.by_task("A")
    clock.now = first.interval.end + timedelta(minutes=61)  # missed after grace
    rec.run_cycle()
    (second,) = cal.by_task("A")[-1:]
    assert second.interval.start > first.interval.end
    clock.now = second.interval.start + timedelta(minutes=30)
    complete_at(todoist, "A", clock.now)
    rec.run_cycle()
    (row,) = db.feedback(FeedbackKind.COMPLETED)
    assert row.data["observed_minutes"] == 90  # 60 missed + 30 in the next block


def test_completion_long_after_the_blocks_gives_no_duration_observation():
    settings, db, todoist, cal, clock, rec = make_env()
    todoist.put(task("A"))
    rec.run_cycle()
    (block,) = cal.by_task("A")
    clock.now = block.interval.end + timedelta(minutes=30)
    rec.run_cycle()
    clock.now = block.interval.end + timedelta(hours=5)
    complete_at(todoist, "A", clock.now)
    rec.run_cycle()
    (row,) = db.feedback(FeedbackKind.COMPLETED)
    assert "observed_minutes" not in row.data
    assert row.data["blocks"]  # still a (positive) time signal


# ----------------------------------------------------------------------------- times
def test_dragging_blocks_to_the_afternoon_teaches_a_time_preference():
    settings, db, todoist, cal, clock, rec = make_env()
    start_hours = []
    for i in range(3):
        todoist.put(task(f"C{i}", labels=["calls"]))
        rec.run_cycle()
        (ev,) = cal.by_task(f"C{i}")
        start_hours.append(ev.interval.start.astimezone(VIE).hour)
        if start_hours[-1] < 12:  # the user drags morning blocks to the afternoon
            cal.user_move(ev.href, Interval(local(1 + i, 14), local(1 + i, 15)))
            rec.run_cycle()
    # Two drags (two "moved to" + two "moved from" signals ≥ min_samples) are enough: the
    # third call is already planned in the afternoon without help.
    assert start_hours[:2] == [9, 9] and start_hours[2] >= 13

    todoist.put(task("next", labels=["calls"]))
    rec.run_cycle()
    assert cal.by_task("next")[0].interval.start.astimezone(VIE).hour >= 13
    summary = summarize(rec.last_model, *rec.learning_evidence())
    keys = {p["key"] for p in summary["time_preferences"]}
    assert {"label:calls", "*"} <= keys
    calls = next(p for p in summary["time_preferences"] if p["key"] == "label:calls")
    assert any(r.startswith("13:00") or r.startswith("14:00") for r in calls["preferred"])


def test_configured_preferred_times_apply_without_history():
    settings, db, todoist, cal, clock, rec = make_env(
        learning={"preferred_times": {"label:calls": ["14:00-16:00"]}}
    )
    todoist.put(task("call", labels=["calls"]))
    todoist.put(task("plain"))
    rec.run_cycle()
    assert cal.by_task("call")[0].interval.start == local(0, 14)
    assert cal.by_task("plain")[0].interval.start == local(0, 9)


def test_learning_disabled_changes_nothing():
    settings, db, todoist, cal, clock, rec = make_env(
        learning={"enabled": False, "preferred_times": {"label:calls": ["14:00-16:00"]}}
    )
    todoist.put(task("call", labels=["calls"]))
    rec.run_cycle()
    assert cal.by_task("call")[0].interval.start == local(0, 9)


# ----------------------------------------------------------------------------- extract
def row(kind: str, data: dict, task_id: str = "t") -> FeedbackRow:
    return FeedbackRow(kind=kind, task_id=task_id, data=data, at=local(0, 18))


def test_extract_evidence_from_feedback_rows():
    ctx = TaskContext(category="focus", project="Uni", labels=("b", "a"))
    rows = [
        row(FeedbackKind.MANUAL_MOVE, {
            "from_start": local(0, 9).isoformat(), "from_end": local(0, 10).isoformat(),
            "to_start": local(0, 14).isoformat(), "to_end": local(0, 15, 30).isoformat(),
            "context": context_to_data(ctx), "base_source": "ai",
        }),
        row(FeedbackKind.MANUAL_MOVE, {  # pure resize: no time signal
            "from_start": local(1, 9).isoformat(), "from_end": local(1, 10).isoformat(),
            "to_start": local(1, 9).isoformat(), "to_end": local(1, 10, 5).isoformat(),
        }),
        row(FeedbackKind.COMPLETED, {
            "blocks": [[local(2, 9).isoformat(), local(2, 9, 40).isoformat()]],
            "observed_minutes": 40, "base_minutes": 60, "base_source": "default",
        }),
        row(FeedbackKind.MISSED, {"start": local(3, 9).isoformat(), "end": local(3, 10).isoformat()}),
        row(FeedbackKind.USER_DELETED, {"start": "garbage", "end": None}),
        row(FeedbackKind.COMPLETED, {"completed_at": local(0, 9).isoformat()}),  # old format
    ]
    fallback = TaskContext(project="Fallback")
    observations, signals = extract_evidence(rows, lambda _id: fallback)

    assert [(o.kind, o.estimate_minutes, o.observed_minutes, o.estimate_source) for o in observations] == [
        ("resize", 60, 90.0, "ai"),
        ("completion", 60, 40.0, "default"),
    ]
    assert observations[0].context == TaskContext("focus", "Uni", ("a", "b"))
    assert observations[1].context == fallback  # no stored context → current one
    assert [(s.kind, s.polarity) for s in signals] == [
        ("moved_to", 1.0), ("moved_from", -0.5), ("completed", 0.5), ("missed", -0.5),
    ]


@pytest.mark.parametrize(
    ("hours", "expected"),
    [
        ([0.0] * 24, []),
        ([1.0 if 8 <= h < 12 else 0.0 for h in range(24)], ["08:00–12:00"]),
        ([1.0 if h in (0, 23) else 0.0 for h in range(24)], ["00:00–01:00", "23:00–24:00"]),
    ],
)
def test_hour_ranges(hours, expected):
    assert hour_ranges(hours, lambda v: v >= 0.3) == expected
