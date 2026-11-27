"""Aggregate behaviour evidence into a :class:`LearnedModel` (pure, deterministic).

CONTRACT – implement every function below; signatures and documented behaviour are fixed
because the reconciler (``reconcile.py``) and the HTTP API depend on them.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from itertools import accumulate
from math import exp, log, tanh
from zoneinfo import ZoneInfo

from ..config import LearningConfig, TimeRange
from ..domain import TodoistTask
from ..estimation import Estimate, EstimatorChain
from .model import (
    GLOBAL_KEY,
    HOURS,
    DurationFactor,
    DurationObservation,
    LearnedModel,
    TaskContext,
    TimePreference,
    TimeSignal,
)


def recency_weight(at: datetime, now: datetime, half_life_days: int) -> float:
    """0.5 ** (age_days / half_life_days); 1.0 for observations from the future."""
    age_days = max(0.0, (now.astimezone(UTC) - at.astimezone(UTC)).total_seconds() / 86400)
    return 0.5 ** (age_days / half_life_days)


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
    cutoff = now.astimezone(UTC) - timedelta(days=cfg.lookback_days)
    groups: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for obs in observations:
        if (
            obs.at < cutoff
            or obs.estimate_minutes <= 0
            or obs.observed_minutes <= 0
            or obs.estimate_source not in cfg.adjust_sources
        ):
            continue
        ratio = log(min(4, max(0.25, obs.ratio)))
        weight = obs.weight * recency_weight(obs.at, now, cfg.half_life_days)
        for key in dict.fromkeys(obs.context.keys()):
            groups[key].append((ratio, weight))

    factors = {}
    for key, evidence in groups.items():
        if len(evidence) < cfg.min_samples:
            continue
        ordered = sorted(evidence)
        cumulative = list(accumulate(weight for _, weight in ordered))
        weight = cumulative[-1]
        centre = next(
            ratio
            for (ratio, _), total in zip(ordered, cumulative, strict=True)
            if total >= weight / 2
        )
        factor = exp(centre * weight / (weight + 3))
        factor = min(cfg.max_duration_factor, max(1 / cfg.max_duration_factor, factor))
        factors[key] = DurationFactor(key, round(factor, 2), len(evidence), weight)
    return factors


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
    cutoff = now.astimezone(UTC) - timedelta(days=cfg.lookback_days)
    scores: dict[str, list[float]] = defaultdict(lambda: [0.0] * HOURS)
    samples: dict[str, int] = defaultdict(int)
    weights: dict[str, float] = defaultdict(float)
    for signal in signals:
        if signal.at < cutoff:
            continue
        start, end = signal.start.astimezone(UTC), signal.end.astimezone(UTC)
        if start >= end:
            continue
        weight = recency_weight(signal.at, now, cfg.half_life_days)
        covered = _hour_coverage(start, end, tz)
        for key in dict.fromkeys(signal.context.keys()):
            samples[key] += 1
            weights[key] += weight
            for hour, fraction in enumerate(covered):
                scores[key][hour] += signal.polarity * weight * fraction

    preferences = {}
    for key, hours in scores.items():
        if samples[key] < cfg.min_samples:
            continue
        padded = [0.0, *hours, 0.0]
        smoothed = (
            0.25 * padded[h] + 0.5 * padded[h + 1] + 0.25 * padded[h + 2] for h in range(HOURS)
        )
        vector = tuple(round(tanh(score / 1.5), 2) for score in smoothed)
        preferences[key] = TimePreference(key, vector, samples[key], weights[key])
    return preferences


def _hour_coverage(start: datetime, end: datetime, tz: ZoneInfo) -> list[float]:
    covered = [0.0] * HOURS
    hour = timedelta(hours=1)
    while start < end:
        local = start.astimezone(tz)
        elapsed = timedelta(
            minutes=local.minute, seconds=local.second, microseconds=local.microsecond
        )
        boundary = min(end, start + hour - elapsed)
        offset = local.utcoffset()
        if boundary.astimezone(tz).utcoffset() != offset:
            # An offset change can interrupt a local hour, including fractional-hour DST.
            low, high = start, boundary
            while high - low > timedelta.resolution:
                middle = low + (high - low) // 2
                if middle.astimezone(tz).utcoffset() == offset:
                    low = middle
                else:
                    high = middle
            boundary = high
        covered[local.hour] += (boundary - start) / hour
        start = boundary
    return covered


def explicit_preferences(
    preferred_times: dict[str, list[TimeRange]],
) -> dict[str, tuple[float, ...]]:
    """Config rules -> 24-hour vectors. Keys are normalised: a bare name ``focus`` becomes
    ``category:focus``; ``category:``/``project:``/``label:`` prefixes are kept.
    Hours overlapping a preferred range get +1.0 (partial overlap: the covered fraction),
    all other hours -0.3 (mildly avoided).
    """
    grouped: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for key, ranges in preferred_times.items():
        if key != GLOBAL_KEY and not key.startswith(("category:", "project:", "label:")):
            key = f"category:{key}"
        grouped[key].extend((_clock_hour(rule.start), _clock_hour(rule.end)) for rule in ranges)

    preferences = {}
    for key, ranges in grouped.items():
        covered = [0.0] * HOURS
        previous_end = 0.0
        for start, end in sorted(ranges):
            start = max(start, previous_end)
            if start >= end:
                continue
            for hour in range(HOURS):
                covered[hour] += max(0.0, min(end, hour + 1) - max(start, hour))
            previous_end = end
        preferences[key] = tuple(fraction or -0.3 for fraction in covered)
    return preferences


def _clock_hour(value: time) -> float:
    return value.hour + (value.minute * 60 + value.second + value.microsecond / 1e6) / 3600


def build_model(
    observations: Sequence[DurationObservation],
    signals: Sequence[TimeSignal],
    cfg: LearningConfig,
    now: datetime,
    tz: ZoneInfo,
) -> LearnedModel:
    """Combine the learners; respect ``cfg.enabled``, ``learn_durations``, ``learn_times``
    (disabled parts are empty). Explicit preferences are always included when enabled."""
    model = LearnedModel(min_samples=cfg.min_samples)
    if cfg.enabled:
        if cfg.learn_durations:
            model.duration_factors = learn_duration_factors(observations, cfg, now)
        if cfg.learn_times:
            model.time_preferences = learn_time_preferences(signals, cfg, now, tz)
        model.explicit_preferences = explicit_preferences(cfg.preferred_times)
    return model


def duration_factor_for(model: LearnedModel, context: TaskContext) -> DurationFactor | None:
    """The factor of the most specific key of ``context.keys()`` present in the model
    (category > project > labels > global). None when no key is present."""
    keys = context.keys()
    return next(
        (model.duration_factors[key] for key in keys if key in model.duration_factors),
        None,
    )


def hour_preference_for(model: LearnedModel, context: TaskContext) -> tuple[float, ...] | None:
    """Blend for one task, or None when nothing applies.

    * explicit = element-wise max over the explicit vectors of all of the context's keys
      (``*`` included if configured), or None.
    * learned = the learned vector of the most specific key present, or None.
    * Both present: ``clamp(explicit + 0.5 * learned, -1, 1)``. One present: that one.
    Values rounded to 2 decimals. A vector that is all zeros is returned as None.
    """
    keys = context.keys()
    explicit_vectors = [
        model.explicit_preferences[key] for key in keys if key in model.explicit_preferences
    ]
    explicit = tuple(map(max, zip(*explicit_vectors, strict=True))) if explicit_vectors else None
    learned = next(
        (model.time_preferences[key].hours for key in keys if key in model.time_preferences), None
    )
    if explicit is not None and learned is not None:
        hours = (max(-1, min(1, e + 0.5 * l)) for e, l in zip(explicit, learned, strict=True))
    else:
        hours = explicit or learned or ()
    rounded = tuple(round(value, 2) for value in hours)
    return rounded if any(rounded) else None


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
        self.chain = chain
        self.model = model
        self.context_for = context_for
        self.cfg = cfg

    def estimate(self, task: TodoistTask) -> Estimate:
        estimate = self.base(task)
        if estimate.source not in self.cfg.adjust_sources:
            return estimate
        learned = duration_factor_for(self.model, self.context_for(task))
        if learned is None or round(learned.factor, 2) == 1.0:
            return estimate
        factor = learned.factor
        return replace(
            estimate, minutes=max(5, round(estimate.minutes * factor / 5) * 5), adjustment=factor
        )

    def base(self, task: TodoistTask) -> Estimate:
        return self.chain.estimate(task)
