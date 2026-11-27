#!/usr/bin/env python3
"""Check CalDAV connectivity and list the next seven days of event counts."""

import os
import sys
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from autoscheduler.calendar import CalDAVGateway
from autoscheduler.config import CalendarConfig
from autoscheduler.domain import Interval
from autoscheduler.ports import GatewayError


def main() -> int:
    username = os.environ.get("ICLOUD_USERNAME")
    password = os.environ.get("ICLOUD_APP_PASSWORD")
    if not username or not password:
        print("Set ICLOUD_USERNAME and ICLOUD_APP_PASSWORD to connect to iCloud.", file=sys.stderr)
        return 2

    config = CalendarConfig(username=username, password=password)
    if url := os.environ.get("CALDAV_URL"):
        config.url = url
    tz = ZoneInfo(os.environ.get("AUTOSCHEDULER_TIMEZONE", "Europe/Vienna"))
    gateway = CalDAVGateway(config, tz)
    now = datetime.now(UTC)
    try:
        try:
            counts = gateway.calendar_event_counts(Interval(now, now + timedelta(days=7)))
        finally:
            gateway.close()
    except GatewayError as exc:
        print(str(exc).replace(password, "[redacted]"), file=sys.stderr)
        return 1

    for name, count in counts:
        name = (name or "(unnamed calendar)").replace(password, "[redacted]")
        print(f"{name}\t{count}")
    if not counts:
        print("No calendars found.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
