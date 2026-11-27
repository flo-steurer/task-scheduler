"""Aggregate behaviour evidence into a :class:`LearnedModel` (pure, deterministic).

CONTRACT – implement every function below; signatures and documented behaviour are fixed
because the reconciler (``reconcile.py``) and the HTTP API depend on them.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from zoneinfo import ZoneInfo

from ..config import LearningConfig, TimeRange
from ..domain import TodoistTask
from ..estimation import Estimate, EstimatorChain
from .model import (
    DurationFactor,
    DurationObservation,
    LearnedModel,
    TaskContext,
    TimePreference,
    TimeSignal,
)


def recency_weight(at: datetime, now: datetime, half_life_days: int) -> float:
    """0.5 ** (age_days / half_life_days); 1.0 for observations from the future."""
    raise NotImplementedError


def learn_duration_factors(
    observations: Sequence[DurationObservation], cfg: LearningConfig, now: datetime
) -> dict[str, DurationFactor]:
    """Per key (every key of each observation's context, including ``*``):

    * Ignore observations older than ``cfg.lookback_days``, with non-positive minutes, or whose
      ``estimate_source`` is not in ``cfg.adjust_sources``.
    * Work in log space: ``log(ratio)``, ratio clipped to [1/4, 4] first (one wild value must
      not dominate). Weight = ``obs.weight * recency_weight``.
    * Robust centre: weighted median of the log ratios.
    * Shrink towards 0 (factor 1.0): ``centre * W / (W + 3)`` with W = summed weights, so
      a few observations move the factor only a little.
    * factor = exp(shrunk), clamped to [1 / cfg.max_duration_factor, cfg.max_duration_factor],
      rounded to 2 decimals.
    * Only keys with ``samples >= cfg.min_samples`` are returned.
    """
    raise NotImplementedError


def learn_time_preferences(
    signals: Sequence[TimeSignal], cfg: LearningConfig, now: datetime, tz: ZoneInfo
) -> dict[str, TimePreference]:
    """Per key (every key of each signal's context, including ``*``):

    * Ignore signals older than ``cfg.lookback_days``.
    * Each signal adds ``polarity * recency_weight`` to every local hour (in ``tz``) that its
      ``[start, end)`` interval touches, weighted by the fraction of that hour covered.
    * Smooth over the day with kernel [0.25, 0.5, 0.25] (no wrap-around past midnight).
    * Normalise to [-1, 1]: ``hours[h] = tanh(score[h] / 1.5)`` and round to 2 decimals.
    * Only keys with ``samples >= cfg.min_samples`` (number of signals) are returned.
    """
    raise NotImplementedError


def explicit_preferences(
    preferred_times: dict[str, list[TimeRange]],
) -> dict[str, tuple[float, ...]]:
    """Config rules -> 24-hour vectors. Keys are normalised: a bare name ``focus`` becomes
    ``category:focus``; ``category:``/``project:``/``label:`` prefixes are kept.
    Hours overlapping a preferred range get +1.0 (partial overlap: the covered fraction),
    all other hours -0.3 (mildly avoided).
    """
    raise NotImplementedError


def build_model(
    observations: Sequence[DurationObservation],
    signals: Sequence[TimeSignal],
    cfg: LearningConfig,
    now: datetime,
    tz: ZoneInfo,
) -> LearnedModel:
    """Combine the learners; respect ``cfg.enabled``, ``learn_durations``, ``learn_times``
    (disabled parts are empty). Explicit preferences are always included when enabled."""
    raise NotImplementedError


def duration_factor_for(model: LearnedModel, context: TaskContext) -> DurationFactor | None:
    """The factor of the most specific key of ``context.keys()`` present in the model
    (category > project > labels > global). None when no key is present."""
    raise NotImplementedError


def hour_preference_for(model: LearnedModel, context: TaskContext) -> tuple[float, ...] | None:
    """Blend for one task, or None when nothing applies.

    * explicit = element-wise max over the explicit vectors of all of the context's keys
      (``*`` included if configured), or None.
    * learned = the learned vector of the most specific key present, or None.
    * Both present: ``clamp(explicit + 0.5 * learned, -1, 1)``. One present: that one.
    Values rounded to 2 decimals. A vector that is all zeros is returned as None.
    """
    raise NotImplementedError


class LearnedDurationEstimator:
    """Wraps an :class:`EstimatorChain` and applies learned duration factors.

    ``estimate(task)`` takes the chain's estimate; when its ``source`` is in
    ``cfg.adjust_sources`` and a factor applies to ``context_for(task)``, returns a copy with
    ``minutes = max(5, round(minutes * factor / 5) * 5)`` and ``adjustment = factor``
    (unchanged when the factor rounds to 1.0). ``base(task)`` returns the unadjusted chain
    estimate (used to record observations). Exposes ``chain`` for callers that need it.
    """

    def __init__(
        self,
        chain: EstimatorChain,
        model: LearnedModel,
        context_for,  # Callable[[TodoistTask], TaskContext]
        cfg: LearningConfig,
    ) -> None:
        raise NotImplementedError

    def estimate(self, task: TodoistTask) -> Estimate:
        raise NotImplementedError

    def base(self, task: TodoistTask) -> Estimate:
        raise NotImplementedError
