"""Extension points for AI-powered features.

Nothing in here calls an AI provider yet. The protocols define where future features plug in
so they can be added without touching the reconciler or the engine:

* :class:`TaskPreparer`      – enrich a block's calendar description (checklist, context,
                               links) before the user starts working on the task.
* :class:`TaskBreakdown`     – split a large/vague task into concrete subtasks.

Implemented elsewhere: AI duration estimates (``ai.estimates``) and learning from behaviour
(``autoscheduler.learning``).
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from ..domain import TodoistTask

if TYPE_CHECKING:
    from ..config import Settings
    from ..estimation import EstimatorChain


class FeedbackKind(StrEnum):
    """Rows of the ``feedback`` table. Since learning was added, every row also carries
    ``context`` (category, project, labels) and, when known, ``base_minutes``/``base_source``
    of the estimate that was planned (see ``learning.extract``)."""

    MANUAL_MOVE = "manual_move"  # data: from_start, from_end, to_start, to_end
    USER_DELETED = "user_deleted"  # data: start, end
    MISSED = "missed"  # block ended, task still open; data: start, end
    # data: completed_at, blocks [[start, end], …], observed_minutes (when completed during or
    # shortly after its blocks); recurring=True for an occurrence that advanced
    COMPLETED = "completed"
    UNSCHEDULED = "unscheduled"  # engine could not place the task; data: reason


@runtime_checkable
class TaskPreparer(Protocol):
    def prepare(self, task: TodoistTask) -> str | None:
        """Return extra text for the calendar event description, or None."""
        ...


@runtime_checkable
class TaskBreakdown(Protocol):
    def breakdown(self, task: TodoistTask) -> list[str]:
        """Return proposed subtask titles (empty = no breakdown needed)."""
        ...


class NoopPreparer:
    def prepare(self, task: TodoistTask) -> str | None:
        return None


class NoopBreakdown:
    def breakdown(self, task: TodoistTask) -> list[str]:
        return []


@dataclass(slots=True)
class Extensions:
    preparer: TaskPreparer
    breakdown: TaskBreakdown


def build_extensions(settings: Settings, estimators: EstimatorChain) -> Extensions:
    """Wire the optional extension points that are not implemented yet as no-ops.

    AI duration estimation is wired in ``service.build_reconciler`` (see ``ai.estimates``).
    """
    return Extensions(
        preparer=NoopPreparer(),
        breakdown=NoopBreakdown(),
    )
