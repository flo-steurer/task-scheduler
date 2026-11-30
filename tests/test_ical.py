from dataclasses import replace
from datetime import UTC, datetime
from textwrap import dedent
from zoneinfo import ZoneInfo

import pytest
from icalendar import Calendar

from autoscheduler.calendar import (
    PRODID,
    X_CHUNK,
    X_HASH,
    X_TASK_ID,
    build_event_ics,
    parse_busy_events,
    parse_managed_events,
)
from autoscheduler.domain import EventDraft, Interval

VIENNA = ZoneInfo("Europe/Vienna")


def utc(value: str) -> datetime:
    return datetime.fromisoformat(value).replace(tzinfo=UTC)


def calendar(body: str) -> str:
    return "BEGIN:VCALENDAR\nVERSION:2.0\n" + dedent(body).strip() + "\nEND:VCALENDAR\n"


@pytest.mark.parametrize(
    ("tz", "utc_start", "utc_end", "encoded_start", "encoded_end", "tzid"),
    [
        (None, "2026-04-01T09:00", "2026-04-01T10:00", "20260401T090000Z", "20260401T100000Z", None),
        (VIENNA, "2026-07-01T09:00", "2026-07-01T10:00", "20260701T110000", "20260701T120000", "Europe/Vienna"),
        (VIENNA, "2026-01-01T09:00", "2026-01-01T10:00", "20260101T100000", "20260101T110000", "Europe/Vienna"),
        (VIENNA, "2026-10-25T00:45", "2026-10-25T01:15", "20261025T004500Z", "20261025T011500Z", None),
    ],
    ids=["utc-fallback", "summer", "winter", "ambiguous-end"],
)
def test_build_and_parse_managed_event_round_trip(
    tz, utc_start, utc_end, encoded_start, encoded_end, tzid
):
    draft = EventDraft(
        uid="block@autoscheduler",
        task_id="task-42",
        chunk_index=2,
        chunk_count=3,
        summary="Plan, then write",
        description="Checklist:\n— write\n— edit",
        url="https://app.todoist.com/app/task/task-42",
        interval=Interval(utc(utc_start), utc(utc_end)),
        content_hash="hash",
    )

    ics = build_event_ics(draft, "Task · ", tz=tz)
    parsed = Calendar.from_ical(ics)
    [event] = parsed.walk("VEVENT")
    assert parsed["PRODID"] == PRODID
    assert event["DTSTAMP"].dt.tzinfo is not None
    assert event["DTSTAMP"].to_ical().endswith(b"Z")
    zones = parsed.walk("VTIMEZONE")
    assert [str(zone["TZID"]) for zone in zones] == ([tzid] if tzid else [])
    if zones:
        embedded_tz = zones[0].to_tz(lookup_tzid=False)
        assert draft.interval.start.astimezone(embedded_tz).utcoffset() == event["DTSTART"].dt.utcoffset()
    tzid_param = f";TZID={tzid}" if tzid else ""
    assert f"DTSTART{tzid_param}:{encoded_start}\r\n" in ics
    assert f"DTEND{tzid_param}:{encoded_end}\r\n" in ics
    assert event["DESCRIPTION"] == draft.description
    assert str(event["URL"]) == draft.url
    assert event["CATEGORIES"].cats == ["Autoscheduler"]
    assert event["TRANSP"] == "OPAQUE"
    assert event[X_TASK_ID] == "task-42"
    assert event[X_CHUNK] == "2"
    assert event[X_HASH] == "hash"
    assert not parsed.walk("VALARM")

    [managed] = parse_managed_events(ics, "/block.ics", '"5"', ZoneInfo("UTC"))
    assert managed.uid == draft.uid
    assert managed.href == "/block.ics"
    assert managed.etag == '"5"'
    assert managed.interval == draft.interval
    assert managed.interval.start.tzinfo is UTC
    assert managed.summary == "Task · Plan, then write"
    assert managed.description == draft.description
    assert managed.url == draft.url
    assert managed.task_id == "task-42"
    assert managed.chunk_index == 2
    assert managed.content_hash == "hash"

    [busy] = parse_busy_events(ics, "Work", draft.interval, ZoneInfo("UTC"))
    assert busy.interval == draft.interval

    missed = replace(draft, summary=f"✗ {managed.summary}", apply_title_prefix=False)
    [missed_event] = Calendar.from_ical(build_event_ics(missed, "Task · ")).walk("VEVENT")
    assert missed_event["SUMMARY"] == "✗ Task · Plan, then write"


def test_parse_managed_missing_metadata_duration_and_start():
    ics = calendar("""
        BEGIN:VEVENT
        UID:floating
        DTSTART:20260401T100000
        DURATION:PT30M
        END:VEVENT
        BEGIN:VEVENT
        UID:date-only
        DTSTART;VALUE=DATE:20260402
        END:VEVENT
        BEGIN:VEVENT
        UID:missing-start
        END:VEVENT
    """)
    floating, date_only = parse_managed_events(ics, "/event.ics", None, VIENNA)
    assert floating.task_id is None
    assert floating.content_hash is None
    assert floating.chunk_index == 0
    assert floating.interval == Interval(utc("2026-04-01T08:00"), utc("2026-04-01T08:30"))
    midnight = utc("2026-04-01T22:00")
    assert date_only.interval == Interval(midnight, midnight)


def test_expand_rrule_rdate_exdate_and_overridden_instances():
    ics = calendar("""
        BEGIN:VEVENT
        UID:daily
        DTSTART:20260401T090000Z
        DTEND:20260401T100000Z
        RRULE:FREQ=DAILY;COUNT=5
        RDATE:20260406T090000Z
        EXDATE:20260402T090000Z
        SUMMARY:Original
        END:VEVENT
        BEGIN:VEVENT
        UID:daily
        RECURRENCE-ID:20260403T090000Z
        DTSTART:20260403T140000Z
        DTEND:20260403T153000Z
        SUMMARY:Moved
        END:VEVENT
        BEGIN:VEVENT
        UID:daily
        RECURRENCE-ID:20260404T090000Z
        STATUS:CANCELLED
        END:VEVENT
    """)
    window = Interval(utc("2026-04-01T09:30"), utc("2026-04-06T10:00"))

    events = parse_busy_events(ics, "Work", window, VIENNA)

    assert {event.uid for event in events} == {
        "daily#2026-04-01T09:00:00+00:00",
        "daily#2026-04-03T14:00:00+00:00",
        "daily#2026-04-05T09:00:00+00:00",
        "daily#2026-04-06T09:00:00+00:00",
    }
    [moved] = [event for event in events if event.summary == "Moved"]
    assert moved.interval == Interval(utc("2026-04-03T14:00"), utc("2026-04-03T15:30"))
    assert moved.calendar == "Work"


def test_all_day_is_local_midnight_across_the_dst_transition():
    ics = calendar("""
        BEGIN:VEVENT
        UID:trip
        DTSTART;VALUE=DATE:20260328
        DTEND;VALUE=DATE:20260330
        END:VEVENT
        BEGIN:VEVENT
        UID:single-day
        DTSTART;VALUE=DATE:20260330
        END:VEVENT
    """)
    window = Interval(utc("2026-03-28T12:00"), utc("2026-03-30T12:00"))

    trip, single_day = sorted(
        parse_busy_events(ics, "Home", window, VIENNA), key=lambda event: event.interval.start
    )

    assert trip.uid == "trip"
    assert trip.all_day
    assert trip.interval == Interval(utc("2026-03-27T23:00"), utc("2026-03-29T22:00"))
    assert single_day.all_day
    assert single_day.interval == Interval(utc("2026-03-29T22:00"), utc("2026-03-30T22:00"))


def test_busy_tzid_floating_status_and_exact_window():
    ics = calendar("""
        BEGIN:VTIMEZONE
        TZID:Custom-Three-Hour-Zone
        BEGIN:STANDARD
        DTSTART:19700101T000000
        TZOFFSETFROM:+0300
        TZOFFSETTO:+0300
        END:STANDARD
        END:VTIMEZONE
        BEGIN:VEVENT
        UID:custom-zone
        DTSTART;TZID=Custom-Three-Hour-Zone:20260401T130000
        DTEND;TZID=Custom-Three-Hour-Zone:20260401T140000
        STATUS:TENTATIVE
        TRANSP:TRANSPARENT
        END:VEVENT
        BEGIN:VEVENT
        UID:floating
        DTSTART:20260401T123000
        DURATION:PT30M
        END:VEVENT
        BEGIN:VEVENT
        UID:cancelled
        DTSTART:20260401T100000Z
        DTEND:20260401T110000Z
        STATUS:CANCELLED
        END:VEVENT
        BEGIN:VEVENT
        UID:past
        DTSTART:20260401T090000Z
        DTEND:20260401T100000Z
        END:VEVENT
        BEGIN:VEVENT
        UID:future
        DTSTART:20260401T110000Z
        DTEND:20260401T120000Z
        END:VEVENT
    """)
    window = Interval(utc("2026-04-01T10:00"), utc("2026-04-01T11:00"))

    results = {event.uid: event for event in parse_busy_events(ics, "Work", window, VIENNA)}

    assert set(results) == {"custom-zone", "floating"}
    assert results["custom-zone"].interval == window
    assert results["custom-zone"].transparent
    assert results["custom-zone"].tentative
    assert results["floating"].interval == Interval(utc("2026-04-01T10:30"), window.end)
    assert not results["floating"].all_day
    assert not results["floating"].transparent
    assert not results["floating"].tentative
