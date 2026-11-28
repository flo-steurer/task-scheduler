"""Background service: runs scheduling cycles periodically, with locking and backoff."""

from __future__ import annotations

import logging
import threading
import traceback
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from time import monotonic

from .ai.claude_code import ClaudeCodeLLM
from .ai.estimates import AIDurationEstimator, AIEstimateService
from .ai.links import AILinkService
from .ai.preparations import AIPreparationService
from .calendar import CalDAVGateway, IcsFeedReader
from .config import Settings
from .db import Database
from .estimation import default_chain
from .ports import CalendarGateway, GatewayError, TaskSource
from .reconcile import CycleReport, Reconciler
from .todoist import TodoistClient

log = logging.getLogger(__name__)

MAX_BACKOFF = timedelta(minutes=30)


def build_reconciler(settings: Settings, db: Database) -> Reconciler:
    todoist: TaskSource = TodoistClient(
        settings.todoist.api_token,
        settings.tz,
        base_url=settings.todoist.base_url,
        timeout=settings.todoist.request_timeout_seconds,
    )
    calendar: CalendarGateway = CalDAVGateway(settings.calendar, settings.tz)
    feeds = (
        IcsFeedReader(settings.calendar.ics_feeds, settings.tz)
        if settings.calendar.ics_feeds
        else None
    )
    estimators = default_chain(settings.scheduling)
    ai = None
    preparations = None
    links = None
    if settings.ai.enabled:
        ai = AIEstimateService(db, ClaudeCodeLLM(settings.ai), settings.ai)
        estimators.append(AIDurationEstimator(ai))
        if settings.ai.prepare_notes:
            cfg = settings.ai
            llm = ai.llm if cfg.prepare_model is None else ClaudeCodeLLM(
                cfg.model_copy(update={"model": cfg.prepare_model})
            )
            preparations = AIPreparationService(db, llm, cfg, ai)
        if settings.ai.link_events:
            links = AILinkService(db, ai.llm, settings.ai, settings.tz)
    return Reconciler(
        settings, db, todoist, calendar, estimators=estimators, feeds=feeds, ai=ai,
        preparations=preparations,
        links=links,
    )


@dataclass
class ServiceState:
    running: bool = False
    last_started: datetime | None = None
    last_finished: datetime | None = None
    last_status: str | None = None
    last_error: str | None = None
    last_counts: dict | None = None
    consecutive_failures: int = 0
    next_run: datetime | None = None
    last_webhook_at: datetime | None = None
    webhooks_received: int = 0
    last_trigger_reason: str | None = None


class SchedulerService:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        reconciler_factory: Callable[[Settings, Database], Reconciler] = build_reconciler,
        *,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self.settings = settings
        self.db = db
        self._factory = reconciler_factory
        self._reconciler: Reconciler | None = None
        self._lock = threading.Lock()
        self._schedule = threading.Condition()
        self._clock = clock
        self._pending_run: tuple[float, str] | None = None
        self._manual_run = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.state = ServiceState()

    @property
    def reconciler(self) -> Reconciler:
        if self._reconciler is None:
            self._reconciler = self._factory(self.settings, self.db)
        return self._reconciler

    # ------------------------------------------------------------------ cycles
    def run_once(
        self, *, trigger: str = "manual", dry_run: bool | None = None, force_full_sync: bool = False
    ) -> CycleReport:
        """Run one cycle synchronously. Raises on failure (after recording it)."""
        dry = self.settings.sync.dry_run if dry_run is None else dry_run
        with self._lock:
            self.state.running = True
            self.state.last_trigger_reason = trigger
            self.state.last_started = datetime.now(UTC)
            run_id = self.db.start_run(trigger, dry)
            try:
                report = self.reconciler.run_cycle(dry_run=dry, force_full_sync=force_full_sync)
            except Exception as exc:
                self.state.last_status = "error"
                self.state.last_error = f"{type(exc).__name__}: {exc}"
                self.state.consecutive_failures += 1
                self.db.finish_run(run_id, "error", {}, traceback.format_exc(limit=8))
                # Drop the reconciler so connections are rebuilt on the next attempt.
                self._close_reconciler()
                raise
            finally:
                self.state.running = False
                self.state.last_finished = datetime.now(UTC)
            status = "ok" if not report.errors else "partial"
            summary = report.to_dict()
            self.db.finish_run(run_id, status, summary)
            self.state.last_status = status
            self.state.last_error = "; ".join(report.errors) or None
            self.state.last_counts = summary["counts"]
            self.state.consecutive_failures = 0
            self._log_report(report)
            return report

    def _log_report(self, report: CycleReport) -> None:
        counts = report.counts()
        log.info(
            "cycle done%s: %d eligible tasks, actions=%s, locked=%d, missed=%d, completed=%d, "
            "unscheduled=%d, deadline misses=%d",
            " (dry-run)" if report.dry_run else "",
            report.eligible_tasks,
            counts or "{}",
            len(report.locked),
            len(report.missed),
            len(report.completed),
            len(report.unscheduled),
            len(report.deadline_misses),
        )
        for warning in report.warnings:
            log.warning(warning)
        for error in report.errors:
            log.error(error)

    # ------------------------------------------------------------------ loop
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="scheduler-loop", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 30) -> None:
        with self._schedule:
            self._stop.set()
            self._schedule.notify()
        if self._thread:
            self._thread.join(timeout)
        self._close_reconciler()

    def trigger(self) -> None:
        """Ask the loop to run as soon as possible."""
        with self._schedule:
            self._manual_run = True
            self._schedule.notify()

    def request_run(self, reason: str, delay_seconds: float) -> None:
        """Schedule a run at the first request's deadline and coalesce later requests."""
        with self._schedule:
            if self._pending_run is None:
                self._pending_run = (self._clock() + max(0, delay_seconds), reason)
                self._schedule.notify()

    def record_webhook(self) -> None:
        with self._schedule:
            self.state.last_webhook_at = datetime.now(UTC)
            self.state.webhooks_received += 1

    def _wait_for_cycle(self, poll_at: float) -> str | None:
        with self._schedule:
            while not self._stop.is_set():
                now = self._clock()
                if self._manual_run:
                    self._manual_run = False
                    return "api"
                if self._pending_run is not None:
                    deadline, reason = self._pending_run
                    if deadline <= now:
                        self._pending_run = None
                        return reason
                    next_at = min(poll_at, deadline)
                else:
                    next_at = poll_at
                if poll_at <= now:
                    return "timer"
                delay = next_at - now
                self.state.next_run = datetime.now(UTC) + timedelta(seconds=delay)
                self._schedule.wait(delay)
            return None

    def _delay(self) -> timedelta:
        base = timedelta(minutes=self.settings.sync.interval_minutes)
        if self.state.consecutive_failures:
            backoff = base * (2 ** min(self.state.consecutive_failures - 1, 6))
            return min(backoff, MAX_BACKOFF)
        return base

    def _loop(self) -> None:
        log.info(
            "scheduler loop started (interval %s min, dry_run=%s)",
            self.settings.sync.interval_minutes,
            self.settings.sync.dry_run,
        )
        poll_at = self._clock()
        while (trigger := self._wait_for_cycle(poll_at)) is not None:
            self.state.next_run = None
            try:
                self.run_once(trigger=trigger)
            except GatewayError as exc:  # expected: network/auth problems → one log line
                log.error(
                    "scheduling cycle failed (attempt %d): %s",
                    self.state.consecutive_failures,
                    exc,
                )
            except Exception:
                log.exception("scheduling cycle failed (attempt %d)", self.state.consecutive_failures)
            poll_at = self._clock() + self._delay().total_seconds()
        self.state.next_run = None
        log.info("scheduler loop stopped")

    def _close_reconciler(self) -> None:
        if self._reconciler is None:
            return
        rec = self._reconciler
        for gateway in (rec.todoist, rec.calendar, rec.feeds):
            if gateway is None:
                continue
            try:
                gateway.close()
            except Exception:  # pragma: no cover - best effort
                log.debug("error closing gateway", exc_info=True)
        self._reconciler = None
