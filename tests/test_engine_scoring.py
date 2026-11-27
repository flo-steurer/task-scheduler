from datetime import date, timedelta

import pytest

from autoscheduler.config import DueDateMode, SchedulingConfig
from autoscheduler.domain import PlannableTask
from autoscheduler.engine import score_task

TODAY = date(2026, 2, 2)


@pytest.mark.parametrize(
    ("days", "urgency"),
    [(-30, 100), (-1, 100), (0, 80), (1, 60), (2, 50), (8, 25), (14, 0), (30, 0)],
)
def test_deadline_urgency_and_half_weight_soft_due_date(days: int, urgency: float) -> None:
    target = TODAY + timedelta(days=days)
    cfg = SchedulingConfig(priority_weights={2: 12.0})
    assert score_task(PlannableTask("t", "Hard", 30, priority=2, deadline=target), TODAY, cfg) == (
        12 + urgency
    )
    assert score_task(PlannableTask("t", "Soft", 30, priority=2, due_date=target), TODAY, cfg) == (
        12 + urgency / 2
    )


def test_score_adds_both_signals_and_orders_undated_tasks_by_priority() -> None:
    cfg = SchedulingConfig()
    low = PlannableTask("low", "Low", 30)
    high = PlannableTask("high", "High", 30, priority=4)
    due = PlannableTask("due", "Due", 30, due_date=TODAY)
    deadline = PlannableTask("deadline", "Deadline", 30, deadline=TODAY)
    both = PlannableTask("both", "Both", 30, deadline=TODAY, due_date=TODAY)
    scores = [score_task(task, TODAY, cfg) for task in [low, high, due, deadline, both]]
    assert scores == [0, 40, 40, 80, 120]


@pytest.mark.parametrize(
    ("mode", "expected"),
    [(DueDateMode.SOFT_DEADLINE, 145), (DueDateMode.START_DATE, 145), (DueDateMode.IGNORE, 105)],
)
def test_due_date_adds_urgency_unless_ignored(mode: DueDateMode, expected: float) -> None:
    task = PlannableTask("t", "Task", 30, priority=3, due_date=TODAY, deadline=TODAY)
    assert score_task(task, TODAY, SchedulingConfig(due_date_mode=mode)) == expected
