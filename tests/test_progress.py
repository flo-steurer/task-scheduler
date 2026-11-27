from datetime import timedelta

import pytest

from autoscheduler.db import BlockRow
from autoscheduler.domain import BlockStatus
from autoscheduler.estimation import TitleHintEstimator
from autoscheduler.reconcile import Reconciler
from autoscheduler.tasks import remaining_hint

from .test_reconcile import env as env
from .test_reconcile import local, task


@pytest.mark.parametrize(
    ("hint", "minutes"),
    [
        ("rest 30m", 30),
        ("rest 1h", 60),
        ("rest 1.5h", 90),
        ("[REST 1,5 h]", 90),
        ("left 45m", 45),
        ("remaining 20 min", 20),
        ("noch 30 Minuten", 30),
        ("(noch 1 Std)", 60),
        ("noch 2 Stunden", 120),
        ("remaining 0 minutes", 0),
        ("left 2 hrs", 120),
    ],
)
def test_hint_is_not_a_title_estimate(hint, minutes):
    item = task("A")
    item.content = hint
    item.description = "rest 5m"
    assert remaining_hint(item) == minutes
    assert TitleHintEstimator().estimate(item) is None


def test_description_hint_and_title_estimate_are_independent():
    item = task("A")
    item.content = "Task (45m)"
    assert remaining_hint(item) is None
    item.description = "left 1,5 hours"
    assert remaining_hint(item) == 90
    assert TitleHintEstimator().estimate(item).minutes == 45


def test_reported_progress_persists_resets_and_clears(env):
    settings, db, todoist, cal, clock, rec = env
    settings.scheduling.max_block_minutes = 30
    item = todoist.put(task("A", 90, description="rest 60m"))
    assert sum(row["minutes"] for row in rec.run_cycle().plan) == 60
    first = cal.by_task("A")[0]
    assert "Remaining: 60 min (reported)" in cal.drafts[first.href].description
    assert "Estimated duration: 90 min (todoist)" in cal.drafts[first.href].description

    clock.now = first.interval.start + timedelta(minutes=5)
    rec = Reconciler(settings, db, todoist, cal, clock=clock)
    rec.run_cycle()
    assert "Remaining: 30 min (reported)" in cal.drafts[first.href].description

    item.description = "(noch 45 min)"
    todoist.put(item)
    rec.run_cycle()
    assert "Remaining: 45 min (reported)" in cal.drafts[first.href].description

    item.description = ""
    todoist.put(item)
    result = rec.run_cycle()
    assert sum(row["minutes"] for row in result.plan) == 90
    assert "Remaining:" not in cal.drafts[first.href].description
    item.description = "noch 45 min"
    todoist.put(item)
    clock.now += timedelta(minutes=1)
    rec.run_cycle()
    assert "Remaining: 45 min (reported)" in cal.drafts[first.href].description


def history(db, start, minutes, status=BlockStatus.MISSED):
    end = start + timedelta(minutes=minutes)
    db.add_block(
        BlockRow(
            uid=start.isoformat(), task_id="A", start=start, end=end,
            written_start=start, written_end=end, status=status,
        )
    )


@pytest.mark.parametrize(("fraction", "missed", "expected"), [(0.5, 40, 40), (0.5, 100, 30), (0, 100, 60)])
def test_missed_credit_rate_cap_and_disable(env, fraction, missed, expected):
    settings, db, todoist, cal, _, rec = env
    settings.scheduling.missed_block_credit = fraction
    todoist.put(task("A", 60))
    history(db, local(-2, 9), missed)
    history(db, local(-15, 9), 100)
    assert rec.run_cycle().plan[0]["minutes"] == expected
    (event,) = cal.by_task("A")
    description = cal.drafts[event.href].description
    if fraction:
        assert f"Remaining: {expected} min (after missed blocks)" in description
    else:
        assert "Remaining:" not in description


def test_reported_floor_and_missed_credit_since_report(env):
    _, db, todoist, cal, clock, rec = env
    todoist.put(task("A", 60, description="rest 20m"))
    history(db, local(-1, 9), 60)
    assert rec.run_cycle().plan[0]["minutes"] == 20
    (event,) = cal.by_task("A")
    clock.now = event.interval.end + timedelta(hours=1)
    result = rec.run_cycle()
    assert result.missed == ["A"]
    assert result.plan[0]["minutes"] == 15


def test_recurring_credit_is_limited_to_current_occurrence(env):
    _, db, todoist, _, clock, rec = env
    clock.now = local(0, 12)
    todoist.put(task("A", 60, due_is_recurring=True, due_date=clock.now.date()))
    history(db, local(-1, 9), 90)
    history(db, local(-1, 11), 90, BlockStatus.DONE)
    history(db, local(0, 9), 20)
    assert rec.run_cycle().plan[0]["minutes"] == 50
