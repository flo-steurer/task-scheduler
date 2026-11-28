"""Linking tasks to calendar events: planner limit, AI service, constraints and the full cycle."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from autoscheduler.ai.claude_code import LLMError
from autoscheduler.ai.links import AILinkService, EventLink, apply_link, event_key
from autoscheduler.config import AIConfig, SchedulingConfig, Settings
from autoscheduler.db import Database
from autoscheduler.domain import BusyEvent, Interval, PlannableTask
from autoscheduler.engine import plan
from autoscheduler.reconcile import Reconciler

from .fakes import FakeCalendar, FakeTodoist
from .test_ai_estimates import NOW, task

VIENNA = ZoneInfo("Europe/Vienna")
TODAY = NOW.astimezone(VIENNA).date()  # Monday 30.11.2026, NOW = 08:00 local


def local(hm: str, days: int = 0) -> datetime:
    hour, minute = map(int, hm.split(":"))
    day = datetime(2026, 11, 30, tzinfo=VIENNA) + timedelta(days=days)
    return day.replace(hour=hour, minute=minute)


def event(summary: str, start: str, end: str, uid: str | None = None, **flags) -> BusyEvent:
    return BusyEvent(uid or summary, "Privat", summary, Interval(local(start), local(end)), **flags)


FLIGHT = event("Flug VIE–ZRH", "12:00", "13:30")


class LinkLLM:
    name = "fake"

    def __init__(self, answers: dict[str, tuple[str, str]] | None = None, confidence=0.9):
        self.answers = answers or {}  # task id -> (relation, event title)
        self.confidence = confidence
        self.calls: list[dict] = []
        self.fail: LLMError | None = None

    def complete(self, system, prompt, schema):
        payload = json.loads(prompt)
        self.calls.append(payload)
        if self.fail:
            raise self.fail
        ids = {e["title"]: e["id"] for e in payload["events"]}
        links = []
        for t in payload["tasks"]:
            relation, title = self.answers.get(t["id"], ("none", ""))
            links.append({"id": t["id"], "relation": relation, "event": ids.get(title, ""),
                          "confidence": self.confidence})
        return {"links": links}


# ----------------------------------------------------------------------------- planner
def sched(**overrides) -> SchedulingConfig:
    return SchedulingConfig.model_validate({
        "breaks": [], "lead_time_minutes": 0, "gap_between_tasks_minutes": 0,
        "buffer_before_events_minutes": 0, "buffer_after_events_minutes": 0,
        "working_hours": {"mon": ["09:00-17:00"], "tue": ["09:00-17:00"]},
        "granularity_minutes": 15, **overrides,
    })


def test_latest_end_caps_blocks_and_reports_when_there_is_no_room():
    task_ = PlannableTask("a", "Prep", 60, latest_end=local("10:30"))
    result = plan([task_], [], [], sched(), VIENNA, NOW)
    assert [(p.interval.start, p.interval.end) for p in result.placements] == [
        (local("09:00"), local("10:00"))
    ]
    task_ = PlannableTask("a", "Prep", 120, latest_end=local("10:00"), splittable=False)
    result = plan([task_], [], [], sched(), VIENNA, NOW)
    assert not result.placements
    assert "before the event" in result.unscheduled[0].reason


def test_latest_end_raises_urgency_like_a_deadline():
    urgent = PlannableTask("prep", "Prep", 60, latest_end=local("10:00"))
    important = PlannableTask("big", "Big", 60, priority=4)
    result = plan([important, urgent], [], [], sched(), VIENNA, NOW)
    first = min(result.placements, key=lambda p: p.interval.start)
    assert first.task_id == "prep"


# ----------------------------------------------------------------------------- service
def service(llm, **cfg):
    db = Database(":memory:")
    clock = {"now": NOW}
    svc = AILinkService(db, llm, AIConfig(enabled=True, **cfg), VIENNA, clock=lambda: clock["now"])
    return svc, db, clock


def test_sends_only_titles_and_times_and_caches_per_day():
    llm = LinkLLM({"1": ("before", "Flug VIE–ZRH")})
    svc, db, _ = service(llm)
    tasks = [task("1", "Flugvorbereitung", description="Koffer, Pass"), task("2")]
    lecture = event("Statistik VO", "09:00", "10:30")
    assert svc.refresh(tasks, [lecture, FLIGHT], {"p1": "Privat"}, TODAY) == []
    payload = llm.calls[0]
    assert payload["today"] == "Mon 2026-11-30"
    assert payload["events"][1] == {
        "id": "e2", "title": "Flug VIE–ZRH", "start": "Mon 2026-11-30 12:00",
        "end": "Mon 2026-11-30 13:30",
    }
    assert payload["tasks"][0]["description"] == "Koffer, Pass"

    events = {event_key(e): e for e in (lecture, FLIGHT)}
    link = svc.link_for(tasks[0], events)
    assert link == EventLink("before", FLIGHT, 0.9)
    assert svc.link_for(tasks[1], events) is None

    svc.refresh(tasks, [lecture, FLIGHT], {"p1": "Privat"}, TODAY)
    assert len(llm.calls) == 1  # unchanged → cached
    # Cached across restarts.
    assert AILinkService(db, llm, svc.cfg, VIENNA).link_for(tasks[0], events) == link


def test_asks_again_when_task_or_events_change():
    llm = LinkLLM()
    svc, _, _ = service(llm)
    tasks = [task("1", "Flugvorbereitung")]
    svc.refresh(tasks, [FLIGHT], {}, TODAY)
    svc.refresh([task("1", "Flugvorbereitung + Check-in")], [FLIGHT], {}, TODAY)
    svc.refresh([task("1", "Flugvorbereitung + Check-in")], [FLIGHT, event("Party", "18:00", "23:00")], {}, TODAY)
    assert len(llm.calls) == 3
    svc.refresh([task("1", "Flugvorbereitung + Check-in")], [FLIGHT], {}, TODAY + timedelta(days=1))
    assert len(llm.calls) == 4  # new day


def test_low_confidence_unknown_event_and_deleted_event_give_no_link():
    llm = LinkLLM({"1": ("before", "Flug VIE–ZRH"), "2": ("before", "nope")}, confidence=0.5)
    svc, _, _ = service(llm)
    tasks = [task("1", "Flugvorbereitung"), task("2", "Other")]
    svc.refresh(tasks, [FLIGHT], {}, TODAY)
    events = {event_key(FLIGHT): FLIGHT}
    assert svc.link_for(tasks[0], events) is None  # below link_min_confidence
    svc.cfg = svc.cfg.model_copy(update={"link_min_confidence": 0.4})
    assert svc.link_for(tasks[0], events) is not None
    assert svc.link_for(tasks[1], events) is None  # invalid event id → stored as none
    assert svc.link_for(tasks[0], {}) is None  # event deleted or moved


def test_failure_backs_off_and_reports_once():
    llm = LinkLLM()
    llm.fail = LLMError("Claude Code error: rate limited")
    svc, _, clock = service(llm)
    tasks = [task("1")]
    warnings = svc.refresh(tasks, [FLIGHT], {}, TODAY)
    assert warnings and "next attempt in 5 min" in warnings[0]
    assert svc.refresh(tasks, [FLIGHT], {}, TODAY) == []
    assert len(llm.calls) == 1
    llm.fail = None
    clock["now"] = NOW + timedelta(minutes=6)
    assert svc.refresh(tasks, [FLIGHT], {}, TODAY) == []
    assert len(llm.calls) == 2


# ----------------------------------------------------------------------------- constraints
def settings(**scheduling) -> Settings:
    return Settings.model_validate({"scheduling": {"buffer_before_events_minutes": 10,
                                                   "buffer_after_events_minutes": 10,
                                                   **scheduling}})


def test_apply_before_and_after():
    s = settings()
    prep = PlannableTask("a", "Prep", 60, earliest_start=local("00:00"))
    note = apply_link(prep, EventLink("before", FLIGHT, 0.9), s, NOW)
    assert prep.latest_end == local("11:50")
    assert prep.earliest_start == local("00:00")
    assert note == "Before: Flug VIE–ZRH (Mon 2026-11-30 12:00)"

    # A start date that leaves no room before the event is dropped.
    late = PlannableTask("a", "Prep", 60, earliest_start=local("11:30"))
    apply_link(late, EventLink("before", FLIGHT, 0.9), s, NOW)
    assert late.earliest_start is None

    follow = PlannableTask("b", "Reisekosten", 30)
    assert apply_link(follow, EventLink("after", FLIGHT, 0.9), s, NOW).startswith("After:")
    assert follow.earliest_start == local("13:40")


def test_apply_ignores_started_events_and_fixed_tasks():
    s = settings()
    prep = PlannableTask("a", "Prep", 60)
    assert apply_link(prep, EventLink("before", FLIGHT, 0.9), s, local("11:55")) is None
    assert prep.latest_end is None
    fixed = PlannableTask("a", "Prep", 60, fixed_start=local("14:00"))
    assert apply_link(fixed, EventLink("before", FLIGHT, 0.9), s, NOW) is None


def test_all_day_event_limit_is_the_start_of_the_day():
    exam = BusyEvent("x", "Uni", "Prüfung Statistik",
                     Interval(local("00:00", 2), local("00:00", 3)), all_day=True)
    prep = PlannableTask("a", "Lernen", 60)
    note = apply_link(prep, EventLink("before", exam, 0.9), settings(), NOW)
    assert prep.latest_end == local("00:00", 2)
    assert note == "Before: Prüfung Statistik (Wed 2026-12-02)"


# ----------------------------------------------------------------------------- full cycle
def cycle(llm):
    s = Settings.model_validate({
        "todoist": {"include_undated": True},
        "ai": {"enabled": True, "prepare_notes": False},
        "scheduling": {"working_hours": {"mon": ["09:00-17:00"]}, "breaks": [],
                       "lead_time_minutes": 0, "allow_splitting": False},
    })
    db, todoist, cal = Database(":memory:"), FakeTodoist(), FakeCalendar()
    todoist.put(task("big", "Präsentation", priority=4, duration_minutes=150))
    todoist.put(task("prep", "Flugvorbereitung", duration_minutes=60))
    cal.add_busy(local("12:00").astimezone(UTC), local("13:30").astimezone(UTC), "Flug VIE–ZRH")
    cal.add_busy(local("00:00", 1).astimezone(UTC), local("00:00", 2).astimezone(UTC),
                 "Geburtstag Oma", all_day=True)
    clock = {"now": NOW}
    svc = AILinkService(db, llm, s.ai, s.tz, clock=lambda: clock["now"])
    rec = Reconciler(s, db, todoist, cal, links=svc, clock=lambda: clock["now"])
    rec.test_clock = clock
    return rec, cal


def prep_rows(report):
    return [r for r in report.plan if r["task_id"] == "prep"]


def test_cycle_plans_preparation_before_the_flight():
    unlinked, _ = cycle(LinkLLM())
    rows = prep_rows(unlinked.run_cycle(dry_run=True))
    assert datetime.fromisoformat(rows[0]["start"]) >= local("13:30")  # the bug

    llm = LinkLLM({"prep": ("before", "Flug VIE–ZRH")})
    rec, cal = cycle(llm)
    report = rec.run_cycle(dry_run=False)
    rows = prep_rows(report)
    assert datetime.fromisoformat(rows[0]["end"]) <= local("11:55")
    assert rows[0]["link"] == "Before: Flug VIE–ZRH (Mon 2026-11-30 12:00)"
    titles = [e["title"] for e in llm.calls[0]["events"]]
    assert titles == ["Flug VIE–ZRH", "Geburtstag Oma"]  # all-day events are context too
    draft = next(d for d in cal.drafts.values() if d.task_id == "prep")
    assert "Before: Flug VIE–ZRH" in draft.description


def test_cycle_without_link_events_never_sends_the_calendar():
    llm = LinkLLM()
    rec, _ = cycle(llm)
    rec.links = None
    rec.run_cycle(dry_run=True)
    assert llm.calls == []


def test_context_stays_cached_while_the_day_passes():
    llm = LinkLLM({"prep": ("before", "Flug VIE–ZRH")})
    rec, _ = cycle(llm)
    rec.run_cycle(dry_run=True)
    rec.test_clock["now"] = local("15:00").astimezone(UTC)  # flight is over
    report = rec.run_cycle(dry_run=True)
    assert len(llm.calls) == 1
    assert prep_rows(report) and not prep_rows(report)[0]["link"]  # started → unlinked


def test_glossary_is_sent_and_editing_it_asks_again():
    llm = LinkLLM()
    svc, _, _ = service(llm, glossary={"UE": "Übung (exercise class)", " ": "x"},
                        user_context="Student in Wien")
    tasks = [task("1", "Statistik Übung")]
    ue = event("Statistik UE", "14:00", "15:30")
    svc.refresh(tasks, [ue], {}, TODAY)
    assert llm.calls[0]["glossary"] == {"UE": "Übung (exercise class)"}
    assert llm.calls[0]["about_the_user"] == "Student in Wien"
    svc.refresh(tasks, [ue], {}, TODAY)
    assert len(llm.calls) == 1
    svc.cfg = svc.cfg.model_copy(update={"glossary": {"UE": "Übung", "VO": "Vorlesung"}})
    svc.refresh(tasks, [ue], {}, TODAY)
    assert len(llm.calls) == 2
