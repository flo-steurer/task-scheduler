"""Synchronous CalDAV adapter for the scheduler's calendar port."""

import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, timedelta
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

from caldav import Calendar, DAVClient, Event, Principal
from caldav.lib import error

from ..config import CalendarConfig
from ..domain import BusyEvent, EventDraft, Interval, ManagedEvent
from ..ports import ConflictError, GatewayError
from .ical import build_event_ics, parse_busy_events, parse_managed_events

log = logging.getLogger(__name__)


@contextmanager
def _operation(
    action: str, *, missing_ok: bool = False, check_conflict: bool = False
) -> Iterator[None]:
    try:
        yield
    except GatewayError:
        raise
    except Exception as exc:
        status = getattr(exc, "status", None) or getattr(
            getattr(exc, "response", None), "status_code", None
        )
        if missing_ok and (status == 404 or isinstance(exc, error.NotFoundError)):
            return
        if status == 401 or (status is None and isinstance(exc, error.AuthorizationError)):
            raise GatewayError("iCloud authentication failed – use an app-specific password") from None
        if check_conflict and (status == 412 or isinstance(exc, error.ETagMismatchError)):
            raise ConflictError(f"{action} failed because the event changed on the server") from None
        # DAV errors may include complete response bodies or URLs with credentials.
        detail = f"HTTP {status}" if isinstance(status, int) else type(exc).__name__
        raise GatewayError(f"{action} failed ({detail})") from None


class CalDAVGateway:
    def __init__(
        self,
        cfg: CalendarConfig,
        tz: ZoneInfo,
        client_factory: Callable[..., DAVClient] | None = None,
    ) -> None:
        self._cfg = cfg
        self._tz = tz
        self._client_factory = client_factory or DAVClient
        self._client: DAVClient | None = None
        self._principal: Principal | None = None
        self._target: Calendar | None = None

    def _get_principal(self) -> Principal:
        if self._client is None:
            self._client = self._client_factory(
                url=self._cfg.url,
                username=self._cfg.username,
                password=self._cfg.password,
                timeout=self._cfg.request_timeout_seconds,
                auth_type="basic",
                features="icloud",
                rate_limit_handle=True,
            )
        if self._principal is None:
            self._principal = self._client.get_principal()
        return self._principal

    def _calendars(self) -> list[tuple[str, Calendar]]:
        with _operation("List CalDAV calendars"):
            return [
                (calendar.get_display_name() or "", calendar)
                for calendar in self._get_principal().get_calendars()
            ]

    def list_calendars(self) -> list[str]:
        return [name for name, _ in self._calendars()]

    def _target_calendar(self) -> Calendar:
        if self._target is None:
            name = self._cfg.target_calendar
            for display_name, calendar in self._calendars():
                if display_name == name:
                    self._target = calendar
                    break
            else:
                if not self._cfg.create_target_calendar:
                    raise GatewayError(f"Target calendar {name!r} was not found")
                with _operation(f"Create target calendar {name!r}"):
                    self._target = self._get_principal().make_calendar(name=name)
        return self._target

    def ensure_target_calendar(self) -> None:
        self._target_calendar()

    @staticmethod
    def _search_events(calendar: Calendar, window: Interval) -> list[Event]:
        # Let our parser interpret dates and floating times, with the same one-day
        # server query margin caldav uses for its own time-zone correction.
        margin = timedelta(days=1)
        return calendar.search(
            start=window.start.astimezone(UTC) - margin,
            end=window.end.astimezone(UTC) + margin,
            event=True,
            expand=False,
            post_filter=False,
        )

    def _calendar_busy_events(
        self, name: str, calendar: Calendar, window: Interval
    ) -> list[BusyEvent]:
        with _operation(f"Read events from calendar {name!r}"):
            if (get_components := getattr(calendar, "get_supported_components", None)) is not None:
                components = get_components()
                if components is not None and "VEVENT" not in components:
                    return []
            events: list[BusyEvent] = []
            for obj in self._search_events(calendar, window):
                try:
                    events.extend(parse_busy_events(obj.data, name, window, self._tz))
                except Exception as exc:  # one malformed object must not block scheduling
                    log.warning(
                        "Skipping unparsable event %s in calendar %r: %s",
                        getattr(obj, "url", "?"), name, type(exc).__name__,
                    )
            return events

    def list_busy_events(self, window: Interval) -> list[BusyEvent]:
        calendars = self._calendars()
        selected = set(self._cfg.busy_calendars)
        ignored = set(self._cfg.ignore_calendars)
        for name in sorted(selected - {name for name, _ in calendars}):
            log.warning("Configured busy calendar %r was not found", name)
        if not selected:
            selected = {name for name, _ in calendars} - ignored
        selected.discard(self._cfg.target_calendar)
        return [
            event
            for name, calendar in calendars
            if name in selected
            for event in self._calendar_busy_events(name, calendar, window)
        ]

    def calendar_event_counts(self, window: Interval) -> list[tuple[str, int]]:
        """Count occurrences in each discovered calendar for the connectivity probe."""
        return [
            (name, len(self._calendar_busy_events(name, calendar, window)))
            for name, calendar in self._calendars()
        ]

    def _parse_managed(self, obj: Event) -> list[ManagedEvent]:
        return parse_managed_events(obj.data, str(obj.url), obj.etag, self._tz)

    def list_managed_events(self, window: Interval) -> list[ManagedEvent]:
        target = self._target_calendar()
        utc_window = Interval(window.start.astimezone(UTC), window.end.astimezone(UTC))
        with _operation("List managed events"):
            return [
                event
                for obj in self._search_events(target, window)
                for event in self._parse_managed(obj)
                if event.interval.overlaps(utc_window)
            ]

    @staticmethod
    def _load_event(target: Calendar, href: str) -> Event:
        # Resolve path-only hrefs against the discovered calendar host. Load a fresh
        # object without a known UID so caldav cannot fall back to UID lookup on 404.
        url = urljoin(str(target.url).rstrip("/") + "/", href)
        return target.event_by_url(url)

    def get_managed_event(self, href: str) -> ManagedEvent | None:
        target = self._target_calendar()
        with _operation("Read managed event", missing_ok=True):
            return next(iter(self._parse_managed(self._load_event(target, href))), None)
        return None

    def _written_event(self, target: Calendar, obj: Event, uid: str) -> ManagedEvent:
        if obj.url is None:
            raise GatewayError("CalDAV did not provide an href after saving the event")
        if not obj.etag or obj.etag.startswith("W/"):
            obj = self._load_event(target, str(obj.url))
        for event in self._parse_managed(obj):
            if event.uid == uid:
                return event
        raise GatewayError("CalDAV did not return the saved event")

    def create_event(self, draft: EventDraft) -> ManagedEvent:
        target = self._target_calendar()
        with _operation("Create managed event"):
            data = build_event_ics(draft, self._cfg.event_title_prefix, tz=self._tz)
            # The iCloud profile permits this to use If-None-Match without a UID search.
            obj = target.add_event(data, no_overwrite=True)
            return self._written_event(target, obj, draft.uid)

    def update_event(self, href: str, draft: EventDraft, etag: str | None) -> ManagedEvent:
        target = self._target_calendar()
        with _operation("Update managed event", check_conflict=True):
            obj = self._load_event(target, href)
            # Weak ETags cannot be compared strongly; caldav then sends an unconditional PUT.
            # Moves by the user are still detected on the next cycle via the event times.
            if etag and not etag.startswith("W/") and obj.etag != etag:
                raise ConflictError("Managed event changed on the server (ETag mismatch)")
            data = build_event_ics(draft, self._cfg.event_title_prefix, tz=self._tz).encode("utf-8")
            # Preserve the exact resource URL, and use the cached ETag for If-Match.
            obj = obj.save(raw_data=data, precondition="etag")
            return self._written_event(target, obj, draft.uid)

    def delete_event(self, href: str, etag: str | None) -> None:
        target = self._target_calendar()
        with _operation("Delete managed event", missing_ok=True, check_conflict=True):
            self._load_event(target, href).delete(if_match=etag)

    def close(self) -> None:
        client = self._client
        self._client = self._principal = self._target = None
        if client is not None:
            with _operation("Close CalDAV client"):
                client.close()
