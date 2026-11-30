"""End-to-end tests of the scheduling cycle using in-memory fakes."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from autoscheduler.__main__ import _print_report
from autoscheduler.calendar import build_event_ics, parse_managed_events
from autoscheduler.config import DueDateMode, Settings
from autoscheduler.db import Database
from autoscheduler.domain import BlockStatus, Interval, TodoistTask
from autoscheduler.ports import ConflictError, GatewayError
from autoscheduler.reconcile import Reconciler

from .fakes import FakeCalendar, FakeTodoist

VIE = ZoneInfo("Europe/Vienna")


def local(day: int, hour: int, minute: int = 0) -> datetime:
    """Local Vienna wall-clock time, ``day`` days after Monday 2026-11-30, as aware UTC."""
    return (datetime(2026, 11, 30, hour, minute, tzinfo=VIE) + timedelta(days=day)).astimezone(UTC)


class Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def env():
    settings = Settings.model_validate(
        {
            "timezone": "Europe/Vienna",
            # Most tests use undated tasks for brevity.
            "todoist": {"include_undated": True, "max_days_until_due": None},
            "scheduling": {
                "working_hours": {d: ["09:00-17:00"] for d in ["mon", "tue", "wed", "thu", "fri"]},
                "breaks": ["12:00-13:00"],
                "buffer_before_events_minutes": 5,
                "buffer_after_events_minutes": 5,
                "gap_between_tasks_minutes": 5,
                "lead_time_minutes": 10,
                "granularity_minutes": 5,
                "horizon_days": 7,
            },
        }
    )
    db = Database(":memory:")
    todoist = FakeTodoist()
    cal = FakeCalendar()
    clock = Clock(local(0, 8))  # Monday 08:00 local
    rec = Reconciler(settings, db, todoist, cal, clock=clock)
    return settings, db, todoist, cal, clock, rec


def task(id: str, minutes: int | None = 60, priority: int = 1, **kw) -> TodoistTask:
    return TodoistTask(id=id, content=f"Task {id}", project_id="p1", priority=priority,
                       duration_minutes=minutes, **kw)


def test_schedules_into_free_slot_and_is_idempotent(env):
    settings, db, todoist, cal, clock, rec = env
    todoist.put(task("A", 60, priority=4))
    cal.add_busy(local(0, 9), local(0, 10))

    report = rec.run_cycle()
    events = cal.by_task("A")
    assert len(events) == 1
    ev = events[0]
    assert ev.interval == Interval(local(0, 10, 5), local(0, 11, 5))
    assert report.counts() == {"create": 1}
    assert cal.drafts[ev.href].url == "https://app.todoist.com/app/task/A"

    report2 = rec.run_cycle()
    assert report2.actions == []
    assert len(cal.events) == 1
    assert todoist.label_calls == []  # Todoist is never modified (deadline/due untouched)


def test_legacy_utc_block_refreshes_once_without_detecting_a_manual_move(env):
    settings, db, todoist, cal, _, rec = env
    todoist.put(task("A"))
    rec.run_cycle()
    [block] = db.active_blocks()
    draft = cal.drafts[block.href]
    legacy_hash = hashlib.sha256(
        f"{draft.summary}\x00{draft.description}\x00{draft.url}".encode()
    ).hexdigest()[:16]
    legacy_ics = build_event_ics(replace(draft, content_hash=legacy_hash))
    [legacy_event] = parse_managed_events(legacy_ics, block.href, block.etag, settings.tz)
    cal.events[block.href] = legacy_event
    db.update_block(block.id, content_hash=legacy_hash)

    refreshed = rec.run_cycle()

    assert refreshed.counts() == {"refresh": 1}
    assert refreshed.locked == []
    event = cal.events[block.href]
    local_ics = build_event_ics(cal.drafts[block.href], tz=settings.tz)
    [local_event] = parse_managed_events(local_ics, block.href, event.etag, settings.tz)
    cal.events[block.href] = local_event
    assert local_event.interval == block.written_interval
    assert rec.run_cycle().actions == []
    assert db.feedback("manual_move") == []


def test_new_appointment_moves_block_instead_of_duplicating(env):
    settings, db, todoist, cal, clock, rec = env
    todoist.put(task("A", 60))
    rec.run_cycle()
    (ev,) = cal.by_task("A")
    cal.add_busy(ev.interval.start, ev.interval.end, summary="Urgent call")

    report = rec.run_cycle()
    assert report.counts() == {"move": 1}
    (moved,) = cal.by_task("A")
    assert moved.uid == ev.uid
    assert not moved.interval.overlaps(Interval(ev.interval.start, ev.interval.end))


def test_manual_move_is_locked_and_preserved(env):
    settings, db, todoist, cal, clock, rec = env
    todoist.put(task("A", 60))
    rec.run_cycle()
    (ev,) = cal.by_task("A")
    target = Interval(local(1, 14), local(1, 15))  # user drags it to Tuesday 14:00
    cal.user_move(ev.href, target)

    report = rec.run_cycle()
    assert report.locked == ["A"]
    (block,) = db.active_blocks()
    assert block.status == BlockStatus.LOCKED
    # A conflicting appointment does not move a locked block, and no extra block appears.
    cal.add_busy(local(1, 14), local(1, 15))
    report = rec.run_cycle()
    assert [e.interval for e in cal.by_task("A")] == [target]
    assert report.counts().get("create", 0) == 0
    assert db.feedback("manual_move")


def test_completed_task_removes_future_blocks(env):
    settings, db, todoist, cal, clock, rec = env
    todoist.put(task("A", 30))
    rec.run_cycle()
    assert cal.by_task("A")
    todoist.complete("A")
    report = rec.run_cycle()
    assert cal.by_task("A") == []
    assert report.completed == ["A"]


def test_deleted_task_removes_future_blocks(env):
    settings, db, todoist, cal, clock, rec = env
    todoist.put(task("A", 30))
    rec.run_cycle()
    todoist.delete("A")
    rec.run_cycle()
    assert cal.by_task("A") == []


def test_user_deleted_event_skips_that_day(env):
    settings, db, todoist, cal, clock, rec = env
    todoist.put(task("A", 30))
    rec.run_cycle()
    (ev,) = cal.by_task("A")
    deleted_day = ev.interval.start.astimezone(VIE).date()
    cal.user_delete(ev.href)

    report = rec.run_cycle()
    assert report.user_deleted == ["A"]
    (new,) = cal.by_task("A")
    assert new.interval.start.astimezone(VIE).date() > deleted_day


def test_missed_block_is_rescheduled_and_kept_as_history(env):
    settings, db, todoist, cal, clock, rec = env
    todoist.put(task("A", 30))
    rec.run_cycle()
    (ev,) = cal.by_task("A")
    clock.now = ev.interval.end + timedelta(hours=1)
    # Preserve the already-written title and notes when the task has since changed.
    description = ev.description + "\nA note added in Calendar."
    cal.events[ev.href] = replace(ev, description=description)
    todoist.put(replace(todoist.tasks["A"], content="Renamed task"))

    report = rec.run_cycle()
    assert report.missed == ["A"]
    assert report.counts() == {"missed": 1, "create": 1}
    missed, upcoming = cal.by_task("A")
    assert missed.uid == ev.uid
    assert missed.interval == ev.interval
    assert missed.summary == f"✗ {ev.summary}"
    assert missed.description == f"{description}\n\nMissed – the task was still open after this block."
    assert upcoming.interval.start >= clock.now
    assert upcoming.summary == "Renamed task"

    block = db.block_by_uid(ev.uid)
    assert block.status == BlockStatus.MISSED
    assert block.written_interval == missed.interval
    assert block.etag == missed.etag != ev.etag
    assert block.content_hash == missed.content_hash != ev.content_hash

    following = rec.run_cycle()
    assert following.locked == []
    assert following.user_deleted == []
    assert all(action.uid != missed.uid for action in following.actions)
    todoist.complete("A")
    rec.run_cycle()
    assert cal.by_task("A") == [missed]
    assert cal.ops.count(("update", missed.uid)) == 1


@pytest.mark.parametrize(
    ("keep_past_blocks", "marker", "action_kind"),
    [(True, "", None), (False, "✗ ", "delete"), (True, "Missed: ", "missed")],
)
def test_missed_block_history_settings(env, keep_past_blocks, marker, action_kind):
    settings, db, todoist, cal, clock, rec = env
    settings.scheduling.keep_past_blocks = keep_past_blocks
    settings.scheduling.missed_block_marker = marker
    todoist.put(task("A", 30))
    rec.run_cycle()
    (ev,) = cal.by_task("A")
    clock.now = ev.interval.end + timedelta(hours=1)

    report = rec.run_cycle()
    assert report.missed == ["A"]
    assert [action.kind for action in report.actions if action.uid == ev.uid] == (
        [action_kind] if action_kind else []
    )
    if keep_past_blocks:
        past_event = cal.events[ev.href]
        assert past_event.summary == marker + ev.summary
        if not marker:
            assert past_event == ev
    else:
        assert ev.href not in cal.events


def test_dry_run_previews_miss_without_consuming_calendar_update(env):
    settings, db, todoist, cal, clock, rec = env
    todoist.put(task("A", 60))
    rec.run_cycle()
    (ev,) = cal.by_task("A")
    clock.now = ev.interval.end + timedelta(hours=1)

    preview = rec.run_cycle(dry_run=True)
    assert preview.missed == ["A"]
    assert preview.counts() == {"missed": 1, "create": 1}
    assert cal.by_task("A") == [ev]
    assert cal.ops == [("create", ev.uid)]
    assert db.block_by_uid(ev.uid).status == BlockStatus.PLANNED
    assert db.feedback("missed") == []

    live = rec.run_cycle()
    assert live.counts() == preview.counts()
    assert live.plan == preview.plan
    assert cal.events[ev.href].summary == f"✗ {ev.summary}"


@pytest.mark.parametrize(
    ("error", "warning"),
    [(ConflictError("ETag mismatch"), "event changed concurrently"),
     (GatewayError("test failure"), "test failure")],
)
def test_missed_marker_update_failure_is_warned_and_attempted_once(env, monkeypatch, error, warning):
    settings, db, todoist, cal, clock, rec = env
    todoist.put(task("A", 30))
    rec.run_cycle()
    (ev,) = cal.by_task("A")
    clock.now = ev.interval.end + timedelta(hours=1)
    attempts = []
    update_event = cal.update_event

    def failed_update(href, draft, etag):
        if href == ev.href:
            attempts.append((href, etag))
            raise error
        return update_event(href, draft, etag)

    monkeypatch.setattr(cal, "update_event", failed_update)
    report = rec.run_cycle()
    assert report.missed == ["A"]
    assert report.counts() == {"create": 1}
    assert report.errors == []
    assert any(warning in message for message in report.warnings)
    assert cal.events[ev.href] == ev
    assert db.block_by_uid(ev.uid).status == BlockStatus.MISSED
    assert rec.run_cycle().warnings == []
    assert attempts == [(ev.href, ev.etag)]


def test_title_change_refreshes_event_text(env):
    settings, db, todoist, cal, clock, rec = env
    t = todoist.put(task("A", 30))
    rec.run_cycle()
    t2 = TodoistTask(**{**{k: getattr(t, k) for k in TodoistTask.__slots__}, "content": "Renamed"})
    todoist.put(t2)
    report = rec.run_cycle()
    assert report.counts() == {"refresh": 1}
    (ev,) = cal.by_task("A")
    assert cal.drafts[ev.href].summary == "Renamed"


def test_due_date_slip_refreshes_all_chunks_and_is_reported(env, capsys):
    settings, _, todoist, cal, _, rec = env
    due = date(2026, 11, 30)
    todoist.put(task("A", 180, due_date=due))
    cal.add_busy(local(0, 10, 35), local(0, 17))
    settings.scheduling.due_date_mode = DueDateMode.IGNORE
    rec.run_cycle()
    before = cal.by_task("A")
    assert [event.interval.start.astimezone(VIE).date() for event in before] == [
        due,
        due + timedelta(days=1),
    ]

    settings.scheduling.due_date_mode = DueDateMode.TARGET_DATE
    report = rec.run_cycle()
    assert report.counts() == {"refresh": 2}
    assert report.due_date_slips == {"A": due.isoformat()}
    assert report.deadline_misses == {}
    assert [row["late"] for row in report.plan] == [due.isoformat()] * 2
    note = "⚠ After due date (Mon 2026-11-30)."
    for index, event in enumerate(cal.by_task("A"), start=1):
        prior = before[index - 1]
        assert event.uid == prior.uid
        assert event.content_hash != prior.content_hash
        draft = cal.drafts[event.href]
        assert draft.summary == f"⚠ Task A ({index}/2)"
        assert note in draft.description

    _print_report(report, settings)
    output = capsys.readouterr().out
    assert output.count("! after due date Task A: due Mon 30.11, planned Tue 01.12") == 1
    assert rec.run_cycle().actions == []

    settings.scheduling.mark_late_blocks = False
    report = rec.run_cycle()
    assert report.counts() == {"refresh": 2}
    assert report.due_date_slips == {"A": due.isoformat()}
    for index, event in enumerate(cal.by_task("A"), start=1):
        draft = cal.drafts[event.href]
        assert draft.summary == f"Task A ({index}/2)"
        assert note in draft.description


def test_lost_database_adopts_existing_events(env):
    settings, db, todoist, cal, clock, rec = env
    todoist.put(task("A", 30))
    rec.run_cycle()
    assert len(cal.events) == 1

    fresh = Reconciler(settings, Database(":memory:"), todoist, cal, clock=clock)
    report = fresh.run_cycle()
    assert len(cal.events) == 1
    assert report.counts().get("create", 0) == 0


def test_dry_run_writes_nothing(env):
    settings, db, todoist, cal, clock, rec = env
    todoist.put(task("A", 30))
    report = rec.run_cycle(dry_run=True)
    assert report.counts() == {"create": 1}
    assert cal.events == {}
    assert report.plan and report.plan[0]["status"] == "planned"


def test_priority_and_deadline_ordering(env):
    settings, db, todoist, cal, clock, rec = env
    todoist.put(task("low", 60, priority=1))
    todoist.put(task("urgent", 60, priority=4))
    todoist.put(task("deadline", 60, priority=1, deadline=date(2026, 11, 30)))
    rec.run_cycle()
    starts = {tid: cal.by_task(tid)[0].interval.start for tid in ("low", "urgent", "deadline")}
    assert starts["deadline"] < starts["low"]
    assert starts["urgent"] < starts["low"]


def test_excluded_label_unschedules_planned_blocks(env):
    settings, db, todoist, cal, clock, rec = env
    t = todoist.put(task("A", 30))
    rec.run_cycle()
    todoist.put(TodoistTask(**{**{k: getattr(t, k) for k in TodoistTask.__slots__},
                               "labels": ["no-autoschedule"]}))
    rec.run_cycle()
    assert cal.by_task("A") == []


def test_long_task_is_split(env):
    settings, db, todoist, cal, clock, rec = env
    todoist.put(task("big", 300))
    rec.run_cycle()
    events = cal.by_task("big")
    assert len(events) >= 3
    assert sum(e.interval.minutes for e in events) == 300
    assert all(e.interval.minutes <= settings.scheduling.max_block_minutes for e in events)
    assert cal.drafts[events[0].href].summary.endswith(f"(1/{len(events)})")


def test_due_time_is_respected(env):
    settings, db, todoist, cal, clock, rec = env
    due = local(2, 15, 30)
    todoist.put(task("call", 30, due_date=date(2026, 12, 2), due_datetime=due))
    rec.run_cycle()
    (ev,) = cal.by_task("call")
    assert ev.interval.start == due


def test_foreign_events_in_target_calendar_block_time(env):
    settings, db, todoist, cal, clock, rec = env
    from autoscheduler.domain import ManagedEvent

    cal.events["/cal/manual.ics"] = ManagedEvent(
        uid="manual", href="/cal/manual.ics", etag='"x"',
        interval=Interval(local(0, 9), local(0, 12)), summary="Focus", task_id=None,
    )
    todoist.put(task("A", 30))
    rec.run_cycle()
    (ev,) = cal.by_task("A")
    assert ev.interval.start >= local(0, 12)


def test_recently_ended_block_is_not_missed_within_grace(env):
    settings, db, todoist, cal, clock, rec = env
    todoist.put(task("A", 30))
    rec.run_cycle()
    (ev,) = cal.by_task("A")
    clock.now = ev.interval.end + timedelta(minutes=20)  # user hasn't ticked it off yet
    report = rec.run_cycle()
    assert report.missed == []
    assert report.actions == []
    todoist.complete("A")
    report = rec.run_cycle()
    assert report.completed == ["A"]
    assert cal.by_task("A") == [ev]


def test_completed_block_past_grace_is_done_without_marker(env):
    settings, db, todoist, cal, clock, rec = env
    todoist.put(task("A", 30))
    rec.run_cycle()
    (ev,) = cal.by_task("A")
    clock.now = ev.interval.end + timedelta(hours=1)
    todoist.complete("A")

    report = rec.run_cycle()
    assert report.completed == ["A"]
    assert report.missed == []
    assert report.actions == []
    assert cal.by_task("A") == [ev]
    assert db.block_by_uid(ev.uid).status == BlockStatus.DONE


def test_completed_recurring_occurrence_moves_block_to_next_occurrence(env):
    settings, db, todoist, cal, clock, rec = env
    t = todoist.put(task("weekly", 60, due_date=date(2026, 11, 30), due_is_recurring=True,
                         due_string="every monday"))
    rec.run_cycle()
    (ev,) = cal.by_task("weekly")
    assert ev.interval.start.astimezone(VIE).date() == date(2026, 11, 30)
    # Completing a recurring task in Todoist advances its due date instead of closing it.
    todoist.put(TodoistTask(**{**{k: getattr(t, k) for k in TodoistTask.__slots__},
                               "due_date": date(2026, 12, 7)}))
    rec.run_cycle()
    (moved,) = cal.by_task("weekly")
    assert moved.uid == ev.uid
    assert moved.interval.start.astimezone(VIE).date() == date(2026, 12, 7)


def test_ended_recurring_block_is_done_when_due_date_advances(env):
    settings, db, todoist, cal, clock, rec = env
    recurring = todoist.put(task("A", 30, due_date=date(2026, 11, 30), due_is_recurring=True))
    rec.run_cycle()
    (ev,) = cal.by_task("A")
    clock.now = ev.interval.end + timedelta(hours=1)
    todoist.put(replace(recurring, due_date=date(2026, 12, 7)))

    report = rec.run_cycle()
    assert report.missed == []
    assert report.counts() == {"create": 1}
    assert cal.events[ev.href] == ev
    assert db.block_by_uid(ev.uid).status == BlockStatus.DONE


def test_reserved_blocks_are_not_recycled_for_other_chunks(env):
    settings, db, todoist, cal, clock, rec = env
    t = todoist.put(task("big", 240))
    rec.run_cycle()
    before = {e.uid: e.interval for e in cal.by_task("big")}
    # Make the task longer: existing chunks stay, an extra chunk is added.
    todoist.put(TodoistTask(**{**{k: getattr(t, k) for k in TodoistTask.__slots__},
                               "duration_minutes": 300}))
    rec.run_cycle()
    after = {e.uid: e.interval for e in cal.by_task("big")}
    assert sum(i.minutes for i in after.values()) == 300
    assert len(set(after.values())) == len(after)  # no two blocks at the same time
    kept = [uid for uid in before if before[uid] == after.get(uid)]
    assert kept, "stable replanning should keep at least one existing chunk unchanged"


def test_undated_and_far_future_tasks_are_skipped(env):
    settings, db, todoist, cal, clock, rec = env
    settings.todoist.include_undated = False
    settings.todoist.max_days_until_due = 14
    today = local(0, 8).astimezone(VIE).date()
    todoist.put(task("undated", 30))
    todoist.put(task("soon", 30, due_date=today + timedelta(days=3)))
    todoist.put(task("edge", 30, due_date=today + timedelta(days=14)))
    todoist.put(task("far", 30, due_date=today + timedelta(days=15)))
    todoist.put(task("far-due-near-deadline", 30, due_date=today + timedelta(days=30),
                     deadline=today + timedelta(days=5)))
    todoist.put(task("overdue", 30, due_date=today - timedelta(days=2)))
    rec.run_cycle()
    scheduled = {e.task_id for e in cal.events.values()}
    assert scheduled == {"soon", "edge", "far-due-near-deadline", "overdue"}


def test_task_moved_far_ahead_loses_its_block_and_returns_later(env):
    settings, db, todoist, cal, clock, rec = env
    settings.todoist.max_days_until_due = 14
    today = local(0, 8).astimezone(VIE).date()
    t = todoist.put(task("A", 30, due_date=today + timedelta(days=1)))
    rec.run_cycle()
    assert len(cal.by_task("A")) == 1
    todoist.put(TodoistTask(**{**{k: getattr(t, k) for k in TodoistTask.__slots__},
                               "due_date": today + timedelta(days=20)}))
    rec.run_cycle()
    assert cal.by_task("A") == []
    clock.now += timedelta(days=6)  # due date is now 14 days away
    rec.run_cycle()
    assert len(cal.by_task("A")) == 1


def test_start_date_mode_places_overdue_before_later_start_dates(env):
    settings, db, todoist, cal, clock, rec = env
    settings.scheduling.due_date_mode = DueDateMode.START_DATE
    today = local(0, 8).astimezone(VIE).date()
    # Same priority; IDs sort the wrong way round, so only urgency can order them.
    todoist.put(task("a-tomorrow", 60, due_date=today + timedelta(days=1)))
    todoist.put(task("m-today", 60, due_date=today))
    todoist.put(task("z-overdue", 60, due_date=today - timedelta(days=1)))
    rec.run_cycle()
    start = {t: cal.by_task(t)[0].interval.start for t in ("z-overdue", "m-today", "a-tomorrow")}
    assert start["z-overdue"] < start["m-today"]
    assert start["a-tomorrow"] >= local(1, 0)  # never before its start date


def test_completion_right_before_the_daily_full_sync_is_not_mistaken_for_deletion(env):
    settings, db, todoist, cal, clock, rec = env
    todoist.put(task("A", 30))
    rec.run_cycle()
    todoist.complete("A")
    clock.now += timedelta(hours=settings.todoist.full_sync_interval_hours + 1)
    report = rec.run_cycle()
    assert report.full_sync
    assert report.completed == ["A"]
    assert db.get_task("A").checked and not db.get_task("A").is_deleted


def test_block_about_to_start_is_not_pushed_back_every_cycle(env):
    """Regression: a block inside the lead time used to be moved later on every cycle, so it
    never started and was chopped into fragments."""
    settings, db, todoist, cal, clock, rec = env
    todoist.put(task("A", 90))
    clock.now = local(0, 8, 50)
    rec.run_cycle()
    [first] = cal.by_task("A")
    assert first.interval == Interval(local(0, 9), local(0, 10, 30))
    for minutes in (52, 55, 58, 60, 65):  # cycles right before and after the start
        clock.now = local(0, 8) + timedelta(minutes=minutes)
        report = rec.run_cycle()
        assert [e.interval for e in cal.by_task("A")] == [first.interval]
        assert report.counts() == {}
