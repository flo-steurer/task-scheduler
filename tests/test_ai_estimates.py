"""AI duration estimates: Claude Code CLI adapter, caching, backoff and planning integration."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta

import pytest

from autoscheduler.ai.claude_code import ClaudeCodeLLM, LLMError
from autoscheduler.ai.estimates import (
    SCHEMA,
    AIDurationEstimator,
    AIEstimateService,
    ai_input_hash,
)
from autoscheduler.config import AIConfig, Settings
from autoscheduler.db import Database
from autoscheduler.domain import TodoistTask
from autoscheduler.estimation import default_chain
from autoscheduler.reconcile import Reconciler

from .fakes import FakeCalendar, FakeTodoist

NOW = datetime(2026, 11, 30, 7, 0, tzinfo=UTC)


# ----------------------------------------------------------------------------- CLI adapter
class Runner:
    def __init__(self, stdout: str = "", returncode: int = 0, exc: Exception | None = None):
        self.stdout, self.returncode, self.exc = stdout, returncode, exc
        self.calls: list[dict] = []

    def __call__(self, cmd, **kw):
        self.calls.append({"cmd": cmd, **kw})
        if self.exc:
            raise self.exc
        return subprocess.CompletedProcess(cmd, self.returncode, self.stdout, "")


def ok_output(structured: dict) -> str:
    return json.dumps({"type": "result", "subtype": "success", "is_error": False,
                       "result": json.dumps(structured), "structured_output": structured})


def test_cli_call_is_locked_down_and_gets_minimal_environment():
    runner = Runner(ok_output({"estimates": []}))
    env = {"PATH": "/usr/bin", "HOME": "/data", "CLAUDE_CODE_OAUTH_TOKEN": "tok",
           "TODOIST_API_TOKEN": "secret", "ICLOUD_APP_PASSWORD": "secret"}
    llm = ClaudeCodeLLM(AIConfig(model="haiku", effort="low"), runner=runner, environ=env)
    assert llm.complete("system", '{"tasks":[]}', SCHEMA) == {"estimates": []}
    call = runner.calls[0]
    cmd = call["cmd"]
    assert cmd[:2] == ["claude", "-p"]
    assert cmd[cmd.index("--tools") + 1] == ""
    assert cmd[cmd.index("--model") + 1] == "haiku"
    assert cmd[cmd.index("--effort") + 1] == "low"
    assert json.loads(cmd[cmd.index("--json-schema") + 1]) == SCHEMA
    for flag in ("--strict-mcp-config", "--disable-slash-commands", "--no-session-persistence"):
        assert flag in cmd
    assert call["input"] == '{"tasks":[]}'
    assert "TODOIST_API_TOKEN" not in call["env"] and "ICLOUD_APP_PASSWORD" not in call["env"]
    assert call["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == "tok"
    assert call["env"]["DISABLE_AUTOUPDATER"] == "1"


def test_config_api_key_is_passed_as_anthropic_api_key():
    runner = Runner(ok_output({"estimates": []}))
    ClaudeCodeLLM(AIConfig(api_key="sk-x"), runner=runner, environ={}).complete("s", "p", SCHEMA)
    assert runner.calls[0]["env"]["ANTHROPIC_API_KEY"] == "sk-x"


@pytest.mark.parametrize(
    ("runner", "message"),
    [
        (Runner(exc=FileNotFoundError()), "not found"),
        (Runner(exc=subprocess.TimeoutExpired("claude", 120)), "timed out"),
        (Runner("not json", returncode=1), "exit 1"),
        (Runner(json.dumps({"is_error": True, "result": "Not logged in · Please run /login"}),
                returncode=1), "CLAUDE_CODE_OAUTH_TOKEN"),
        (Runner(json.dumps({"is_error": False, "result": "sorry"})), "no structured output"),
    ],
)
def test_cli_failures_become_llm_errors(runner, message):
    with pytest.raises(LLMError, match=message):
        ClaudeCodeLLM(AIConfig(), runner=runner, environ={}).complete("s", "p", SCHEMA)


# ----------------------------------------------------------------------------- service
class FakeLLM:
    name = "fake"

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.fail: LLMError | None = None
        self.minutes = 45

    def complete(self, system, prompt, schema):
        payload = json.loads(prompt)
        self.calls.append(payload)
        if self.fail:
            raise self.fail
        return {"estimates": [
            {"id": t["id"], "minutes": self.minutes, "category": "focus", "confidence": 0.8}
            for t in payload["tasks"]
        ]}


def task(id: str, content: str = "Statistik Übung", **kw) -> TodoistTask:
    return TodoistTask(id=id, content=content, project_id="p1", **kw)


@pytest.fixture
def svc():
    db = Database(":memory:")
    llm = FakeLLM()
    clock = {"now": NOW}
    service = AIEstimateService(db, llm, AIConfig(enabled=True, batch_size=2, user_context="Student"),
                                clock=lambda: clock["now"])
    return db, llm, clock, service


def test_estimates_are_cached_per_task_content(svc):
    db, llm, clock, service = svc
    tasks = [task("1"), task("2", "Kreatin nehmen", description="5 g")]
    assert service.refresh(tasks, {"p1": "Uni"}) == []
    assert len(llm.calls) == 1
    sent = llm.calls[0]
    assert sent["about_the_user"] == "Student"
    assert sent["tasks"][0] == {"id": "1", "title": "Statistik Übung", "project": "Uni"}
    assert sent["tasks"][1]["description"] == "5 g"

    service.refresh(tasks, {"p1": "Uni"})
    assert len(llm.calls) == 1  # nothing changed → no call
    # Due date or priority changes do not trigger a new estimate; content changes do.
    service.refresh([task("1", priority=4, due_date=NOW.date()), tasks[1]], {})
    assert len(llm.calls) == 1
    service.refresh([task("1", "Statistik Übung Blatt 5"), tasks[1]], {})
    assert len(llm.calls) == 2 and [t["id"] for t in llm.calls[1]["tasks"]] == ["1"]
    # Survives a restart via the database.
    fresh = AIEstimateService(db, llm, AIConfig(enabled=True))
    assert fresh.cached(task("1", "Statistik Übung Blatt 5")).minutes == 45


def test_batches_and_per_cycle_limit(svc):
    db, llm, clock, service = svc
    service.cfg.max_tasks_per_cycle = 3
    service.refresh([task(str(i)) for i in range(5)], {})
    assert [len(c["tasks"]) for c in llm.calls] == [2, 1]
    service.refresh([task(str(i)) for i in range(5)], {})
    assert [len(c["tasks"]) for c in llm.calls] == [2, 1, 2]


def test_invalid_model_output_is_ignored_and_minutes_are_clamped(svc):
    db, llm, clock, service = svc
    llm.complete = lambda s, p, schema: {"estimates": [
        {"id": "1", "minutes": 1000, "category": "focus", "confidence": 3},
        {"id": "2", "minutes": 7, "category": "nonsense", "confidence": 0.5},
        {"id": "x", "minutes": 30, "category": "quick", "confidence": 0.5},
    ]}
    service.refresh([task("1"), task("2")], {})
    assert service.cached(task("1")).minutes == 480
    assert service.cached(task("1")).confidence == 1.0
    assert service.cached(task("2")) is None


def test_failures_back_off_and_recover(svc):
    db, llm, clock, service = svc
    llm.fail = LLMError("Claude Code error: Not logged in")
    warnings = service.refresh([task("1")], {})
    assert "AI estimation failed" in warnings[0] and "5 min" in warnings[0]
    clock["now"] += timedelta(minutes=2)
    assert service.refresh([task("1")], {}) == [] and len(llm.calls) == 1  # backing off
    clock["now"] += timedelta(minutes=4)
    assert "10 min" in service.refresh([task("1")], {})[0]  # doubled
    llm.fail = None
    clock["now"] += timedelta(minutes=11)
    assert service.refresh([task("1")], {}) == []
    assert service.cached(task("1")).minutes == 45


def test_hash_ignores_description_when_not_sent():
    a, b = task("1", description="v1"), task("1", description="v2")
    assert ai_input_hash(a) != ai_input_hash(b)
    assert ai_input_hash(a, send_descriptions=False) == ai_input_hash(b, send_descriptions=False)


def test_explicit_durations_title_hints_and_labels_beat_ai(svc):
    db, llm, clock, service = svc
    chain = default_chain(Settings.model_validate(
        {"scheduling": {"label_durations": {"quick": 10}}}).scheduling)
    chain.append(AIDurationEstimator(service))
    tasks = [task("ai"), task("todoist", duration_minutes=90), task("title", "Lesen (20m)"),
             task("label", labels=["quick"])]
    service.refresh(tasks, {})
    assert [(chain.estimate(t).minutes, chain.estimate(t).source) for t in tasks] == [
        (45, "ai"), (90, "todoist"), (20, "title"), (10, "label")]
    assert chain.estimate(tasks[0]).category == "focus"


# ----------------------------------------------------------------------------- planning
def test_ai_estimate_drives_block_length_and_event_text():
    settings = Settings.model_validate({
        "timezone": "Europe/Vienna",
        "todoist": {"include_undated": True},
        "ai": {"enabled": True},
        "scheduling": {"working_hours": {"mon": ["09:00-17:00"]}, "allow_splitting": False},
    })
    db = Database(":memory:")
    llm = FakeLLM()
    llm.minutes = 75
    service = AIEstimateService(db, llm, settings.ai)
    chain = default_chain(settings.scheduling)
    chain.append(AIDurationEstimator(service))
    todoist, cal = FakeTodoist(), FakeCalendar()
    todoist.put(task("A"))
    rec = Reconciler(settings, db, todoist, cal, estimators=chain, ai=service, clock=lambda: NOW)
    rec.run_cycle()
    (block,) = cal.by_task("A")
    assert block.interval.minutes == 75
    assert "Estimated duration: 75 min (AI estimate) · focus" in cal.drafts[block.href].description

    # When the model is unavailable, planning continues with the default and warns.
    todoist.put(task("B", "Something new"))
    llm.fail = LLMError("Claude Code timed out after 120s")
    report = rec.run_cycle()
    assert cal.by_task("B")[0].interval.minutes == settings.scheduling.default_duration_minutes
    assert any("AI estimation failed" in w for w in report.warnings)
