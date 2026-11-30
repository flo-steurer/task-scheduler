"""Command line interface.

    autoscheduler serve              # background loop + HTTP API (default in Docker)
    autoscheduler check              # validate config and test Todoist + iCloud connectivity
    autoscheduler plan               # dry run: show what would be scheduled
    autoscheduler busy [--days N]    # list calendar events and whether they block time
    autoscheduler learning           # show what has been learned from your behaviour
    autoscheduler run [--full-sync]  # run one cycle now
    autoscheduler cleanup            # delete all future scheduler blocks from the calendar
"""

from __future__ import annotations

import argparse
import logging
import signal
import sys
from datetime import UTC, date, datetime, timedelta

from . import __version__
from .config import Settings, load_settings
from .db import Database
from .domain import BlockStatus, Interval


def _setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    for noisy in ("httpx", "httpcore", "niquests", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    # caldav warns whenever it auto-repairs slightly malformed iCalendar data from other apps;
    # "quic" logs every idle HTTP/3 connection the server closes. Both are harmless noise.
    for chatty in ("caldav", "quic", "qh3"):
        logging.getLogger(chatty).setLevel(logging.ERROR)


def _require_credentials(settings: Settings) -> None:
    problems = settings.validate_credentials()
    if problems:
        for p in problems:
            print(f"config error: {p}", file=sys.stderr)
        sys.exit(2)


def cmd_serve(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    from .service import SchedulerService

    service = SchedulerService(settings, db)
    service.start()

    def _shutdown(*_: object) -> None:
        service.stop()
        sys.exit(0)

    signal.signal(signal.SIGTERM, _shutdown)
    if not settings.server.enabled:
        signal.signal(signal.SIGINT, _shutdown)
        signal.pause()
        return 0

    import uvicorn

    from .web.app import create_app

    if not settings.server.api_key:
        logging.getLogger(__name__).warning(
            "AUTOSCHEDULER_API_KEY is not set: the HTTP API is unauthenticated. "
            "Set it before exposing the service through a reverse proxy."
        )
    try:
        uvicorn.run(
            create_app(service),
            host=settings.server.host,
            port=settings.server.port,
            log_level=settings.log_level.lower(),
            access_log=False,
        )
    finally:
        service.stop()
    return 0


def _print_report(report, settings: Settings) -> None:
    tz = settings.tz
    print(f"\n{'DRY RUN – ' if report.dry_run else ''}{len(report.plan)} upcoming blocks:")
    late_finishes: dict[str, tuple[datetime, str]] = {}
    for row in report.plan:
        start = datetime.fromisoformat(row["start"])
        end = datetime.fromisoformat(row["end"])
        task_id = row["task_id"]
        if task_id in report.due_date_slips and (
            task_id not in late_finishes or end > late_finishes[task_id][0]
        ):
            late_finishes[task_id] = (end, row["title"])
        deadline = f"  ⚑ {row['deadline']}" if row["deadline"] else ""
        print(
            f"  {start:%a %d.%m %H:%M}–{end:%H:%M}  [{row['status']:<7}] "
            f"P{5 - row['priority']} {row['title']} ({row['chunk']}){deadline}"
        )
        if row.get("link") and row["chunk"].startswith("1/"):
            print(f"      ↳ {row['link']}")
    if report.actions:
        print("\nCalendar changes" + (" (not applied)" if report.dry_run else "") + ":")
        for a in report.actions:
            when = a.start.astimezone(tz).strftime("%a %d.%m %H:%M") if a.start else ""
            print(f"  {a.kind:<7} {when}  {a.title or a.task_id} {a.note}")
    for u in report.unscheduled:
        print(f"  ! unscheduled {u['task_id']}: {u['reason']}")
    for task_id, deadline in report.deadline_misses.items():
        print(f"  ! deadline at risk {task_id}: {deadline}")
    for task_id, (end, title) in late_finishes.items():
        due = date.fromisoformat(report.due_date_slips[task_id])
        last_work = (end.astimezone(UTC) - timedelta(microseconds=1)).astimezone(tz)
        print(f"  ! after due date {title}: due {due:%a %d.%m}, planned {last_work:%a %d.%m}")
    for w in report.warnings:
        print(f"  warning: {w}")
    for e in report.errors:
        print(f"  error: {e}")


def cmd_run(settings: Settings, db: Database, args: argparse.Namespace, dry: bool) -> int:
    from .service import SchedulerService

    service = SchedulerService(settings, db)
    try:
        report = service.run_once(trigger="cli", dry_run=dry, force_full_sync=args.full_sync)
    finally:
        service.stop()
    _print_report(report, settings)
    return 1 if report.errors else 0


def cmd_check(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    from .calendar import CalDAVGateway
    from .todoist import KV_OAUTH_CONNECTED_AT, TodoistClient

    ok = True
    print(f"autoscheduler {__version__} – timezone {settings.timezone}")
    try:
        with TodoistClient(settings.todoist.api_token, settings.tz) as client:
            result = client.sync(None)
        open_tasks = sum(1 for t in result.tasks if t.is_open)
        print(f"✔ Todoist: {open_tasks} open tasks, {len(result.projects)} projects")
    except Exception as exc:
        ok = False
        print(f"✘ Todoist: {exc}")
    if settings.todoist.webhooks_enabled:
        connected_at = db.get_kv(KV_OAUTH_CONNECTED_AT)
        oauth_status = f"completed at {connected_at}" if connected_at else "pending"
        print(f"  Todoist webhook OAuth: {oauth_status}")
        if settings.server.public_url:
            print(f"  Webhook callback URL: {settings.server.public_url.rstrip('/')}/webhooks/todoist")
        else:
            print("  Webhook callback URL: set AUTOSCHEDULER_PUBLIC_URL or AUTOSCHEDULER_HOST")
    else:
        print("  Todoist webhooks are off (polling only)")
    gateway = CalDAVGateway(settings.calendar, settings.tz)
    try:
        names = gateway.list_calendars()
        print(f"✔ iCloud: calendars = {', '.join(names)}")
        if settings.calendar.target_calendar not in names:
            action = "will be created" if settings.calendar.create_target_calendar else "MISSING"
            print(f"  target calendar '{settings.calendar.target_calendar}' {action}")
        now = datetime.now(UTC)
        busy = gateway.list_busy_events(Interval(now, now + timedelta(days=7)))
        print(f"✔ iCloud: {len(busy)} events in busy calendars over the next 7 days")
    except Exception as exc:
        ok = False
        print(f"✘ iCloud: {exc}")
    finally:
        gateway.close()
    if settings.calendar.ics_feeds:
        from .calendar import IcsFeedReader

        now = datetime.now(UTC)
        week = Interval(now, now + timedelta(days=7))
        for feed in settings.calendar.ics_feeds:
            reader = IcsFeedReader([feed], settings.tz)
            try:
                count = len(reader.list_busy_events(week))
            finally:
                reader.close()
            if reader.warnings:
                ok = False
                print(f"✘ Feed {feed.name!r}: {reader.warnings[0]}")
            else:
                print(f"✔ Feed {feed.name!r}: {count} events over the next 7 days")
    if settings.ai.enabled:
        ok = _check_ai(settings) and ok
    return 0 if ok else 1


def _check_ai(settings: Settings) -> bool:
    """Estimate two sample tasks to verify the model connection and credentials."""
    from .ai.claude_code import ClaudeCodeLLM, LLMError
    from .ai.estimates import SCHEMA, SYSTEM_PROMPT

    llm = ClaudeCodeLLM(settings.ai)
    sample = (
        '{"tasks":[{"id":"1","title":"Write a one-page summary of today\'s lecture"},'
        '{"id":"2","title":"Take vitamin D"}]}'
    )
    try:
        output = llm.complete(SYSTEM_PROMPT, sample, SCHEMA)
    except LLMError as exc:
        print(f"✘ AI ({llm.name}): {exc}")
        return False
    results = ", ".join(
        f"{e.get('minutes')} min {e.get('category')}" for e in output.get("estimates", [])
    )
    print(f"✔ AI ({llm.name}): sample estimates: {results}")
    return True


def cmd_learning(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    """Show what has been learned from completions, drags, misses and deletions."""
    from .service import build_reconciler

    rec = build_reconciler(settings, db)
    summary = rec.learning_summary(datetime.now(UTC))
    ev = summary["evidence"]
    print(
        f"Evidence: {ev['duration_observations']} duration observations, "
        f"{ev['time_signals']} time signals (a key needs {ev['min_samples']})."
    )
    print("\nDuration corrections (applied to: "
          f"{', '.join(settings.learning.adjust_sources)}):")
    for f in summary["duration_factors"] or [{"key": "–", "factor": None, "samples": 0}]:
        if f["factor"] is None:
            print("  none yet")
            break
        print(f"  {f['key']:<28} ×{f['factor']:<5}  ({f['samples']} observations)")
    print("\nTime preferences:")
    if not summary["time_preferences"]:
        print("  none yet")
    for p in summary["time_preferences"]:
        origin = "config" if p["source"] == "config" else f"{p['samples']} signals"
        preferred = ", ".join(p["preferred"]) or "–"
        avoided = ", ".join(p["avoided"]) or "–"
        print(f"  {p['key']:<28} prefers {preferred}; avoids {avoided}  ({origin})")
    return 0


def cmd_busy(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    """List events from busy calendars and feeds, and whether each one blocks time."""
    from .calendar import CalDAVGateway, IcsFeedReader, ignore_reason

    tz = settings.tz
    now = datetime.now(UTC)
    window = Interval(now, now + timedelta(days=args.days))
    gateway = CalDAVGateway(settings.calendar, tz)
    feeds = IcsFeedReader(settings.calendar.ics_feeds, tz)
    try:
        events = gateway.list_busy_events(window) + feeds.list_busy_events(window)
    finally:
        gateway.close()
        feeds.close()
    for warning in feeds.warnings:
        print(f"! {warning}")

    blocking = 0
    current_day = None
    for ev in sorted(events, key=lambda e: (e.interval.start, e.calendar, e.summary)):
        start, end = ev.interval.start.astimezone(tz), ev.interval.end.astimezone(tz)
        if start.date() != current_day:
            current_day = start.date()
            print(f"\n{start:%a %d.%m.%Y}")
        if ev.all_day:
            when = "all day"
        elif end.date() != start.date():
            when = f"{start:%H:%M}–{end:%d.%m %H:%M}"
        else:
            when = f"{start:%H:%M}–{end:%H:%M}"
        reason = ignore_reason(ev, settings.calendar)
        blocking += reason is None
        mark = "■" if reason is None else "·"
        suffix = "" if reason is None else f"   (ignored: {reason})"
        print(f"  {mark} {when:<17} {ev.summary[:60]}  [{ev.calendar}]{suffix}")
    print(f"\n{len(events)} events, {blocking} block time (■), {len(events) - blocking} ignored (·)")
    return 0


def cmd_cleanup(settings: Settings, db: Database, args: argparse.Namespace) -> int:
    """Delete future scheduler-owned events (e.g. before uninstalling)."""
    from .calendar import CalDAVGateway

    now = datetime.now(UTC)
    statuses = [BlockStatus.PLANNED] + ([BlockStatus.LOCKED] if args.include_locked else [])
    gateway = CalDAVGateway(settings.calendar, settings.tz)
    removed = 0
    try:
        for block in db.blocks(statuses=statuses):
            if block.start <= now:
                continue
            if args.yes:
                if block.href:
                    gateway.delete_event(block.href, None)
                db.update_block(block.id, status=BlockStatus.REMOVED)
            removed += 1
    finally:
        gateway.close()
    verb = "deleted" if args.yes else "would delete (pass --yes)"
    print(f"{verb} {removed} future blocks")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="autoscheduler", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", help="path to config.yaml (default $AUTOSCHEDULER_CONFIG "
                        "or /config/config.yaml)")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("serve", help="run the background loop and HTTP API")
    sub.add_parser("check", help="validate configuration and connectivity")
    p_plan = sub.add_parser("plan", help="dry run: show the plan without writing")
    p_plan.add_argument("--full-sync", action="store_true")
    p_run = sub.add_parser("run", help="run one scheduling cycle now")
    p_run.add_argument("--full-sync", action="store_true")
    sub.add_parser("learning", help="show learned duration corrections and preferred times")
    p_busy = sub.add_parser("busy", help="list calendar events and whether they block time")
    p_busy.add_argument("--days", type=int, default=7)
    p_clean = sub.add_parser("cleanup", help="delete future scheduler blocks")
    p_clean.add_argument("--include-locked", action="store_true")
    p_clean.add_argument("--yes", action="store_true")
    args = parser.parse_args(argv)

    settings = load_settings(args.config)
    _setup_logging(settings.log_level)
    command = args.command or "serve"
    _require_credentials(settings)
    db = Database(settings.database_path)

    if command == "serve":
        return cmd_serve(settings, db, args)
    if command == "check":
        return cmd_check(settings, db, args)
    if command == "plan":
        return cmd_run(settings, db, args, dry=True)
    if command == "run":
        return cmd_run(settings, db, args, dry=False)
    if command == "learning":
        return cmd_learning(settings, db, args)
    if command == "busy":
        return cmd_busy(settings, db, args)
    if command == "cleanup":
        return cmd_cleanup(settings, db, args)
    parser.error(f"unknown command {command}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
