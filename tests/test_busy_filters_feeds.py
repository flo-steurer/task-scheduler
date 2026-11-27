"""Busy-event filters, ICS feed subscriptions and their effect on planning."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest

from autoscheduler.calendar import IcsFeedReader, ignore_reason
from autoscheduler.config import CalendarConfig, IcsFeed, Settings
from autoscheduler.db import Database
from autoscheduler.domain import BusyEvent, Interval, TodoistTask
from autoscheduler.reconcile import Reconciler

from .fakes import FakeCalendar, FakeTodoist

VIE = ZoneInfo("Europe/Vienna")
MON = datetime(2026, 11, 30, tzinfo=VIE)


def at(hour: int, minute: int = 0, day: int = 0) -> datetime:
    return (MON + timedelta(days=day, hours=hour, minutes=minute)).astimezone(UTC)


def ev(summary: str, start: datetime, end: datetime, calendar: str = "Uni", **flags) -> BusyEvent:
    return BusyEvent("u", calendar, summary, Interval(start, end), **flags)


# ----------------------------------------------------------------------------- filters
def test_filters_by_flags_title_length_and_calendar_rules():
    cfg = CalendarConfig.model_validate(
        {
            "ignore_event_titles": ["^Anmeldebeginn"],
            "calendar_rules": {"Uni": {"ignore_titles": ["kreuzerl"], "ignore_longer_than_hours": 8}},
        }
    )
    lecture = ev("VU Verteilte Systeme", at(13), at(15))
    assert ignore_reason(lecture, cfg) is None
    assert ignore_reason(ev("DSLab", at(8), at(21)), cfg) == "longer than 8 h"
    assert ignore_reason(ev("Kreuzerlliste UE", at(8), at(9)), cfg).startswith("title")
    assert ignore_reason(ev("Anmeldebeginn: X", at(18), at(19), "Work"), cfg).startswith("title")
    assert ignore_reason(ev("Marker", at(18), at(18)), cfg) == "no duration"
    # The hour limit only applies to the calendar it is configured for.
    assert ignore_reason(ev("Conference", at(8), at(21), "Work"), cfg) is None
    assert ignore_reason(ev("Trip", at(0), at(0, day=1), all_day=True), cfg) == "all-day"
    assert ignore_reason(ev("Free", at(9), at(10), transparent=True), cfg) == "shown as free"


def test_global_hour_limit_can_be_overridden_per_calendar():
    cfg = CalendarConfig.model_validate(
        {
            "ignore_events_longer_than_hours": 4,
            "calendar_rules": {"Work": {"ignore_longer_than_hours": 12}},
        }
    )
    long = (at(8), at(18))
    assert ignore_reason(ev("Lab", *long, "Uni"), cfg) == "longer than 4 h"
    assert ignore_reason(ev("Workshop", *long, "Work"), cfg) is None


def test_invalid_patterns_and_feed_urls_are_rejected():
    with pytest.raises(ValueError, match="invalid title pattern"):
        CalendarConfig.model_validate({"ignore_event_titles": ["("]})
    with pytest.raises(ValueError, match="must start with"):
        IcsFeed(name="x", url="ftp://example.com/a.ics")
    assert IcsFeed(name="x", url="webcal://example.com/a.ics").url == "https://example.com/a.ics"


# ----------------------------------------------------------------------------- feeds
ICS = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//test//EN
BEGIN:VEVENT
UID:lecture-1
DTSTART:20261130T120000Z
DTEND:20261130T140000Z
SUMMARY:VU Verteilte Systeme
END:VEVENT
BEGIN:VEVENT
UID:weekly
DTSTART;TZID=Europe/Vienna:20261201T090000
DTEND;TZID=Europe/Vienna:20261201T100000
RRULE:FREQ=WEEKLY;COUNT=3
SUMMARY:UE Statistik
END:VEVENT
END:VCALENDAR
"""


class FeedServer:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.status = 200
        self.body = ICS

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.status != 200:
            return httpx.Response(self.status)
        if request.headers.get("If-None-Match") == '"v1"':
            return httpx.Response(304)
        return httpx.Response(200, text=self.body, headers={"ETag": '"v1"'})


@pytest.fixture
def feed_env():
    server = FeedServer()
    clock = {"now": at(8)}
    reader = IcsFeedReader(
        [IcsFeed(name="TU", url="webcal://uni.example/cal.ics?token=SECRET", refresh_minutes=30)],
        VIE,
        http=httpx.Client(transport=httpx.MockTransport(server)),
        clock=lambda: clock["now"],
    )
    return server, clock, reader


def test_feed_events_are_parsed_with_recurrences(feed_env):
    server, clock, reader = feed_env
    events = reader.list_busy_events(Interval(at(0), at(0, day=21)))
    assert sorted(e.summary for e in events) == ["UE Statistik"] * 3 + ["VU Verteilte Systeme"]
    assert {e.calendar for e in events} == {"TU"}
    assert str(server.requests[0].url).startswith("https://uni.example/")
    assert reader.warnings == []


def test_feed_is_cached_and_refreshed_conditionally(feed_env):
    server, clock, reader = feed_env
    window = Interval(at(0), at(0, day=7))
    reader.list_busy_events(window)
    clock["now"] += timedelta(minutes=10)
    reader.list_busy_events(window)
    assert len(server.requests) == 1  # within refresh interval: no request
    clock["now"] += timedelta(minutes=30)
    assert len(reader.list_busy_events(window)) == 2
    assert len(server.requests) == 2
    assert server.requests[1].headers["If-None-Match"] == '"v1"'


def test_failed_refresh_uses_last_copy_and_never_leaks_the_url(feed_env):
    server, clock, reader = feed_env
    window = Interval(at(0), at(0, day=7))
    reader.list_busy_events(window)
    server.status = 503
    clock["now"] += timedelta(hours=1)
    assert len(reader.list_busy_events(window)) == 2
    assert "using copy" in reader.warnings[0] and "SECRET" not in reader.warnings[0]
    # It retries on the next call rather than waiting another refresh interval.
    clock["now"] += timedelta(minutes=5)
    reader.list_busy_events(window)
    assert len(server.requests) == 3


def test_unreachable_feed_without_copy_is_a_warning_not_a_failure(feed_env):
    server, clock, reader = feed_env
    server.body = "<html>login</html>"
    assert reader.list_busy_events(Interval(at(0), at(0, day=7))) == []
    assert "could not be loaded" in reader.warnings[0]
    assert "SECRET" not in reader.warnings[0]


# ----------------------------------------------------------------------------- planning
class FakeFeeds:
    def __init__(self, events: list[BusyEvent]) -> None:
        self.events = events
        self.warnings: list[str] = []

    def list_busy_events(self, window: Interval) -> list[BusyEvent]:
        return [e for e in self.events if e.interval.overlaps(window)]

    def close(self) -> None:
        pass


def test_feed_events_block_time_and_ignored_ones_do_not():
    settings = Settings.model_validate(
        {
            "timezone": "Europe/Vienna",
            "todoist": {"include_undated": True},
            "calendar": {"calendar_rules": {"TU": {"ignore_longer_than_hours": 8}}},
            "scheduling": {
                "working_hours": {"mon": ["09:00-17:00"]},
                "breaks": [],
                "buffer_before_events_minutes": 0,
                "buffer_after_events_minutes": 0,
                "gap_between_tasks_minutes": 0,
                "lead_time_minutes": 0,
                "allow_splitting": False,
                "horizon_days": 1,
            },
        }
    )
    feeds = FakeFeeds(
        [
            ev("DSLab open", at(8), at(21), "TU"),  # ignored: too long
            ev("Lecture", at(9), at(11), "TU"),  # blocks
        ]
    )
    feeds.warnings = ["Calendar feed 'X': could not be loaded"]
    todoist, cal = FakeTodoist(), FakeCalendar()
    todoist.put(TodoistTask(id="A", content="Task A", duration_minutes=60))
    rec = Reconciler(settings, Database(":memory:"), todoist, cal,
                     clock=lambda: at(8), feeds=feeds)
    report = rec.run_cycle()
    (block,) = cal.by_task("A")
    assert block.interval.start == at(11)
    assert "Calendar feed 'X': could not be loaded" in report.warnings
