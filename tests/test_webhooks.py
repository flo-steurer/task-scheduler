from __future__ import annotations

import base64
import hmac
import json
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from autoscheduler.config import Settings, load_settings
from autoscheduler.db import Database, KVRow
from autoscheduler.reconcile import KV_USER_ID
from autoscheduler.service import SchedulerService
from autoscheduler.todoist import KV_OAUTH_CONNECTED_AT
from autoscheduler.web import todoist
from autoscheduler.web.app import create_app

PUBLIC_URL = "https://scheduler.example.test"
AUTH = {"X-API-Key": "api-key"}


@pytest.fixture
def service():
    settings = Settings.model_validate(
        {
            "todoist": {"client_id": "app-id", "client_secret": "app-secret"},
            "server": {"api_key": "api-key", "public_url": PUBLIC_URL + "/"},
        }
    )
    scheduler = SchedulerService(settings, Database(":memory:"))
    scheduler.request_run = Mock()
    return scheduler


def deliver(client, event="item:updated", user="123", delivery_id="one", signature="valid"):
    body = json.dumps({"event_name": event, "user_id": user}).encode()
    headers = {"X-Todoist-Delivery-ID": delivery_id}
    if signature == "valid":
        signature = base64.b64encode(hmac.digest(b"app-secret", body, "sha256")).decode()
    if signature is not None:
        headers["X-Todoist-Hmac-SHA256"] = signature
    return client.post(todoist.WEBHOOK_PATH, content=body, headers=headers)


@pytest.mark.parametrize("event", ["item:updated", "project:added", "section:deleted", "label:added"])
def test_signed_delivery_requests_run(service, event):
    with TestClient(create_app(service)) as client:
        assert deliver(client, event=event).status_code == 200
        status = client.get("/status", headers=AUTH).json()
    service.request_run.assert_called_once_with("todoist_webhook", 5)
    assert status["webhooks_received"] == 1
    assert status["last_webhook_at"]
    assert "last_trigger_reason" in status


@pytest.mark.parametrize("signature", ["wrong", None])
def test_bad_signature_is_rejected(service, signature):
    client = TestClient(create_app(service))
    assert deliver(client, signature=signature).status_code == 401
    service.request_run.assert_not_called()
    assert service.state.webhooks_received == 0


def test_retry_is_deduplicated(service):
    with TestClient(create_app(service)) as client:
        assert deliver(client).status_code == 200
        assert deliver(client).status_code == 200
    service.request_run.assert_called_once()


@pytest.mark.parametrize(
    ("event", "user"),
    [("item:updated", "foreign"), ("note:added", "123"), ("reminder:fired", "123"), ("filter:added", "123")],
)
def test_ignored_event_is_acknowledged(service, event, user):
    service.db.set_kv(KV_USER_ID, "123")
    assert deliver(TestClient(create_app(service)), event=event, user=user).status_code == 200
    service.request_run.assert_not_called()


@pytest.mark.parametrize("credential", ["client_id", "client_secret"])
def test_disabled_routes_return_404(service, credential):
    setattr(service.settings.todoist, credential, "")
    client = TestClient(create_app(service))
    assert client.post(todoist.WEBHOOK_PATH).status_code == 404
    assert client.get("/oauth/todoist/start").status_code == 404
    assert client.get(todoist.CALLBACK_PATH).status_code == 404


def test_debounce_uses_first_deadline_and_resets():
    now = 10.0
    scheduler = SchedulerService(Settings(), Database(":memory:"), clock=lambda: now)
    scheduler.request_run("first", 5)
    now = 14
    scheduler.request_run("second", 5)
    assert scheduler._wait_for_cycle(poll_at=now) == "timer"
    now = 15
    assert scheduler._wait_for_cycle(poll_at=100) == "first"
    assert scheduler._wait_for_cycle(poll_at=now) == "timer"
    scheduler.request_run("new burst", 0)
    assert scheduler._wait_for_cycle(poll_at=100) == "new burst"


def test_request_during_cycle_runs_once_more(monkeypatch):
    now = 0.0
    scheduler = SchedulerService(Settings(), Database(":memory:"), clock=lambda: now)
    triggers = []

    def run_once(*, trigger):
        nonlocal now
        triggers.append(trigger)
        if trigger == "timer":
            scheduler.request_run("webhook", 5)
            now = 7
            scheduler.request_run("second webhook", 5)
        else:
            scheduler._stop.set()

    monkeypatch.setattr(scheduler, "run_once", run_once)
    scheduler._loop()
    assert triggers == ["timer", "webhook"]


def start(client):
    response = client.get("/oauth/todoist/start", headers=AUTH, follow_redirects=False)
    assert response.status_code == 302
    url = urlsplit(response.headers["Location"])
    assert (url.scheme, url.netloc, url.path) == ("https", "app.todoist.com", "/oauth/authorize")
    return parse_qs(url.query)


def test_oauth_redirect(service):
    client = TestClient(create_app(service))
    assert client.get("/oauth/todoist/start").status_code == 401
    params = start(client)
    assert len(params.pop("state")[0]) >= 32
    assert params == {
        "client_id": ["app-id"],
        "scope": ["data:read"],
        "redirect_uri": [PUBLIC_URL + todoist.CALLBACK_PATH],
    }


def test_oauth_requires_public_url(service):
    service.settings.server.public_url = None
    response = TestClient(create_app(service)).get("/oauth/todoist/start", headers=AUTH)
    assert response.status_code == 400
    assert "AUTOSCHEDULER_PUBLIC_URL" in response.text


def test_oauth_rejects_bad_or_expired_state(service, monkeypatch):
    now = 100.0
    monkeypatch.setattr(todoist, "time", lambda: now)
    exchange = Mock(side_effect=AssertionError("invalid state reached token endpoint"))
    client = TestClient(create_app(service, oauth_transport=httpx.MockTransport(exchange)))
    state = start(client)["state"][0]
    assert client.get(todoist.CALLBACK_PATH, params={"code": "code", "state": "bad"}).status_code == 400
    now += 600
    assert client.get(todoist.CALLBACK_PATH, params={"code": "code", "state": state}).status_code == 400
    exchange.assert_not_called()


def test_oauth_exchange_discards_tokens_and_consumes_state(service):
    def exchange(request):
        assert request.method == "POST"
        assert str(request.url) == "https://api.todoist.com/oauth/access_token"
        assert parse_qs(request.content.decode()) == {
            "client_id": ["app-id"],
            "client_secret": ["app-secret"],
            "code": ["code"],
            "redirect_uri": [PUBLIC_URL + todoist.CALLBACK_PATH],
        }
        return httpx.Response(200, json={"access_token": "discard-me", "refresh_token": "also-discard"})

    client = TestClient(create_app(service, oauth_transport=httpx.MockTransport(exchange)))
    params = {"code": "code", "state": start(client)["state"][0]}
    response = client.get(todoist.CALLBACK_PATH, params=params)
    assert response.status_code == 200
    assert "webhooks are now active" in response.text
    assert "discard" not in response.text
    assert client.get(todoist.CALLBACK_PATH, params=params).status_code == 400
    with service.db.session() as session:
        assert list(session.scalars(select(KVRow.key))) == [KV_OAUTH_CONNECTED_AT]
    assert service.db.get_kv(KV_OAUTH_CONNECTED_AT)


def test_public_url_env(tmp_path):
    path = tmp_path / "config.yaml"
    assert load_settings(path, env={}).server.public_url is None
    env = {"AUTOSCHEDULER_HOST": "fallback.example.test"}
    assert load_settings(path, env=env).server.public_url == "https://fallback.example.test"
    path.write_text("server: {public_url: 'https://yaml.example.test'}")
    assert load_settings(path, env=env).server.public_url == "https://yaml.example.test"
    env.update(
        AUTOSCHEDULER_PUBLIC_URL=PUBLIC_URL, TODOIST_CLIENT_ID="id", TODOIST_CLIENT_SECRET="secret"
    )
    settings = load_settings(path, env=env)
    assert settings.server.public_url == PUBLIC_URL
    assert settings.todoist.client_id == "id"
    assert settings.todoist.client_secret == "secret"
