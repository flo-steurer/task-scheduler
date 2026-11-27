"""Priority and calendar-date urgency for plannable tasks."""

from datetime import date

from ..config import DueDateMode, SchedulingConfig
from ..domain import PlannableTask


def _urgency(target: date | None, today: date) -> float:
    if target is None:
        return 0.0
    days = (target - today).days
    if days < 0:
        return 100.0
    if days <= 1:
        return 80.0 - 20 * days
    return 50.0 * max(0, 14 - days) / 12


def score_task(task: PlannableTask, today: date, cfg: SchedulingConfig) -> float:
    """Sum priority weight, deadline urgency, and half-weight urgency for the due date.

    Urgency is 100 for overdue dates, 80 today, 60 tomorrow, and decreases linearly
    from 50 at two days out to zero at fourteen days out. An absent date adds zero.
    The due date counts in ``soft_deadline`` and ``start_date`` mode (where it is also a
    start constraint), not in ``ignore`` mode.
    """
    soft_due = task.due_date if cfg.due_date_mode != DueDateMode.IGNORE else None
    return (
        cfg.priority_weights.get(task.priority, 0.0)
        + _urgency(task.deadline, today)
        + _urgency(soft_due, today) / 2
    )
