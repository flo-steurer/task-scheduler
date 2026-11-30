from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from autoscheduler.db import BlockRow, TaskEstimateRow
from autoscheduler.domain import BlockStatus, TodoistTask
from autoscheduler.reconcile import Action, CycleReport
from autoscheduler.web.app import create_app

from .test_config_estimation_web import _service


@pytest.fixture
def client():
    return TestClient(create_app(_service("secret")), base_url="https://testserver")


def test_login_cookie_and_logout(client):
    assert 'type="password"' in client.get("/login").text
    response = client.post("/login", data={"key": "secret"}, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/"
    cookie = response.headers["set-cookie"]
    assert "secret" not in cookie
    assert len(client.cookies["as_session"]) == 64
    for attribute in ("HttpOnly", "Secure", "SameSite=strict", "Path=/", "Max-Age=7776000"):
        assert attribute in cookie
    assert client.get("/status").status_code == 200
    assert client.get("/").status_code == 200
    assert client.get("/logout", follow_redirects=False).status_code == 303
    assert client.get("/status").status_code == 401


def test_login_behind_https_proxy():
    client = TestClient(create_app(_service("secret")))
    response = client.post(
        "/login",
        data={"key": "secret"},
        headers={"X-Forwarded-Proto": "https", "Origin": "https://testserver"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert "Secure" in response.headers["set-cookie"]


def test_invalid_login_rate_limit(client):
    for _ in range(10):
        response = client.post(
            "/login", data={"key": "wrong"}, headers={"X-Forwarded-For": "192.0.2.1, proxy"}
        )
        assert response.status_code == 401
        assert "Invalid API key" in response.text
    response = client.post(
        "/login", data={"key": "wrong"}, headers={"X-Forwarded-For": "192.0.2.1, other"}
    )
    assert response.status_code == 429
    assert client.post("/login", data={"key": "wrong"}).status_code == 401


def test_html_redirect_and_api_unauthorized(client):
    response = client.get("/", headers={"Accept": "text/html"}, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/login"
    response = client.get("/", headers={"Accept": "application/json"})
    assert response.status_code == 401
    assert response.json()["detail"] == "invalid or missing API key"


def test_no_api_key():
    client = TestClient(create_app(_service()))
    response = client.get("/login", follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/"
    assert client.get("/").status_code == 200
    assert client.get("/status").status_code == 200


def test_dashboard_renders_local_days_and_attention(monkeypatch):
    service = _service()
    now = datetime(2026, 11, 27, 14, tzinfo=UTC)
    service.db.upsert_tasks(
        [
            TodoistTask(id="a", content="<script>today</script>", project_id="project"),
            TodoistTask(id="b", content="Tomorrow task"),
            TodoistTask(id="c", content="Later task"),
        ]
    )
    service.db.upsert_projects([("project", "Project <work>", False)])
    service.db.save_task_estimates(
        [
            TaskEstimateRow(
                task_id="a", base_minutes=25, base_source="ai", minutes=30, adjustment=1.2
            )
        ]
    )
    plan = []
    for day, task_id in enumerate("abc"):
        start = now + timedelta(days=day, minutes=-10)
        end = start + timedelta(minutes=30)
        service.db.add_block(
            BlockRow(
                uid=task_id,
                task_id=task_id,
                start=start,
                end=end,
                written_start=start,
                written_end=end,
                status=BlockStatus.LOCKED if day == 0 else BlockStatus.PLANNED,
            )
        )
        plan.append(
            {
                "task_id": task_id,
                "start": start.astimezone(service.settings.tz).isoformat(),
                "end": end.astimezone(service.settings.tz).isoformat(),
                "late": "2026-11-28" if task_id == "c" else None,
            }
        )
    run = service.db.start_run("api", False)
    service.db.finish_run(
        run,
        "partial",
        {
            "warnings": ["Warning <here>"],
            "unscheduled": [{"task_id": "b", "reason": "No capacity"}],
            "deadline_misses": {"c": "2026-11-28"},
            "plan": plan,
        },
    )

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    def fail_learning(_now):
        raise RuntimeError("database error")

    monkeypatch.setattr("autoscheduler.web.dashboard.datetime", FixedClock)
    monkeypatch.setattr(service.reconciler, "learning_summary", fail_learning)
    response = TestClient(create_app(service)).get("/")
    assert response.status_code == 200
    page = response.text
    assert page.index("<h2>Today") < page.index("&lt;script&gt;today") < page.index("<h2>Tomorrow")
    assert page.index("<h2>Tomorrow") < page.index("Tomorrow task") < page.index("Later this week")
    assert "<script>" not in page
    assert page.count('<span class="pill">⚠ After due date · 2026-11-28</span>') == 1
    for item in (
        "Later task",
        "Locked",
        "Ongoing",
        "Warning &lt;here&gt;",
        "Tomorrow task · No capacity",
        "Deadline miss",
        "Learning is not available",
        "Project &lt;work&gt;",
        "AI, learned ×1.2",
        "https://app.todoist.com/app/task/a",
    ):
        assert item in page


def test_ui_run_auth_and_origin(monkeypatch):
    service = _service("secret")
    calls = []
    monkeypatch.setattr(service, "trigger", lambda: calls.append(True))
    client = TestClient(create_app(service))
    assert client.post("/ui/run").status_code == 401
    client.post("/login", data={"key": "secret"})
    assert client.post("/ui/run", headers={"Origin": "http://foreign.test"}).status_code == 403
    assert client.post("/ui/run", headers={"Referer": "http://foreign.test/"}).status_code == 403
    assert calls == []
    response = client.post("/ui/run", headers={"Origin": "http://testserver"})
    assert response.status_code == 200
    assert "Planning requested" in response.text
    assert calls == [True]


def test_ui_preview(monkeypatch):
    service = _service("secret")

    def preview(*, trigger, dry_run):
        assert trigger == "preview"
        assert dry_run is True
        return CycleReport(
            datetime.now(UTC),
            dry_run=True,
            warnings=["Check <calendar>"],
            actions=[Action(kind="create", task_id="a", title="Task A")],
        )

    monkeypatch.setattr(service, "run_once", preview)
    client = TestClient(create_app(service))
    response = client.post("/ui/preview", headers={"X-API-Key": "secret"})
    assert response.status_code == 200
    assert "create: 1" in response.text
    assert "Check &lt;calendar&gt;" in response.text
