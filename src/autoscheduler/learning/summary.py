"""Human-readable summary of what has been learned (for the API and CLI)."""

from __future__ import annotations

from collections.abc import Sequence

from .model import DurationObservation, LearnedModel, TimeSignal

THRESHOLD = 0.3


def hour_ranges(hours: Sequence[float], predicate) -> list[str]:
    """Group consecutive hours matching ``predicate`` into "08:00–12:00" ranges."""
    ranges: list[str] = []
    start: int | None = None
    for hour in range(25):
        inside = hour < 24 and predicate(hours[hour])
        if inside and start is None:
            start = hour
        elif not inside and start is not None:
            ranges.append(f"{start:02d}:00–{hour:02d}:00")
            start = None
    return ranges


def _describe(hours: Sequence[float]) -> dict:
    return {
        "preferred": hour_ranges(hours, lambda v: v >= THRESHOLD),
        "avoided": hour_ranges(hours, lambda v: v < -THRESHOLD),  # config default is -0.3
        "hours": list(hours),
    }


def summarize(
    model: LearnedModel,
    observations: Sequence[DurationObservation] = (),
    signals: Sequence[TimeSignal] = (),
) -> dict:
    return {
        "evidence": {
            "duration_observations": len(observations),
            "time_signals": len(signals),
            "min_samples": model.min_samples,
        },
        "duration_factors": [
            {"key": f.key, "factor": f.factor, "samples": f.samples}
            for f in sorted(model.duration_factors.values(), key=lambda f: (-f.samples, f.key))
        ],
        "time_preferences": [
            {"key": p.key, "source": "learned", "samples": p.samples, **_describe(p.hours)}
            for p in sorted(model.time_preferences.values(), key=lambda p: (-p.samples, p.key))
        ]
        + [
            {"key": key, "source": "config", "samples": None, **_describe(hours)}
            for key, hours in sorted(model.explicit_preferences.items())
        ],
    }
