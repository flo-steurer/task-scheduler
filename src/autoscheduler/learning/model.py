"""Data model for learning from the user's behaviour.

The reconciler turns the ``feedback`` table into two kinds of evidence (see ``extract.py``):

* :class:`DurationObservation` – how long a task really took compared with its estimate
  (from completions during blocks and from blocks the user resized in the calendar).
* :class:`TimeSignal` – whether a time of day suited a task (blocks moved *to* a time,
  blocks completed, blocks moved away, missed or deleted).

The learners in ``learners.py`` aggregate the evidence per *key* into a :class:`LearnedModel`.
Keys describe groups of tasks: ``category:<name>`` (AI category), ``project:<name>``,
``label:<name>`` and the global key ``*``. Everything here is pure and deterministic.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

GLOBAL_KEY = "*"
HOURS = 24


@dataclass(frozen=True, slots=True)
class TaskContext:
    """What groups a task belongs to."""

    category: str | None = None
    project: str | None = None
    labels: tuple[str, ...] = ()

    def keys(self) -> list[str]:
        """Keys from most to least specific: category, project, labels (sorted), global."""
        keys: list[str] = []
        if self.category:
            keys.append(f"category:{self.category}")
        if self.project:
            keys.append(f"project:{self.project}")
        keys += [f"label:{label}" for label in sorted(self.labels)]
        keys.append(GLOBAL_KEY)
        return keys


@dataclass(frozen=True, slots=True)
class DurationObservation:
    task_id: str
    at: datetime  # when it was observed (aware); used for recency weighting
    context: TaskContext
    estimate_minutes: int  # the *base* estimate before any learned adjustment
    estimate_source: str  # "ai", "default", "label", "todoist", "title", …
    observed_minutes: float  # best proxy for the real effort
    kind: str  # "completion" | "resize"
    weight: float = 1.0

    @property
    def ratio(self) -> float:
        return self.observed_minutes / self.estimate_minutes


@dataclass(frozen=True, slots=True)
class TimeSignal:
    task_id: str
    at: datetime  # when it was observed (aware); used for recency weighting
    context: TaskContext
    start: datetime  # aware; the block's time the signal is about
    end: datetime
    polarity: float  # > 0: this time suited the task, < 0: it did not. Typically in [-1, 1]
    kind: str  # "moved_to" | "moved_from" | "completed" | "missed" | "deleted"


@dataclass(frozen=True, slots=True)
class DurationFactor:
    key: str
    factor: float  # multiply estimates by this; already shrunk and clamped
    samples: int  # number of observations behind it
    weight: float  # summed recency-weighted evidence


@dataclass(frozen=True, slots=True)
class TimePreference:
    key: str
    hours: tuple[float, ...]  # 24 values in [-1, 1], index = local hour of day
    samples: int
    weight: float


@dataclass(slots=True)
class LearnedModel:
    duration_factors: dict[str, DurationFactor] = field(default_factory=dict)
    time_preferences: dict[str, TimePreference] = field(default_factory=dict)  # learned
    explicit_preferences: dict[str, tuple[float, ...]] = field(default_factory=dict)  # config
    min_samples: int = 3
