"""Duration estimation.

Estimators form a chain: the first estimator that returns a value wins. The default chain is

1. ``ExplicitDurationEstimator`` – the Todoist ``duration`` field
2. ``TitleHintEstimator``       – hints in the title such as ``(45m)``, ``[1h]``, ``~1.5h``
3. ``LabelDurationEstimator``   – configured ``scheduling.label_durations``
4. ``DefaultDurationEstimator`` – ``scheduling.default_duration_minutes``

With ``ai.enabled``, ``autoscheduler.ai.estimates.AIDurationEstimator`` is appended after the
label estimator, so explicit durations, title hints and label durations still win.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from ..config import SchedulingConfig
from ..domain import TodoistTask


@dataclass(frozen=True, slots=True)
class Estimate:
    minutes: int
    source: str  # "todoist" | "title" | "label" | "default" | "ai" | "learned"
    confidence: float = 1.0
    category: str | None = None  # AI task category (focus, admin, …) when known
    adjustment: float | None = None  # learned duration factor applied to ``minutes``, if any


@runtime_checkable
class DurationEstimator(Protocol):
    def estimate(self, task: TodoistTask) -> Estimate | None: ...


class ExplicitDurationEstimator:
    def estimate(self, task: TodoistTask) -> Estimate | None:
        if task.duration_minutes and task.duration_minutes > 0:
            return Estimate(task.duration_minutes, "todoist", 1.0)
        return None


_HINT = re.compile(
    r"[\(\[~]\s*(?P<num>\d+(?:[.,]\d+)?)\s*(?P<unit>h|hr|hrs|hours?|std|m|min|mins|minutes?)\s*[\)\]]?",
    re.IGNORECASE,
)


class TitleHintEstimator:
    """Parses ``(30m)``, ``[2h]``, ``~45min`` or ``(1,5 Std)`` in the task title."""

    def estimate(self, task: TodoistTask) -> Estimate | None:
        match = _HINT.search(task.content)
        if not match:
            return None
        num = float(match["num"].replace(",", "."))
        unit = match["unit"].lower()
        minutes = num * 60 if unit.startswith(("h", "s")) else num
        minutes = int(round(minutes))
        return Estimate(minutes, "title", 0.9) if minutes > 0 else None


class LabelDurationEstimator:
    def __init__(self, label_durations: dict[str, int]) -> None:
        self._durations = {k.lower(): v for k, v in label_durations.items()}

    def estimate(self, task: TodoistTask) -> Estimate | None:
        matches = [self._durations[l.lower()] for l in task.labels if l.lower() in self._durations]
        return Estimate(max(matches), "label", 0.7) if matches else None


class DefaultDurationEstimator:
    def __init__(self, minutes: int) -> None:
        self.minutes = minutes

    def estimate(self, task: TodoistTask) -> Estimate:
        return Estimate(self.minutes, "default", 0.3)


class EstimatorChain:
    def __init__(self, estimators: Sequence[DurationEstimator], fallback: DefaultDurationEstimator):
        self.estimators = list(estimators)
        self.fallback = fallback

    def estimate(self, task: TodoistTask) -> Estimate:
        for estimator in self.estimators:
            try:
                result = estimator.estimate(task)
            except Exception:  # an optional (e.g. AI) estimator must never break planning
                continue
            if result is not None and result.minutes > 0:
                return result
        return self.fallback.estimate(task)

    def insert(self, estimator: DurationEstimator, index: int | None = None) -> None:
        """Insert an estimator, by default right before the label/default estimators."""
        self.estimators.insert(len(self.estimators) - 1 if index is None else index, estimator)

    def append(self, estimator: DurationEstimator) -> None:
        """Add an estimator after all others (but before the default)."""
        self.estimators.append(estimator)


def default_chain(cfg: SchedulingConfig) -> EstimatorChain:
    return EstimatorChain(
        [
            ExplicitDurationEstimator(),
            TitleHintEstimator(),
            LabelDurationEstimator(cfg.label_durations),
        ],
        DefaultDurationEstimator(cfg.default_duration_minutes),
    )
