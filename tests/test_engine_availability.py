from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from autoscheduler.config import SchedulingConfig
from autoscheduler.domain import Interval
from autoscheduler.engine import free_intervals

VIENNA = ZoneInfo("Europe/Vienna")


def interval(start: str, end: str) -> Interval:
    return Interval(datetime.fromisoformat(start), datetime.fromisoformat(end))


def test_working_hours_clipping_merging_breaks_and_buffers() -> None:
    cfg = SchedulingConfig(
        working_hours={"mon": ["11:00-17:00", "09:00-12:00"]},
        breaks=[
            {"start": "12:00", "end": "13:00", "days": ["mon"]},
            {"start": "15:00", "end": "16:00", "days": ["tue"]},
        ],
        buffer_before_events_minutes=10,
        buffer_after_events_minutes=15,
        gap_between_tasks_minutes=5,
    )
    window = interval("2026-02-02T09:15+01:00", "2026-02-02T16:45+01:00")
    busy = [
        interval("2026-02-02T10:25+01:00", "2026-02-02T11:00+01:00"),
        interval("2026-02-02T09:00Z", "2026-02-02T09:30Z"),
    ]
    fixed = [interval("2026-02-02T14:00+01:00", "2026-02-02T14:30+01:00")]

    free = free_intervals(window, busy, cfg, VIENNA, fixed=fixed)

    assert free == [
        interval("2026-02-02T08:15Z", "2026-02-02T08:50Z"),
        interval("2026-02-02T10:15Z", "2026-02-02T11:00Z"),
        interval("2026-02-02T12:00Z", "2026-02-02T12:55Z"),
        interval("2026-02-02T13:35Z", "2026-02-02T15:45Z"),
    ]
    assert all(item.start.tzinfo is UTC and item.end.tzinfo is UTC for item in free)


def test_weekend_and_busy_buffer_reaching_into_window() -> None:
    cfg = SchedulingConfig(breaks=[], buffer_after_events_minutes=20)
    window = interval("2026-02-06T16:00+01:00", "2026-02-09T09:30+01:00")
    busy = [interval("2026-02-06T15:00+01:00", "2026-02-06T15:50+01:00")]
    assert free_intervals(window, busy, cfg, VIENNA) == [
        interval("2026-02-06T15:10Z", "2026-02-06T16:00Z"),
        interval("2026-02-09T08:00Z", "2026-02-09T08:30Z"),
    ]


@pytest.mark.parametrize(
    ("day", "expected"),
    [
        ("2026-03-29", [("2026-03-29T00:00Z", "2026-03-29T02:00Z")]),
        (
            "2026-10-25",
            [
                ("2026-10-24T23:00Z", "2026-10-25T00:15Z"),
                ("2026-10-25T00:45Z", "2026-10-25T01:15Z"),
                ("2026-10-25T01:45Z", "2026-10-25T03:00Z"),
            ],
        ),
    ],
)
def test_dst_skips_missing_breaks_and_applies_repeated_breaks(
    day: str, expected: list[tuple[str, str]]
) -> None:
    cfg = SchedulingConfig(
        working_hours={"sun": "01:00-04:00"},
        breaks=[{"start": "02:15", "end": "02:45", "days": ["sun"]}],
    )
    offset = "+01:00" if day == "2026-03-29" else "+02:00"
    window = interval(f"{day}T00:00{offset}", f"{day}T08:00{offset}")
    assert free_intervals(window, [], cfg, VIENNA) == [interval(*bounds) for bounds in expected]


def test_working_hours_inside_fall_back_hour_are_available_in_both_folds() -> None:
    cfg = SchedulingConfig(working_hours={"sun": "02:15-02:45"}, breaks=[])
    window = interval("2026-10-25T00:00Z", "2026-10-25T03:00Z")
    assert free_intervals(window, [], cfg, VIENNA) == [
        interval("2026-10-25T00:15Z", "2026-10-25T00:45Z"),
        interval("2026-10-25T01:15Z", "2026-10-25T01:45Z"),
    ]
