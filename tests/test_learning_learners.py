from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from math import tanh
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from autoscheduler.config import LearningConfig, TimeRange
from autoscheduler.domain import TodoistTask
from autoscheduler.estimation import Estimate, EstimatorChain
from autoscheduler.learning.learners import (
    LearnedDurationEstimator,
    build_model,
    duration_factor_for,
    explicit_preferences,
    hour_preference_for,
    learn_duration_factors,
    learn_time_preferences,
    recency_weight,
)
from autoscheduler.learning.model import (
    GLOBAL_KEY,
    DurationFactor,
    DurationObservation,
    LearnedModel,
    TaskContext,
    TimePreference,
    TimeSignal,
)

NOW = datetime(2026, 11, 1, tzinfo=UTC)
ZONE = ZoneInfo("Europe/Vienna")
CONTEXT = TaskContext("focus", "work", ("zeta", "alpha"))
OBS = DurationObservation("1", NOW, CONTEXT, 30, "ai", 60, "resize")
SIGNAL = TimeSignal("1", NOW, CONTEXT, NOW, NOW + timedelta(hours=1), 1, "completed")


@pytest.mark.parametrize(("age", "expected"), [(-1, 1), (0, 1), (5, 0.5**0.5), (10, 0.5)])
def test_recency_weight(age, expected):
    assert recency_weight(NOW - timedelta(days=age), NOW, 10) == pytest.approx(expected)


def test_duration_filters_and_aggregates_by_context():
    cfg = LearningConfig(min_samples=2, lookback_days=10, half_life_days=10)
    observations = [
        OBS,
        replace(OBS, at=NOW - timedelta(days=10), weight=2),
        replace(OBS, context=TaskContext("other")),
        replace(OBS, at=NOW - timedelta(days=11)),
        replace(OBS, estimate_source="todoist"),
        replace(OBS, estimate_minutes=0),
        replace(OBS, observed_minutes=-1),
    ]
    factors = learn_duration_factors(observations, cfg, NOW)
    assert set(factors) == set(CONTEXT.keys())
    for key in CONTEXT.keys()[:-1]:
        assert factors[key] == DurationFactor(key, round(2 ** (2 / 5), 2), 2, 2)
    assert factors[GLOBAL_KEY] == DurationFactor(GLOBAL_KEY, 1.41, 3, 3)


def test_weighted_median_uses_weights_and_lower_value_at_half():
    cfg = LearningConfig(min_samples=1, half_life_days=10, max_duration_factor=5)
    outlier = replace(OBS, observed_minutes=30000, weight=2, at=NOW - timedelta(days=10))
    factors = learn_duration_factors([outlier, OBS], cfg, NOW)
    assert factors[GLOBAL_KEY].factor == round(2 ** (2 / 5), 2)
    factors = learn_duration_factors([replace(outlier, at=NOW), OBS], cfg, NOW)
    assert factors[GLOBAL_KEY].factor == 2.0  # sqrt(4), after clipping the outlier


def test_duration_factor_shrinks_less_with_more_evidence():
    cfg = LearningConfig(min_samples=1)
    assert learn_duration_factors([OBS], cfg, NOW)[GLOBAL_KEY].factor == 1.19
    assert learn_duration_factors([OBS] * 100, cfg, NOW)[GLOBAL_KEY].factor == 1.96


@pytest.mark.parametrize(("observed", "expected"), [(3000, 1.5), (1, 0.67)])
def test_duration_factor_clamps_both_directions(observed, expected):
    cfg = LearningConfig(max_duration_factor=1.5)
    factors = learn_duration_factors([replace(OBS, observed_minutes=observed)] * 20, cfg, NOW)
    assert factors[GLOBAL_KEY].factor == expected


def test_duration_factor_lookup_uses_key_precedence():
    keys = CONTEXT.keys()
    factors = {key: DurationFactor(key, 1.2, 3, 3) for key in keys}
    model = LearnedModel(duration_factors=factors)
    for key in ("category:focus", "project:work", "label:alpha", "label:zeta", GLOBAL_KEY):
        assert duration_factor_for(model, CONTEXT) == factors.pop(key)
    assert duration_factor_for(model, CONTEXT) is None


def test_time_evidence_filters_counts_and_smooths_partial_hours():
    cfg = LearningConfig(min_samples=2, lookback_days=10, half_life_days=10)
    start = NOW + timedelta(hours=7, minutes=30)  # 08:30 Vienna
    signal = replace(SIGNAL, start=start, end=start + timedelta(hours=2))
    signals = [
        signal,
        replace(signal, at=NOW - timedelta(days=10), polarity=-1),
        replace(signal, at=NOW - timedelta(days=11)),
        replace(signal, context=TaskContext("other"), polarity=0.5),
    ]
    preferences = learn_time_preferences(signals, cfg, NOW, ZONE)
    assert set(preferences) == set(CONTEXT.keys())
    focus = preferences["category:focus"]
    assert (focus.samples, focus.weight) == (2, 1.5)
    assert focus.hours[7:12] == tuple(
        round(tanh(score / 1.5), 2) for score in (0.0625, 0.25, 0.375, 0.25, 0.0625)
    )
    assert preferences[GLOBAL_KEY].hours[9] > focus.hours[9]
    assert preferences[GLOBAL_KEY].samples == 3


@pytest.mark.parametrize(("hour", "other_edge"), [(23, 0), (0, 23)])
def test_time_smoothing_does_not_wrap(hour, other_edge):
    start = datetime(2026, 11, 1, hour, 30, tzinfo=ZONE)
    signal = replace(SIGNAL, start=start, end=start + timedelta(minutes=30), polarity=-1)
    hours = learn_time_preferences([signal], LearningConfig(min_samples=1), NOW, ZONE)["*"].hours
    assert hours[hour] == round(tanh(-0.25 / 1.5), 2)
    assert hours[other_edge] == 0


def test_time_signal_crossing_midnight():
    start = datetime(2026, 11, 1, 23, 30, tzinfo=ZONE)
    signal = replace(SIGNAL, start=start, end=start + timedelta(hours=1))
    hours = learn_time_preferences([signal], LearningConfig(min_samples=1), NOW, ZONE)["*"].hours
    assert hours[0] == hours[23] == 0.17
    assert hours[1] == hours[22] == 0.08
    assert not any(hours[2:22])


@pytest.mark.parametrize(
    ("start", "end", "expected"),
    [
        (
            datetime(2026, 3, 29, 1, 30, tzinfo=ZONE),
            datetime(2026, 3, 29, 3, 30, tzinfo=ZONE),
            (0.08, 0.17, 0.17, 0.17, 0.08),
        ),
        (
            datetime(2026, 10, 25, 2, 30, tzinfo=ZONE),
            datetime(2026, 10, 25, 2, 30, tzinfo=ZONE, fold=1),
            (0, 0.17, 0.32, 0.17, 0),
        ),
    ],
)
def test_time_signal_through_dst(start, end, expected):
    signal = replace(SIGNAL, start=start, end=end)
    hours = learn_time_preferences([signal], LearningConfig(min_samples=1), NOW, ZONE)["*"].hours
    assert hours[:5] == expected
    assert not any(hours[5:])


def test_explicit_preferences_normalize_keys_and_count_range_union():
    vectors = explicit_preferences(
        {
            "focus": [TimeRange.parse("08:00-12:30")],
            "category:focus": [TimeRange.parse("11:30-12:15")],
            "project:work": [TimeRange.parse("13:00-13:15"), TimeRange.parse("13:30-13:45")],
            "label:alpha": [TimeRange.parse("15:00-16:00")],
            "*": [TimeRange.parse("20:00-21:00")],
        }
    )
    assert set(vectors) == {"category:focus", "project:work", "label:alpha", "*"}
    assert vectors["category:focus"] == (-0.3,) * 8 + (1.0,) * 4 + (0.5,) + (-0.3,) * 11
    assert vectors["project:work"][13] == 0.5
    assert vectors["label:alpha"][15] == vectors["*"][20] == 1


def test_hour_preferences_blend_all_explicit_and_most_specific_learned():
    model = LearnedModel(
        explicit_preferences={"*": (-0.3, 0.9, -0.3) * 8, "project:work": (0.4, 0.2, -0.3) * 8},
        time_preferences={
            "category:focus": TimePreference("category:focus", (-0.33, 0.5, -1) * 8, 3, 3),
            "*": TimePreference("*", (1.0,) * 24, 3, 3),
        },
    )
    assert hour_preference_for(model, CONTEXT) == (0.24, 1.0, -0.8) * 8
    model.time_preferences.clear()
    assert hour_preference_for(model, CONTEXT) == (0.4, 0.9, -0.3) * 8
    model.explicit_preferences.clear()
    assert hour_preference_for(model, CONTEXT) is None
    model.time_preferences["*"] = TimePreference("*", (0.123,) * 24, 3, 3)
    assert hour_preference_for(model, CONTEXT) == (0.12,) * 24
    model.explicit_preferences["*"] = (0.0,) * 24
    model.time_preferences.clear()
    assert hour_preference_for(model, CONTEXT) is None


@pytest.mark.parametrize(
    ("enabled", "durations", "times"),
    [(True, True, True), (True, False, True), (True, True, False), (False, True, True)],
)
def test_build_model_respects_config_flags(enabled, durations, times):
    cfg = LearningConfig(
        enabled=enabled,
        learn_durations=durations,
        learn_times=times,
        min_samples=1,
        preferred_times={"focus": ["08:00-12:30"]},
    )
    model = build_model([OBS], [SIGNAL], cfg, NOW, ZONE)
    assert bool(model.duration_factors) == (enabled and durations)
    assert bool(model.time_preferences) == (enabled and times)
    assert bool(model.explicit_preferences) == enabled
    assert model.min_samples == 1


@pytest.mark.parametrize(
    ("source", "minutes", "factor", "expected", "adjusted"),
    [
        ("ai", 31, 1.4, 45, True),
        ("default", 5, 0.5, 5, True),
        ("todoist", 31, 1.4, 31, False),
        ("ai", 31, 1.004, 31, False),
        ("ai", 31, None, 31, False),
    ],
)
def test_learned_estimator_adjustment_and_base(source, minutes, factor, expected, adjusted):
    estimate = Estimate(minutes, source, 0.7, "focus")
    chain = Mock(spec=EstimatorChain)
    chain.estimate.return_value = estimate
    model = LearnedModel(
        duration_factors={
            "category:focus": DurationFactor("category:focus", factor, 3, 3),
        }
        if factor is not None
        else {}
    )
    context_for = Mock(return_value=CONTEXT)
    estimator = LearnedDurationEstimator(chain, model, context_for, LearningConfig())
    task = TodoistTask("1", "Focus")
    assert estimator.chain is chain
    assert estimator.base(task) is estimate
    context_for.assert_not_called()
    result = estimator.estimate(task)
    if adjusted:
        assert result == replace(estimate, minutes=expected, adjustment=factor)
        context_for.assert_called_once_with(task)
    else:
        assert result is estimate
    chain.estimate.assert_called_with(task)
