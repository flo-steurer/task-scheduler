"""Extension points for AI-powered features.

Nothing in here calls an AI provider yet. The protocols define where future features plug in
so they can be added without touching the reconciler or the engine:

* :class:`TaskPreparer`      – enrich a block's calendar description (checklist, context,
                               links) before the user starts working on the task.
* :class:`TaskBreakdown`     – split a large/vague task into concrete subtasks.
* :class:`PreferenceLearner` – learn scheduling preferences from the ``feedback`` table
                               (manual moves, deletions, misses) and return
                               :class:`SchedulingHints` for the engine.
* Duration estimation        – implement ``estimation.DurationEstimator`` and insert it into
                               the estimator chain (see ``build_extensions``).
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol, runtime_checkable
from zoneinfo import ZoneInfo

from ..domain import TodoistTask

if TYPE_CHECKING:
    from ..config import Settings
    from ..db import Database
    from ..estimation import EstimatorChain


class FeedbackKind(StrEnum):
    MANUAL_MOVE = "manual_move"  # data: from_start, from_end, to_start, to_end
    USER_DELETED = "user_deleted"  # data: start, end
    MISSED = "missed"  # block ended, task still open
    COMPLETED = "completed"  # data: completed_at, block_start (closest block)
    UNSCHEDULED = "unscheduled"  # engine could not place the task; data: reason


@dataclass(slots=True)
class SchedulingHints:
    """Learned preferences consumed by the engine (reserved; currently advisory only)."""

    # label/project name -> preferred local hours, e.g. {"deep-work": [9, 10, 11]}
    preferred_hours: dict[str, list[int]] = field(default_factory=dict)
    # label -> multiplicative correction for estimated durations
    duration_factors: dict[str, float] = field(default_factory=dict)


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


@runtime_checkable
class PreferenceLearner(Protocol):
    def learn(self, db: Database) -> SchedulingHints: ...


class NoopPreparer:
    def prepare(self, task: TodoistTask) -> str | None:
        return None


class NoopBreakdown:
    def breakdown(self, task: TodoistTask) -> list[str]:
        return []


class ManualMoveStatsLearner:
    """A simple, non-AI baseline: which local hours does the user move blocks *to*?

    Produces ``preferred_hours`` per label from manual moves. Useful as a baseline and as an
    example of how the feedback table is meant to be consumed.
    """

    def __init__(self, tz: ZoneInfo, min_samples: int = 3) -> None:
        self.tz = tz
        self.min_samples = min_samples

    def learn(self, db: Database) -> SchedulingHints:
        from datetime import datetime

        per_label: dict[str, Counter[int]] = defaultdict(Counter)
        for row in db.feedback(FeedbackKind.MANUAL_MOVE, limit=1000):
            task = db.get_task(row.task_id)
            to_start = row.data.get("to_start")
            if not task or not to_start:
                continue
            hour = datetime.fromisoformat(to_start).astimezone(self.tz).hour
            for label in task.labels or ["*"]:
                per_label[label][hour] += 1
        hints = SchedulingHints()
        for label, counter in per_label.items():
            if sum(counter.values()) >= self.min_samples:
                hints.preferred_hours[label] = [h for h, _ in counter.most_common(3)]
        return hints


@dataclass(slots=True)
class Extensions:
    preparer: TaskPreparer
    breakdown: TaskBreakdown
    learner: PreferenceLearner | None


def build_extensions(settings: Settings, estimators: EstimatorChain) -> Extensions:
    """Wire optional AI features. With ``ai.enabled: false`` everything is a no-op.

    To add an LLM duration estimator later::

        estimators.insert(LLMDurationEstimator(settings.ai), index=1)
    """
    if settings.ai.enabled and settings.ai.provider != "none":
        # Placeholder: providers are not implemented yet. Fail loudly rather than silently.
        raise NotImplementedError(
            f"AI provider {settings.ai.provider!r} is not implemented yet; set ai.enabled: false"
        )
    return Extensions(
        preparer=NoopPreparer(),
        breakdown=NoopBreakdown(),
        learner=ManualMoveStatsLearner(settings.tz),
    )
