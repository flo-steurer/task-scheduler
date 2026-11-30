from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest
from caldav import Calendar, DAVClient, Principal
from caldav.lib import error

from autoscheduler.calendar import CalDAVGateway, build_event_ics
from autoscheduler.config import CalendarConfig
from autoscheduler.domain import EventDraft, Interval
from autoscheduler.ports import ConflictError, GatewayError

TARGET = "Todoist Schedule"
HOST = "https://p12-caldav.icloud.com"
HREF = f"{HOST}/calendar/target/server-path.ics"
WINDOW = Interval(datetime(2026, 4, 1, 8, tzinfo=UTC), datetime(2026, 4, 1, 12, tzinfo=UTC))
VIENNA = ZoneInfo("Europe/Vienna")


@pytest.fixture
def draft():
    return EventDraft(
        uid="time-block@autoscheduler",
        task_id="42",
        chunk_index=0,
        chunk_count=1,
        summary="Write proposal",
        description="First pass",
        url="https://app.todoist.com/app/task/42",
        interval=Interval(WINDOW.start, WINDOW.start + timedelta(hours=1)),
        content_hash="hash",
    )


def calendar(name, *, components=("VEVENT",)):
    obj = Mock(spec=Calendar)
    obj.url = f"{HOST}/calendar/target/"
    obj.get_display_name.return_value = name
    obj.get_supported_components.return_value = components
    obj.search.return_value = []
    return obj


def setup_gateway(*calendars, **config):
    principal = Mock(spec=Principal)
    principal.get_calendars.return_value = list(calendars)
    client = Mock(spec=DAVClient)
    client.get_principal.return_value = principal
    factory = Mock(return_value=client)
    gateway = CalDAVGateway(CalendarConfig(**config), VIENNA, client_factory=factory)
    return gateway, principal, factory


def test_target_calendar_discovery_is_lazy_and_cached():
    gateway, principal, factory = setup_gateway(calendar("Personal"), calendar(TARGET))
    factory.assert_not_called()

    gateway.ensure_target_calendar()
    gateway.ensure_target_calendar()

    factory.assert_called_once()
    assert factory.call_args.kwargs["auth_type"] == "basic"
    assert factory.call_args.kwargs["features"] == "icloud"
    assert factory.call_args.kwargs["rate_limit_handle"] is True
    principal.get_calendars.assert_called_once()
    principal.make_calendar.assert_not_called()
    assert gateway.list_calendars() == ["Personal", TARGET]
    gateway.close()
    gateway.close()
    factory.return_value.close.assert_called_once()


def test_target_calendar_created_when_enabled():
    gateway, principal, _ = setup_gateway(calendar("Personal"))
    principal.make_calendar.return_value = calendar(TARGET)

    gateway.ensure_target_calendar()
    gateway.ensure_target_calendar()

    principal.make_calendar.assert_called_once_with(name=TARGET)


def test_missing_target_calendar_raises_when_creation_disabled():
    gateway, principal, _ = setup_gateway(calendar("Personal"), create_target_calendar=False)

    with pytest.raises(GatewayError, match="Target calendar .* was not found"):
        gateway.ensure_target_calendar()

    principal.make_calendar.assert_not_called()


def test_default_busy_calendars_exclude_target_ignored_and_todo_only(draft):
    work = calendar("Work")
    work.search.return_value = [SimpleNamespace(data=build_event_ics(draft))]
    target, ignored = calendar(TARGET), calendar("Ignored")
    todos = calendar("Reminders", components=("VTODO",))
    gateway, _, _ = setup_gateway(work, target, ignored, todos, ignore_calendars=["Ignored"])

    [event] = gateway.list_busy_events(WINDOW)

    assert event.calendar == "Work"
    assert event.interval == draft.interval
    work.search.assert_called_once_with(
        start=WINDOW.start - timedelta(days=1),
        end=WINDOW.end + timedelta(days=1),
        expand=False,
        event=True,
        post_filter=False,
    )
    for excluded in (target, ignored, todos):
        excluded.search.assert_not_called()


def test_explicit_busy_calendars_override_ignore_list_and_warn_for_missing(caplog):
    work, home, target = calendar("Work"), calendar("Home"), calendar(TARGET)
    gateway, _, _ = setup_gateway(
        work, home, target, busy_calendars=["Work", "Missing", TARGET], ignore_calendars=["Work"]
    )

    assert gateway.list_busy_events(WINDOW) == []

    work.search.assert_called_once()
    home.search.assert_not_called()
    target.search.assert_not_called()
    assert "Configured busy calendar 'Missing' was not found" in caplog.text


def test_any_busy_calendar_failure_aborts_the_read():
    work, home = calendar("Work"), calendar("Home")
    home.search.side_effect = error.ReportError(status=503)
    gateway, _, _ = setup_gateway(work, home)

    with pytest.raises(GatewayError, match=r"Read events from calendar 'Home' failed \(HTTP 503\)"):
        gateway.list_busy_events(WINDOW)
    work.search.assert_called_once()


def test_managed_search_and_href_fetch_return_etag_and_metadata(draft):
    target = calendar(TARGET)
    obj = SimpleNamespace(url=HREF, etag='"initial"', data=build_event_ics(draft))
    target.search.return_value = [obj]
    target.event_by_url.return_value = obj
    gateway, _, _ = setup_gateway(target)

    [managed] = gateway.list_managed_events(WINDOW)
    assert managed.href == HREF
    assert managed.etag == '"initial"'
    assert managed.task_id == draft.task_id
    assert gateway.get_managed_event("/calendar/target/server-path.ics") == managed
    target.event_by_url.assert_called_once_with(HREF)


def test_update_rejects_a_stale_etag_before_writing(draft):
    target = calendar(TARGET)
    obj = Mock(etag='"current"')
    target.event_by_url.return_value = obj
    gateway, _, _ = setup_gateway(target)

    with pytest.raises(ConflictError, match="ETag"):
        gateway.update_event(HREF, draft, '"stale"')

    obj.save.assert_not_called()


def test_get_and_delete_tolerate_a_missing_event():
    target = calendar(TARGET)
    target.event_by_url.side_effect = error.NotFoundError(status=404)
    gateway, _, _ = setup_gateway(target)

    assert gateway.get_managed_event(HREF) is None
    gateway.delete_event(HREF, '"old"')

    target.event_by_url.side_effect = None
    target.event_by_url.return_value.delete.side_effect = error.DeleteError(status=404)
    gateway.delete_event(HREF, '"old"')
    target.event_by_url.return_value.delete.assert_called_once_with(if_match='"old"')


def test_auth_error_message_omits_credentials(caplog):
    gateway, _, factory = setup_gateway(username="apple-user", password="secret-password")
    factory.return_value.get_principal.side_effect = error.AuthorizationError(
        status=401, reason="secret-password"
    )

    with pytest.raises(GatewayError, match="iCloud authentication failed – use an app-specific password") as caught:
        gateway.list_calendars()

    assert "secret-password" not in str(caught.value)
    assert "secret-password" not in caplog.text


@pytest.fixture
def native_calendar(monkeypatch):
    # The real principal discovery switches the client to the account host.
    client = DAVClient(url=HOST, features="icloud")
    target = Calendar(client=client, url=f"{HOST}/calendar/target/")
    monkeypatch.setattr(target, "get_display_name", lambda: TARGET)
    monkeypatch.setattr(target, "get_object_by_uid", Mock(side_effect=AssertionError("UID lookup")))
    monkeypatch.setattr(target, "get_event_by_uid", Mock(side_effect=AssertionError("UID lookup")))
    principal = Mock(spec=Principal)
    principal.get_calendars.return_value = [target]
    monkeypatch.setattr(client, "get_principal", lambda: principal)
    gateway = CalDAVGateway(CalendarConfig(event_title_prefix="Task · "), VIENNA, lambda **_: client)
    try:
        yield gateway, client
    finally:
        gateway.close()


def response(status, *, headers=None, raw=""):
    return SimpleNamespace(status=status, headers=headers or {}, raw=raw, reason="test")


def test_native_caldav_creates_conditionally_and_gets_missing_put_etag(native_calendar, draft, monkeypatch):
    gateway, client = native_calendar
    put = Mock(return_value=response(201))
    get = Mock(side_effect=lambda _: response(200, headers={"Etag": '"created"'}, raw=put.call_args.args[1]))
    monkeypatch.setattr(client, "put", put)
    monkeypatch.setattr(client, "request", get)

    created = gateway.create_event(draft)

    put.assert_called_once()
    url, body, headers = put.call_args.args
    assert headers["if-none-match"] == "*"
    assert "DTEND;TZID=Europe/Vienna:20260401T110000" in body
    assert "BEGIN:VTIMEZONE" in body
    assert created.href == url
    assert created.etag == '"created"'
    assert created.summary == "Task · Write proposal"
    assert created.interval == draft.interval
    get.assert_called_once_with(url)


@pytest.mark.parametrize("status", [204, 412])
def test_native_caldav_update_sends_if_match_to_the_stored_href(native_calendar, draft, monkeypatch, status):
    gateway, client = native_calendar
    get = Mock(return_value=response(200, headers={"Etag": '"old"'}, raw=build_event_ics(draft)))
    put = Mock(return_value=response(status, headers={"Etag": '"new"'}))
    monkeypatch.setattr(client, "request", get)
    monkeypatch.setattr(client, "put", put)

    if status == 412:
        with pytest.raises(ConflictError, match="event changed on the server"):
            gateway.update_event(HREF, draft, '"old"')
    else:
        updated = gateway.update_event(HREF, draft, '"old"')
        assert updated.href == HREF
        assert updated.etag == '"new"'
        assert updated.summary == "Task · Write proposal"
        assert updated.interval == draft.interval

    put.assert_called_once()
    url, body, headers = put.call_args.args
    assert url == HREF
    assert headers["if-match"] == '"old"'
    assert b"DTSTART;TZID=Europe/Vienna:20260401T100000" in body
    assert b"BEGIN:VTIMEZONE" in body
    get.assert_called_once_with(HREF)
