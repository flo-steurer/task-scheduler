"""Serialize scheduler events and interpret calendar data without network access."""

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import recurring_ical_events
from icalendar import Calendar, Event, Timezone

from ..domain import BusyEvent, EventDraft, Interval, ManagedEvent

X_TASK_ID = "X-AUTOSCHEDULER-TASK-ID"
X_CHUNK = "X-AUTOSCHEDULER-CHUNK"
X_HASH = "X-AUTOSCHEDULER-HASH"
PRODID = "-//autoscheduler//EN"


def build_event_ics(
    draft: EventDraft, title_prefix: str = "", *, tz: ZoneInfo | None = None
) -> str:
    calendar = Calendar()
    calendar.add("PRODID", PRODID)
    calendar.add("VERSION", "2.0")
    if not draft.apply_title_prefix:
        title_prefix = ""

    start = draft.interval.start.astimezone(tz or UTC)
    end = draft.interval.end.astimezone(tz or UTC)
    # A TZID time in the repeated hour represents the first occurrence in iCalendar.
    if start.fold or end.fold:
        start, end = start.astimezone(UTC), end.astimezone(UTC)

    event = Event()
    event.add("UID", draft.uid)
    event.add("DTSTAMP", datetime.now(UTC))
    event.add("DTSTART", start)
    event.add("DTEND", end)
    event.add("SUMMARY", title_prefix + draft.summary)
    event.add("DESCRIPTION", draft.description)
    event.add("URL", draft.url)
    event.add("CATEGORIES", "Autoscheduler")
    event.add("TRANSP", "OPAQUE")
    event.add(X_TASK_ID, draft.task_id)
    event.add(X_CHUNK, str(draft.chunk_index))
    event.add(X_HASH, draft.content_hash)
    calendar.add_component(event)
    calendar.add_missing_timezones(
        first_date=min(Timezone.DEFAULT_FIRST_DATE, start.date()),
        last_date=max(Timezone.DEFAULT_LAST_DATE, end.date()),
    )
    return calendar.to_ical().decode("utf-8")


def _as_utc(value: date | datetime, tz: ZoneInfo) -> datetime:
    if not isinstance(value, datetime):
        value = datetime.combine(value, time.min, tz)
    elif value.tzinfo is None:
        value = value.replace(tzinfo=tz)
    return value.astimezone(UTC)


def parse_managed_events(
    ics_text: str, href: str, etag: str | None, tz: ZoneInfo
) -> list[ManagedEvent]:
    events = []
    for event in Calendar.from_ical(ics_text).walk("VEVENT"):
        if "DTSTART" not in event:
            continue
        start = event.decoded("DTSTART")
        if "DTEND" in event:
            end = event.decoded("DTEND")
        else:
            end = start + event.decoded("DURATION", timedelta())
        task_id = event.get(X_TASK_ID)
        content_hash = event.get(X_HASH)
        try:
            chunk_index = int(event.get(X_CHUNK, 0))
        except ValueError:
            chunk_index = 0
        events.append(
            ManagedEvent(
                uid=str(event.get("UID", "")),
                href=href,
                etag=etag,
                interval=Interval(_as_utc(start, tz), _as_utc(end, tz)),
                summary=str(event.get("SUMMARY", "")),
                task_id=str(task_id) if task_id is not None else None,
                chunk_index=chunk_index,
                content_hash=str(content_hash) if content_hash is not None else None,
                description=str(event.get("DESCRIPTION", "")),
                url=str(event.get("URL", "")),
            )
        )
    return events


def parse_busy_events(
    ics_text: str, calendar_name: str, window: Interval, tz: ZoneInfo
) -> list[BusyEvent]:
    calendar = Calendar.from_ical(ics_text)
    recurring_uids = set()
    for event in calendar.walk("VEVENT"):
        if any(key in event for key in ("RRULE", "RDATE", "EXDATE", "RECURRENCE-ID")):
            recurring_uids.add(str(event.get("UID", "")))
        # Cancellation messages can omit DTSTART. Keep detached cancellations in the
        # series so the expander can suppress the original occurrence.
        if "DTSTART" not in event and str(event.get("STATUS", "")).upper() == "CANCELLED":
            if "RECURRENCE-ID" in event:
                event["DTSTART"] = event["RECURRENCE-ID"]
            else:
                calendar.subcomponents.remove(event)

    # Local query bounds give the expander a timezone for floating and DATE values.
    # Query whole local days, then compare exact UTC instants, including at DST folds.
    local_start = window.start.astimezone(tz).date()
    local_end = window.end.astimezone(tz).date() + timedelta(days=1)
    start_bound = datetime.combine(local_start, time.min, tz)
    end_bound = datetime.combine(local_end, time.min, tz)
    utc_window = Interval(window.start.astimezone(UTC), window.end.astimezone(UTC))
    events = []
    for event in recurring_ical_events.of(calendar).between(start_bound, end_bound):
        status = str(event.get("STATUS", "")).upper()
        if status == "CANCELLED":
            continue
        start = event.decoded("DTSTART")
        end = event.decoded("DTEND")
        interval = Interval(_as_utc(start, tz), _as_utc(end, tz))
        if not interval.overlaps(utc_window):
            continue
        uid = str(event.get("UID", ""))
        if uid in recurring_uids:
            uid = f"{uid}#{interval.start.isoformat()}"
        events.append(
            BusyEvent(
                uid=uid,
                calendar=calendar_name,
                summary=str(event.get("SUMMARY", "")),
                interval=interval,
                all_day=not isinstance(start, datetime),
                transparent=str(event.get("TRANSP", "")).upper() == "TRANSPARENT",
                tentative=status == "TENTATIVE",
            )
        )
    return events
