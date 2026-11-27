from __future__ import annotations

from datetime import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from autoscheduler.config import Settings, load_settings
from autoscheduler.db import Database
from autoscheduler.domain import TodoistTask
from autoscheduler.estimation import default_chain
from autoscheduler.reconcile import Reconciler
from autoscheduler.service import SchedulerService
from autoscheduler.web.app import create_app

from .fakes import FakeCalendar, FakeTodoist

ROOT = Path(__file__).resolve().parents[1]


def test_example_config_is_valid():
    s = load_settings(ROOT / "config" / "config.example.yaml", env={})
    assert s.scheduling.working_hours["fri"][1].end == time(15)
    assert s.scheduling.capacity_for("fri") == 180
    assert s.scheduling.capacity_for("mon") == 300


def test_env_overrides(tmp_path):
    cfg = tmp_path / "c.yaml"
    cfg.write_text("todoist: {api_token: from-yaml}\n")
    s = load_settings(cfg, env={"TODOIST_API_TOKEN": "from-env", "AUTOSCHEDULER_DRY_RUN": "true"})
    assert s.todoist.api_token == "from-env"
    assert s.sync.dry_run is True


def test_invalid_config_rejected():
    with pytest.raises(ValueError):
        Settings.model_validate({"scheduling": {"working_hours": {"monday": ["17:00-09:00"]}}})
    with pytest.raises(ValueError):
        Settings.model_validate({"timezone": "Mars/Olympus"})


@pytest.mark.parametrize(
    ("title", "labels", "duration", "expected", "source"),
    [
        ("Write report", [], 90, 90, "todoist"),
        ("Write report (45m)", [], None, 45, "title"),
        ("Review [1.5h]", [], None, 90, "title"),
        ("Steuer ~2 Std", [], None, 120, "title"),
        ("Call Bob", ["call"], None, 30, "label"),
        ("Something", [], None, 25, "default"),
    ],
)
def test_estimator_chain(title, labels, duration, expected, source):
    s = Settings.model_validate(
        {"scheduling": {"label_durations": {"call": 30}, "default_duration_minutes": 25}}
    )
    est = default_chain(s.scheduling).estimate(
        TodoistTask(id="1", content=title, labels=labels, duration_minutes=duration)
    )
    assert (est.minutes, est.source) == (expected, source)


def _service(api_key: str = "") -> SchedulerService:
    settings = Settings.model_validate(
        {
            "server": {"api_key": api_key},
            "todoist": {"include_undated": True},
            # Real clock: avoid a split when the test runs shortly before end of work.
            "scheduling": {"allow_splitting": False},
        }
    )
    db = Database(":memory:")
    todoist, cal = FakeTodoist(), FakeCalendar()
    todoist.put(TodoistTask(id="A", content="Task A", duration_minutes=30))
    return SchedulerService(settings, db, lambda s, d: Reconciler(s, d, todoist, cal))


def test_api_requires_key_and_runs_cycle():
    client = TestClient(create_app(_service("secret")))
    assert client.get("/healthz").status_code == 200
    assert client.get("/status").status_code == 401
    r = client.post("/preview", headers={"X-API-Key": "secret"})
    assert r.status_code == 200 and r.json()["counts"] == {"create": 1}
    r = client.post("/run", headers={"X-API-Key": "secret"})
    assert r.json()["counts"] == {"create": 1}
    plan = client.get("/plan?key=secret").json()
    assert [b["title"] for b in plan] == ["Task A"]
    assert client.get("/", headers={"X-API-Key": "secret"}).status_code == 200
    runs = client.get("/runs", headers={"X-API-Key": "secret"}).json()
    assert [r["trigger"] for r in runs] == ["api", "preview"]


def test_learning_endpoint_reports_model_and_evidence():
    client = TestClient(create_app(_service("secret")))
    assert client.get("/learning").status_code == 401
    body = client.get("/learning", headers={"X-API-Key": "secret"}).json()
    assert body["evidence"] == {"duration_observations": 0, "time_signals": 0, "min_samples": 3}
    assert body["duration_factors"] == [] and body["time_preferences"] == []
