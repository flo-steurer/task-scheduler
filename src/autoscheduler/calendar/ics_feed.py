"""Read-only ICS/webcal subscriptions as an additional source of busy time.

iCloud does not expose subscribed calendars via CalDAV, so uni timetables, sports schedules or
published Google/Outlook calendars are fetched directly from their ICS URL. Feeds are cached
and refreshed at most every ``refresh_minutes`` (with conditional requests). If a refresh fails,
the last good copy is used and a warning is reported. Feed URLs often contain secret tokens and
are therefore never logged.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx

from ..config import IcsFeed
from ..domain import BusyEvent, Interval
from .ical import parse_busy_events

log = logging.getLogger(__name__)


@dataclass(slots=True)
class _Cached:
    text: str
    fetched_at: datetime
    etag: str | None = None
    last_modified: str | None = None


class IcsFeedReader:
    def __init__(
        self,
        feeds: Sequence[IcsFeed],
        tz: ZoneInfo,
        *,
        http: httpx.Client | None = None,
        timeout: float = 30.0,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.feeds = list(feeds)
        self._tz = tz
        self._http = http or httpx.Client(
            timeout=timeout,
            follow_redirects=True,
            headers={"User-Agent": "autoscheduler (self-hosted calendar planner)"},
        )
        self._clock = clock
        self._cache: dict[str, _Cached] = {}
        self.warnings: list[str] = []

    def _refresh(self, feed: IcsFeed) -> None:
        cached = self._cache.get(feed.name)
        now = self._clock()
        if cached and now - cached.fetched_at < timedelta(minutes=feed.refresh_minutes):
            return
        headers = {}
        if cached and cached.etag:
            headers["If-None-Match"] = cached.etag
        if cached and cached.last_modified:
            headers["If-Modified-Since"] = cached.last_modified
        try:
            response = self._http.get(feed.url, headers=headers)
        except httpx.HTTPError as exc:
            self._fail(feed, type(exc).__name__, cached)
            return
        if response.status_code == 304 and cached:
            cached.fetched_at = now
            return
        if response.status_code != 200:
            self._fail(feed, f"HTTP {response.status_code}", cached)
            return
        text = response.text
        if "BEGIN:VCALENDAR" not in text[:2048]:
            self._fail(feed, "response is not an iCalendar file", cached)
            return
        self._cache[feed.name] = _Cached(
            text=text,
            fetched_at=now,
            etag=response.headers.get("ETag"),
            last_modified=response.headers.get("Last-Modified"),
        )

    def _fail(self, feed: IcsFeed, detail: str, cached: _Cached | None) -> None:
        if cached:
            age = int((self._clock() - cached.fetched_at).total_seconds() // 60)
            msg = f"Calendar feed {feed.name!r}: refresh failed ({detail}); using copy from {age} min ago"
            # Retry on the next cycle instead of waiting a full refresh interval.
            cached.fetched_at -= timedelta(minutes=feed.refresh_minutes)
        else:
            msg = f"Calendar feed {feed.name!r}: could not be loaded ({detail}); its events are ignored"
        self.warnings.append(msg)

    def list_busy_events(self, window: Interval) -> list[BusyEvent]:
        self.warnings = []
        events: list[BusyEvent] = []
        for feed in self.feeds:
            self._refresh(feed)
            cached = self._cache.get(feed.name)
            if cached is None:
                continue
            try:
                events.extend(parse_busy_events(cached.text, feed.name, window, self._tz))
            except Exception as exc:  # a broken feed must not stop scheduling
                self.warnings.append(
                    f"Calendar feed {feed.name!r}: could not be parsed ({type(exc).__name__})"
                )
        return events

    def close(self) -> None:
        self._http.close()
