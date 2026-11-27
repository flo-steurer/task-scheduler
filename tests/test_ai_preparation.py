from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta

import pytest

from autoscheduler.ai.claude_code import LLMError
from autoscheduler.ai.estimates import AIEstimateService
from autoscheduler.ai.preparations import AIPreparationService
from autoscheduler.config import AIConfig, Settings
from autoscheduler.db import Database
from autoscheduler.domain import Interval, Placement
from autoscheduler.estimation import Estimate
from autoscheduler.reconcile import Reconciler
from autoscheduler.service import build_reconciler

from .fakes import FakeCalendar, FakeTodoist
from .test_ai_estimates import NOW, FakeLLM, task


class PreparationLLM(FakeLLM):
    def __init__(self):
        super().__init__()
        self.output = None

    def complete(self, system, prompt, schema):
        payload = json.loads(prompt)
        self.calls.append(payload)
        if self.fail:
            raise self.fail
        if self.output is not None:
            return self.output
        return {"preparations": [
            entry(t["id"], "Öffne das aktuelle Übungsblatt.", ["Formelsammlung"],
                  "Markiere zuerst die gegebenen Werte.")
            for t in payload["tasks"]
        ]}


def entry(task_id, step, items=(), tip=""):
    return {"id": task_id, "first_step": step, "have_ready": list(items), "tip": tip}


def placement(task_id, hours=1, index=0):
    start = NOW + timedelta(hours=hours)
    return Placement(task_id, index, Interval(start, start + timedelta(minutes=30)))


def test_eligibility_batch_and_cache():
    cfg = AIConfig(enabled=True, user_context="Student")
    db, llm = Database(":memory:"), PreparationLLM()
    ai = AIEstimateService(db, FakeLLM(), cfg)
    service = AIPreparationService(db, llm, cfg, ai)
    first = task("1", description="D" * 510, labels=["uni"])
    tasks = [first, task("2"), task("short"), task("far"), task("unplaced")]
    db.upsert_tasks(tasks)
    ai.refresh(tasks, {})
    estimates = {t.id: Estimate(60 if t.id != "short" else 59, "todoist") for t in tasks}
    placements = [
        placement("1"), placement("1", 2, 1), placement("2", 48),
        placement("far", 49), placement("short"),
    ]
    projects = {"p1": "Uni"}
    service.refresh(placements, estimates, projects, NOW)
    assert len(llm.calls) == 1
    assert llm.calls[0] == {"about_the_user": "Student", "tasks": [
        {"id": "1", "title": first.content, "description": "D" * 500, "labels": ["uni"],
         "project": "Uni", "category": "focus", "planned_minutes": 60},
        {"id": "2", "title": tasks[1].content, "project": "Uni", "category": "focus",
         "planned_minutes": 60},
    ]}
    assert service.prepare(first) == (
        "Prep (AI):\n→ Öffne das aktuelle Übungsblatt.\n• Have ready: Formelsammlung\n"
        "💡 Markiere zuerst die gegebenen Werte."
    )

    fresh = AIPreparationService(db, llm, cfg)
    fresh.refresh(placements, estimates, projects, NOW)
    assert len(llm.calls) == 1
    db.upsert_tasks([replace(first, content="Statistik Blatt 2")])
    fresh.refresh(placements, estimates, projects, NOW)
    assert len(llm.calls) == 2
    assert [item["id"] for item in llm.calls[-1]["tasks"]] == ["1"]


def test_output_validation_and_empty_notes():
    cfg = AIConfig(enabled=True, send_descriptions=False)
    db, llm = Database(":memory:"), PreparationLLM()
    service = AIPreparationService(db, llm, cfg)
    tasks = [task(i, description="Private") for i in ("minimal", "skip", "invalid")]
    db.upsert_tasks(tasks)
    llm.output = {"preparations": [
        entry("minimal", "  Öffne\n das Übungsblatt. ", [" "]),
        entry("skip", "", ["unused"], "unused"),
        entry("invalid", "word " * 21),
        entry("invalid", "Open it.", [3]),
        entry("invalid", 3),
        entry("unknown", "Open it."),
        {"id": []},
        None,
    ]}
    placements = [placement(t.id) for t in tasks]
    estimates = {t.id: Estimate(60, "todoist") for t in tasks}
    service.refresh(placements, estimates, {}, NOW)
    assert all("description" not in item for item in llm.calls[0]["tasks"])
    assert service.prepare(tasks[0]) == "Prep (AI):\n→ Öffne das Übungsblatt."
    assert service.prepare(tasks[1]) is None
    assert service.prepare(tasks[2]) is None
    assert set(db.ai_preparations()) == {"minimal", "skip"}
    service.refresh(placements, estimates, {}, NOW)
    assert [item["id"] for item in llm.calls[-1]["tasks"]] == ["invalid"]


def setup_cycle(**ai_config):
    settings = Settings.model_validate({
        "todoist": {"include_undated": True},
        "ai": {"enabled": True, **ai_config},
        "scheduling": {"working_hours": {"mon": ["09:00-17:00"]}, "allow_splitting": False},
    })
    db, todoist, cal = Database(":memory:"), FakeTodoist(), FakeCalendar()
    todoist.put(task("A", duration_minutes=60))
    return settings, db, todoist, cal


def test_dry_run_caches_and_live_cycle_includes_note():
    settings, db, todoist, cal = setup_cycle()
    llm = PreparationLLM()
    preparations = AIPreparationService(db, llm, settings.ai)
    rec = Reconciler(settings, db, todoist, cal, preparations=preparations, clock=lambda: NOW)
    assert rec.run_cycle(dry_run=True).plan
    assert not cal.drafts
    assert db.ai_preparations()["A"].text.startswith("Prep (AI):")
    assert rec.run_cycle(dry_run=False).plan
    (draft,) = cal.drafts.values()
    assert db.ai_preparations()["A"].text in draft.description
    assert len(llm.calls) == 1


def test_failure_warns_keeps_planning_and_backs_off():
    settings, db, todoist, cal = setup_cycle()
    llm = PreparationLLM()
    llm.fail = LLMError("offline")
    now = NOW
    rec = Reconciler(
        settings, db, todoist, cal, preparations=AIPreparationService(db, llm, settings.ai),
        clock=lambda: now,
    )
    report = rec.run_cycle(dry_run=False)
    assert report.plan and cal.drafts
    assert "AI preparation failed: offline (next attempt in 5 min)" in report.warnings
    now += timedelta(minutes=2)
    assert not rec.run_cycle().warnings and len(llm.calls) == 1
    now += timedelta(minutes=4)
    assert "10 min" in rec.run_cycle().warnings[0]
    llm.fail = None
    now += timedelta(minutes=10)
    assert not rec.run_cycle().warnings
    assert db.ai_preparations()["A"].text


@pytest.mark.parametrize("ai_config", [{"enabled": False}, {"prepare_notes": False}])
def test_disabled_skips_preparation(ai_config):
    settings, db, todoist, cal = setup_cycle(**ai_config)
    llm = PreparationLLM()
    rec = Reconciler(
        settings, db, todoist, cal, preparations=AIPreparationService(db, llm, settings.ai),
        clock=lambda: NOW,
    )
    assert rec.run_cycle().plan
    assert not llm.calls
    assert build_reconciler(settings, db).preparations is None


@pytest.mark.parametrize("model", [None, "opus"])
def test_service_uses_configured_model(model):
    settings, db, _, _ = setup_cycle(prepare_model=model)
    rec = build_reconciler(settings, db)
    assert rec.preparations.llm.name == f"claude-code:{model or settings.ai.model}"
