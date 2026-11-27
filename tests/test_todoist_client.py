import json
from datetime import UTC, date, datetime
from unittest.mock import Mock, call
from urllib.parse import parse_qs
from uuid import UUID
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx

from autoscheduler.ports import GatewayError, ProjectInfo, TaskSource
from autoscheduler.todoist import TodoistClient

SYNC_URL = "https://api.todoist.com/api/v1/sync"
VIENNA = ZoneInfo("Europe/Vienna")
TOKEN = "secret-test-token"


def form(request: httpx.Request) -> dict[str, str]:
    return {key: values[0] for key, values in parse_qs(request.content.decode()).items()}


@respx.mock
def test_full_sync_maps_items_projects_and_user():
    route = respx.post(SYNC_URL).respond(
        json={
            "sync_token": "next-token",
            "items": [
                {
                    "id": "date-only",
                    "due": {"date": "2026-07-01"},
                    "deadline": {"date": "2026-07-03"},
                    "duration": {"amount": 35, "unit": "minute"},
                },
                {
                    "id": "floating",
                    "due": {"date": "2026-07-01T10:00:00", "timezone": None},
                    "duration": {"amount": 1, "unit": "day"},
                },
                {"id": "spring-gap", "due": {"date": "2026-03-29T02:30:00"}},
                {
                    "id": "zoned",
                    "due": {"date": "2026-07-01T02:00:00Z", "timezone": "America/New_York"},
                },
                {"id": "no-due", "due": None, "deadline": None, "duration": None},
            ],
            "projects": [{"id": 24, "name": "Work"}],
            "user": {"id": 42},
        }
    )

    with TodoistClient(TOKEN, VIENNA) as client:
        assert isinstance(client, TaskSource)
        result = client.sync(None)

    assert result.sync_token == "next-token"
    assert result.full_sync is True
    assert result.user_id == "42"
    assert result.projects == [ProjectInfo(id="24", name="Work")]
    all_day, floating, spring_gap, zoned, no_due = result.tasks
    assert all_day.due_date == date(2026, 7, 1)
    assert all_day.due_datetime is None
    assert all_day.deadline == date(2026, 7, 3)
    assert all_day.duration_minutes == 35
    assert floating.due_date == date(2026, 7, 1)
    assert floating.due_datetime == datetime(2026, 7, 1, 8, tzinfo=UTC)
    assert floating.duration_minutes == 480
    assert spring_gap.due_date == date(2026, 3, 29)
    assert spring_gap.due_datetime == datetime(2026, 3, 29, 1, 30, tzinfo=UTC)
    assert zoned.due_date == date(2026, 6, 30)
    assert zoned.due_datetime == datetime(2026, 7, 1, 2, tzinfo=UTC)
    assert no_due.due_date is no_due.due_datetime is no_due.deadline is no_due.duration_minutes is None

    request = route.calls.last.request
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"
    assert request.headers["User-Agent"] == "autoscheduler/0.1"
    assert request.headers["Content-Type"] == "application/x-www-form-urlencoded"
    data = form(request)
    assert data["sync_token"] == "*"
    assert json.loads(data["resource_types"]) == ["items", "projects", "user"]


@respx.mock
def test_incremental_sync_keeps_completed_and_deleted_items():
    route = respx.post(SYNC_URL).respond(
        json={
            "sync_token": "next-token",
            "full_sync": False,
            "items": [
                {"id": "complete", "checked": True, "completed_at": "2026-07-03T14:00:00Z"},
                {"id": "deleted", "is_deleted": True},
            ],
        }
    )

    with TodoistClient(TOKEN, VIENNA) as client:
        result = client.sync("previous-token")

    assert form(route.calls.last.request)["sync_token"] == "previous-token"
    assert result.sync_token == "next-token"
    assert result.full_sync is False
    assert result.user_id is None
    completed, deleted = result.tasks
    assert completed.id == "complete" and completed.checked and not completed.is_open
    assert completed.completed_at == datetime(2026, 7, 3, 14, tzinfo=UTC)
    assert deleted.id == "deleted" and deleted.is_deleted and not deleted.is_open


@pytest.mark.parametrize(
    ("headers", "payload", "delay"),
    [
        ({"Retry-After": "7"}, {"error_extra": {"retry_after": 18}}, 7),
        ({}, {"error_extra": {"retry_after": 3}}, 3),
    ],
)
@respx.mock
def test_rate_limit_retries_with_server_delay(headers, payload, delay):
    route = respx.post(SYNC_URL).mock(
        side_effect=[
            httpx.Response(429, headers=headers, json=payload),
            httpx.Response(200, json={"sync_token": "ok"}),
        ]
    )
    sleep = Mock()

    with TodoistClient(TOKEN, VIENNA, sleep=sleep) as client:
        result = client.sync("old-token")

    assert result.sync_token == "ok"
    assert result.full_sync is False
    assert route.call_count == 2
    sleep.assert_called_once_with(delay)


@respx.mock
def test_server_errors_raise_when_retries_are_exhausted():
    route = respx.post(SYNC_URL).respond(503, text="Service unavailable")
    sleep = Mock()

    with (
        TodoistClient(TOKEN, VIENNA, max_retries=3, sleep=sleep) as client,
        pytest.raises(GatewayError, match="HTTP 503.*Service unavailable"),
    ):
        client.sync(None)

    assert route.call_count == 4
    assert sleep.call_args_list == [call(1), call(2), call(4)]


@respx.mock
def test_transport_error_retries():
    route = respx.post(SYNC_URL).mock(
        side_effect=[httpx.ReadTimeout("read timed out"), httpx.Response(200, json={"sync_token": "ok"})]
    )
    sleep = Mock()

    with TodoistClient(TOKEN, VIENNA, sleep=sleep) as client:
        assert client.sync(None).sync_token == "ok"

    assert route.call_count == 2
    sleep.assert_called_once_with(1)


@pytest.mark.parametrize("status_code", [401, 403])
@respx.mock
def test_authentication_errors_fail_immediately(status_code):
    route = respx.post(SYNC_URL).respond(status_code, text=TOKEN)
    sleep = Mock()

    with (
        TodoistClient(TOKEN, VIENNA, sleep=sleep) as client,
        pytest.raises(GatewayError, match="Todoist authentication failed – check TODOIST_API_TOKEN"),
    ):
        client.sync(None)

    assert route.call_count == 1
    sleep.assert_not_called()


@respx.mock
def test_other_client_errors_include_redacted_body_without_retry():
    route = respx.post(SYNC_URL).respond(400, text=f"invalid request for {TOKEN}")
    sleep = Mock()

    with (
        TodoistClient(TOKEN, VIENNA, sleep=sleep) as client,
        pytest.raises(GatewayError, match=r"HTTP 400.*invalid request for \[redacted\]"),
    ):
        client.sync(None)

    assert route.call_count == 1
    sleep.assert_not_called()


@respx.mock
def test_set_labels_sends_command_and_reuses_uuid_on_retry():
    def respond(request):
        [command] = json.loads(form(request)["commands"])
        assert UUID(command["uuid"]).version == 4
        assert command["type"] == "item_update"
        assert command["args"] == {"id": "task-id", "labels": ["work", "scheduled"]}
        return httpx.Response(200, json={"sync_status": {command["uuid"]: "ok"}})

    route = respx.post(SYNC_URL).mock(side_effect=[httpx.Response(500), respond])

    with TodoistClient(TOKEN, VIENNA, sleep=Mock()) as client:
        client.set_labels("task-id", ["work", "scheduled"])

    first, retry = route.calls
    assert first.request.content == retry.request.content


@pytest.mark.parametrize(
    ("status", "error"),
    [({"error": "Item not found", "error_tag": "NOT_FOUND"}, "Item not found"), (None, "missing command status")],
)
@respx.mock
def test_set_labels_rejects_failed_and_missing_status(status, error):
    def respond(request):
        [command] = json.loads(form(request)["commands"])
        statuses = {command["uuid"]: status} if status is not None else {}
        return httpx.Response(200, json={"sync_status": statuses})

    route = respx.post(SYNC_URL).mock(side_effect=respond)

    with TodoistClient(TOKEN, VIENNA) as client, pytest.raises(GatewayError, match=error):
        client.set_labels("task-id", [])

    assert route.call_count == 1


@respx.mock
def test_execute_commands_batches_and_aggregates_statuses():
    commands = [
        {"uuid": str(i), "type": "item_update", "args": {"id": str(i), "labels": []}}
        for i in range(201)
    ]

    def respond(request):
        batch = json.loads(form(request)["commands"])
        return httpx.Response(200, json={"sync_status": {command["uuid"]: "ok" for command in batch}})

    route = respx.post(SYNC_URL).mock(side_effect=respond)

    with TodoistClient(TOKEN, VIENNA) as client:
        assert client.execute_commands(commands) == dict.fromkeys(map(str, range(201)), "ok")
        assert client.execute_commands([]) == {}

    batches = [json.loads(form(exchange.request)["commands"]) for exchange in route.calls]
    assert batches == [commands[:100], commands[100:200], commands[200:]]


def test_context_manager_preserves_injected_client_and_closes_owned_client():
    with httpx.Client() as http:
        with TodoistClient(TOKEN, VIENNA, http=http) as client:
            client.close()
        assert not http.is_closed

    with TodoistClient(TOKEN, VIENNA) as client:
        assert not client._http.is_closed
    assert client._http.is_closed
