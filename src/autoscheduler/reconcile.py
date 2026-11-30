"""One scheduling cycle: Todoist → plan → iCloud Calendar.

See docs/PLAN.md ("Scheduling cycle") for the step-by-step description.
"""

from __future__ import annotations

import logging
import uuid
from collections import defaultdict
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from math import ceil

from . import engine
from .ai import Extensions, FeedbackKind, build_extensions
from .ai.estimates import AIEstimateService
from .ai.links import AILinkService, apply_link, event_key
from .ai.preparations import AIPreparationService
from .calendar.filters import ignore_reason
from .config import DeletedEventPolicy, ManualMovePolicy, Settings, WriteBackMode
from .db import BlockRow, Database, TaskEstimateRow
from .domain import (
    ACTIVE_BLOCK_STATUSES,
    BlockStatus,
    BusyEvent,
    EventDraft,
    ExistingBlock,
    Interval,
    ManagedEvent,
    PlannableTask,
    TodoistTask,
)
from .estimation import Estimate, EstimatorChain, default_chain
from .learning import DurationObservation, LearnedModel, TaskContext, TimeSignal
from .learning.extract import FEEDBACK_LIMIT, context_to_data, extract_evidence
from .learning.learners import LearnedDurationEstimator, build_model, hour_preference_for
from .learning.summary import summarize
from .ports import (
    BusySource,
    CalendarGateway,
    ConflictError,
    GatewayError,
    TaskSource,
    TodoistSyncResult,
)
from .tasks import (
    build_plannable,
    check_eligibility,
    event_content_hash,
    local_midnight,
    make_draft,
    remaining_hint,
    task_hash,
)

log = logging.getLogger(__name__)

# Blocks this long before a completion count as work on the task (spill-over sessions).
OBSERVATION_WINDOW = timedelta(hours=72)
MISSED_CREDIT_WINDOW = timedelta(days=14)
MISSED_BLOCK_NOTE = "Missed – the task was still open after this block."

KV_SYNC_TOKEN = "todoist.sync_token"
KV_LAST_FULL_SYNC = "todoist.last_full_sync"
KV_USER_ID = "todoist.user_id"
TOLERANCE = timedelta(seconds=59)


def _same(a: Interval, b: Interval) -> bool:
    return abs(a.start - b.start) <= TOLERANCE and abs(a.end - b.end) <= TOLERANCE


def new_uid(task_id: str) -> str:
    return f"as-{task_id}-{uuid.uuid4().hex[:12]}@autoscheduler"


@dataclass
class Action:
    kind: str  # create | move | refresh | delete | missed
    task_id: str
    title: str
    start: datetime | None = None
    end: datetime | None = None
    uid: str | None = None
    note: str = ""


@dataclass
class CycleReport:
    started_at: datetime
    dry_run: bool
    full_sync: bool = False
    tasks_changed: int = 0
    eligible_tasks: int = 0
    actions: list[Action] = field(default_factory=list)
    locked: list[str] = field(default_factory=list)
    user_deleted: list[str] = field(default_factory=list)
    missed: list[str] = field(default_factory=list)
    completed: list[str] = field(default_factory=list)
    unscheduled: list[dict] = field(default_factory=list)
    deadline_misses: dict[str, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    plan: list[dict] = field(default_factory=list)
    due_date_slips: dict[str, str] = field(default_factory=dict)

    def counts(self) -> dict[str, int]:
        c: dict[str, int] = defaultdict(int)
        for a in self.actions:
            c[a.kind] += 1
        return dict(c)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["counts"] = self.counts()
        return d


class Reconciler:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        todoist: TaskSource,
        calendar: CalendarGateway,
        *,
        estimators: EstimatorChain | None = None,
        extensions: Extensions | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        feeds: BusySource | None = None,
        ai: AIEstimateService | None = None,
        preparations: AIPreparationService | None = None,
        links: AILinkService | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.todoist = todoist
        self.calendar = calendar
        self.feeds = feeds
        self.ai = ai
        self._projects: dict[str, str] = {}
        self._remaining_notes: dict[str, str] = {}
        self._link_notes: dict[str, str] = {}
        self.links = links if settings.ai.enabled and settings.ai.link_events else None
        self._estimate_rows: dict[str, TaskEstimateRow] = {}
        self.last_model: LearnedModel | None = None
        self.estimators = estimators or default_chain(settings.scheduling)
        self.ext = extensions or build_extensions(settings, self.estimators)
        self.preparations = preparations if settings.ai.enabled and settings.ai.prepare_notes else None
        if self.preparations is not None:
            self.ext = Extensions(self.preparations, self.ext.breakdown)
        self.clock = clock
        self.tz = settings.tz
        self._target_ready = False

    # ------------------------------------------------------------------ entry point
    def run_cycle(
        self, *, dry_run: bool | None = None, force_full_sync: bool = False
    ) -> CycleReport:
        dry = self.settings.sync.dry_run if dry_run is None else dry_run
        now = self.clock()
        report = CycleReport(started_at=now, dry_run=dry)

        if not self._target_ready:
            self.calendar.ensure_target_calendar()
            self._target_ready = True

        self._sync_todoist(report, force_full_sync)

        horizon_end = self._horizon_end(now)
        window = Interval(now - timedelta(days=self.settings.sync.lookback_days), horizon_end)
        extra_busy, managed = self._inspect_managed_calendar(window, now, report, dry)
        preview_misses = self._settle_blocks(now, managed, report, dry)

        sched = self.settings.scheduling
        # From local midnight: the start of the day is harmless for planning and keeps the
        # event context sent to the AI stable during the day.
        day_start = local_midnight(now.astimezone(self.tz).date(), self.tz)
        busy_window = Interval(
            min(day_start, now - timedelta(minutes=sched.buffer_after_events_minutes)),
            horizon_end + timedelta(minutes=sched.buffer_before_events_minutes),
        )
        events = self.list_busy_events(busy_window, report)
        busy = self._busy_intervals(events, extra_busy)
        plannables, estimates = self._plannable_tasks(now, report, events, preview_misses)
        fixed, existing = self._block_inputs(now, horizon_end)

        result = engine.plan(
            plannables,
            busy,
            existing,
            self.settings.scheduling,
            self.tz,
            now,
            fixed=fixed,
            horizon_end=horizon_end,
            hints=None,
        )
        report.warnings += result.warnings
        report.deadline_misses = {k: v.isoformat() for k, v in result.deadline_misses.items()}
        report.due_date_slips = {k: v.isoformat() for k, v in result.due_date_slips.items()}
        report.unscheduled = [
            {"task_id": u.task_id, "reason": u.reason, "scheduled_minutes": u.scheduled_minutes}
            for u in result.unscheduled
        ]
        if self.preparations is not None:
            report.warnings += self.preparations.refresh(
                result.placements, estimates, self._projects, now
            )
        self._apply(result.placements, estimates, now, report, dry)
        self._write_back(now, report, dry)
        report.plan.sort(key=lambda r: r["start"])
        return report

    # ------------------------------------------------------------------ helpers
    def _frozen_until(self, now: datetime) -> datetime:
        """Blocks starting before this are kept where they are. New blocks are only placed after
        the lead time, so a block about to start must not be moved: it would be pushed back on
        every cycle and never start."""
        return now + timedelta(minutes=self.settings.scheduling.lead_time_minutes)

    def _horizon_end(self, now: datetime) -> datetime:
        today = now.astimezone(self.tz).date()
        end_day = today + timedelta(days=self.settings.scheduling.horizon_days + 1)
        return datetime.combine(end_day, time(0), tzinfo=self.tz).astimezone(UTC)

    # ------------------------------------------------------------------ step 1
    def _sync_todoist(self, report: CycleReport, force_full: bool) -> None:
        token = self.db.get_kv(KV_SYNC_TOKEN)
        last_full_raw = self.db.get_kv(KV_LAST_FULL_SYNC)
        interval = timedelta(hours=self.settings.todoist.full_sync_interval_hours)
        if last_full_raw and self.clock() - datetime.fromisoformat(last_full_raw) > interval:
            force_full = True
        if force_full and token:
            # A full sync omits completed tasks, so anything completed since the last sync
            # would look deleted. Apply the pending incremental changes first.
            self._apply_sync(self.todoist.sync(token), report)
        self._apply_sync(self.todoist.sync(None if force_full or not token else token), report)

    def _apply_sync(self, result: TodoistSyncResult, report: CycleReport) -> None:
        report.full_sync = result.full_sync
        report.tasks_changed += len(result.tasks)
        if result.projects:
            self.db.upsert_projects((p.id, p.name, p.is_deleted) for p in result.projects)
        self.db.upsert_tasks(result.tasks)
        if result.full_sync:
            gone = self.db.mark_missing_tasks_deleted({t.id for t in result.tasks if t.is_open})
            if gone:
                log.info("tasks no longer in Todoist: %s", gone)
            self.db.set_kv(KV_LAST_FULL_SYNC, self.clock().isoformat())
        if result.user_id:
            self.db.set_kv(KV_USER_ID, result.user_id)
        self.db.set_kv(KV_SYNC_TOKEN, result.sync_token)

    # ------------------------------------------------------------------ step 2
    def _inspect_managed_calendar(
        self, window: Interval, now: datetime, report: CycleReport, dry: bool
    ) -> tuple[list[Interval], dict[str, ManagedEvent]]:
        """Reconcile known blocks and return foreign busy intervals and observed events."""
        events = self.calendar.list_managed_events(window)
        by_uid: dict[str, ManagedEvent] = {e.uid: e for e in events}
        foreign = [e.interval for e in events if not e.task_id]

        # Adopt events we created but no longer know about (e.g. after a DB reset).
        for ev in events:
            if not ev.task_id:
                continue
            row = self.db.block_by_uid(ev.uid)
            if row is None:
                log.info("adopting existing calendar block %s for task %s", ev.uid, ev.task_id)
                self.db.add_block(
                    BlockRow(
                        task_id=ev.task_id,
                        chunk_index=ev.chunk_index,
                        uid=ev.uid,
                        href=ev.href,
                        etag=ev.etag,
                        start=ev.interval.start,
                        end=ev.interval.end,
                        written_start=ev.interval.start,
                        written_end=ev.interval.end,
                        status=BlockStatus.PLANNED,
                        content_hash=ev.content_hash,
                    )
                )
            elif row.status == BlockStatus.REMOVED and ev.interval.start > now and not dry:
                # A delete that did not go through earlier – clean it up now.
                self._delete_event(row, report, reason="stale removed block")

        for block in self.db.active_blocks():
            ev = by_uid.get(block.uid)
            if ev is None and block.href:
                try:
                    ev = self.calendar.get_managed_event(block.href)
                except GatewayError as exc:
                    report.warnings.append(f"could not verify block {block.uid}: {exc}")
                    continue
            if ev is None:
                self._handle_user_deleted(block, now, report)
                continue
            by_uid[block.uid] = ev
            updates: dict = {"etag": ev.etag, "href": ev.href}
            if not _same(ev.interval, block.written_interval):
                updates.update(start=ev.interval.start, end=ev.interval.end)
                if not _same(ev.interval, block.interval) or block.status != BlockStatus.LOCKED:
                    self.db.add_feedback(
                        FeedbackKind.MANUAL_MOVE,
                        block.task_id,
                        block.id,
                        from_start=block.written_start.isoformat(),
                        from_end=block.written_end.isoformat(),
                        to_start=ev.interval.start.isoformat(),
                        to_end=ev.interval.end.isoformat(),
                        **self._feedback_context(block.task_id),
                    )
                if self.settings.scheduling.manual_move_policy is ManualMovePolicy.LOCK:
                    if block.status != BlockStatus.LOCKED:
                        report.locked.append(block.task_id)
                    updates["status"] = BlockStatus.LOCKED
                else:
                    # Accept the new time as ours; the scheduler may move it again.
                    updates.update(written_start=ev.interval.start, written_end=ev.interval.end)
            self.db.update_block(block.id, **updates)
        return foreign, by_uid

    def _handle_user_deleted(self, block: BlockRow, now: datetime, report: CycleReport) -> None:
        self.db.update_block(block.id, status=BlockStatus.USER_DELETED)
        if block.end <= now:
            return  # user cleaned up history – no policy applies
        report.user_deleted.append(block.task_id)
        self.db.add_feedback(
            FeedbackKind.USER_DELETED,
            block.task_id,
            block.id,
            start=block.start.isoformat(),
            end=block.end.isoformat(),
            **self._feedback_context(block.task_id),
        )
        policy = self.settings.scheduling.deleted_event_policy
        task = self.db.get_task(block.task_id)
        if task is None:
            return
        if policy is DeletedEventPolicy.SKIP_DAY:
            _, skip = self.db.task_state(task.id)
            skip.append(block.start.astimezone(self.tz).date().isoformat())
            self.db.set_task_state(task.id, skip_dates=skip)
        elif policy is DeletedEventPolicy.UNSCHEDULE:
            self.db.set_task_state(task.id, suspended_hash=self._task_hash(task))

    # ------------------------------------------------------------------ step 3
    def _settle_blocks(
        self, now: datetime, managed: dict[str, ManagedEvent], report: CycleReport, dry: bool
    ) -> dict[str, list[BlockRow]]:
        """Handle blocks of closed tasks and blocks that already ended."""
        completed_tasks: set[str] = set()
        preview_misses: dict[str, list[BlockRow]] = defaultdict(list)
        sched = self.settings.scheduling
        grace = timedelta(minutes=sched.missed_grace_minutes)
        for block in self.db.active_blocks():
            task = self.db.get_task(block.task_id)
            closed = task is None or not task.is_open
            if closed:
                if block.start > now:
                    if not dry:
                        self._delete_event(block, report, reason="task closed")
                else:
                    self.db.update_block(block.id, status=BlockStatus.DONE)
                if task is not None and task.checked and task.id not in completed_tasks:
                    completed_tasks.add(task.id)
                    report.completed.append(task.id)
                    self._record_completion(task, now)
            elif block.end + grace <= now:
                assert task is not None
                status = BlockStatus.MISSED
                local_day = block.start.astimezone(self.tz).date()
                if task.due_is_recurring and task.due_date and task.due_date > local_day:
                    status = BlockStatus.DONE  # recurring task advanced → occurrence done
                    self.db.add_feedback(
                        FeedbackKind.COMPLETED,
                        task.id,
                        block.id,
                        recurring=True,
                        blocks=[[block.start.isoformat(), block.end.isoformat()]],
                        **self._feedback_context(task.id),
                    )
                else:
                    report.missed.append(task.id)
                    if dry:
                        # Use the miss in this preview's plan without consuming the live transition.
                        preview_misses[task.id].append(block)
                    else:
                        self.db.add_feedback(
                            FeedbackKind.MISSED,
                            task.id,
                            block.id,
                            start=block.start.isoformat(),
                            end=block.end.isoformat(),
                            **self._feedback_context(task.id),
                        )
                if not dry or status == BlockStatus.DONE:
                    self.db.update_block(block.id, status=status)
                if sched.keep_past_blocks:
                    event = managed.get(block.uid)
                    if status == BlockStatus.MISSED and sched.missed_block_marker and event:
                        self._mark_missed(block, event, task, report, dry)
                elif not dry:
                    self._delete_event(block, report, reason="past block", status=status)
        return preview_misses

    def _mark_missed(
        self, block: BlockRow, event: ManagedEvent, task: TodoistTask, report: CycleReport, dry: bool
    ) -> None:
        if MISSED_BLOCK_NOTE in event.description.splitlines():
            return  # An already marked event may have been adopted after a database reset.
        summary = self.settings.scheduling.missed_block_marker + event.summary
        if not dry:
            description = MISSED_BLOCK_NOTE
            if event.description:
                description = f"{event.description}\n\n{description}"
            url = event.url or task.url
            draft = EventDraft(
                uid=block.uid,
                task_id=task.id,
                chunk_index=event.chunk_index,
                chunk_count=None,
                summary=summary,
                description=description,
                url=url,
                interval=event.interval,
                content_hash=event_content_hash(summary, description, url, self.settings.timezone),
                apply_title_prefix=False,
            )
            # This block is already MISSED. A failed write leaves the history as-is.
            try:
                updated = self.calendar.update_event(event.href, draft, event.etag)
            except ConflictError:
                report.warnings.append(
                    f"could not mark block {block.uid} missed: event changed concurrently"
                )
                return
            except GatewayError as exc:
                report.warnings.append(f"could not mark block {block.uid} missed: {exc}")
                return
            self.db.update_block(
                block.id,
                href=updated.href,
                etag=updated.etag,
                start=updated.interval.start,
                end=updated.interval.end,
                written_start=draft.interval.start,
                written_end=draft.interval.end,
                chunk_index=draft.chunk_index,
                content_hash=draft.content_hash,
            )
        report.actions.append(
            Action("missed", task.id, summary, event.interval.start, event.interval.end, block.uid)
        )

    def _feedback_context(self, task_id: str) -> dict:
        """Context and planned estimate stored with feedback rows for learning."""
        out: dict = {"context": context_to_data(self._context_for_id(task_id))}
        est = self.db.task_estimates().get(task_id)
        if est is not None:
            out.update(base_minutes=est.base_minutes, base_source=est.base_source)
        return out

    def _record_completion(self, task: TodoistTask, now: datetime) -> None:
        """Record what the user actually spent on a completed task (see learning.extract)."""
        completed_at = task.completed_at or now
        grace = timedelta(minutes=self.settings.scheduling.missed_grace_minutes)
        worked = [
            b
            for b in self.db.blocks(task_id=task.id)
            if b.status not in (BlockStatus.REMOVED, BlockStatus.USER_DELETED)
            and completed_at - OBSERVATION_WINDOW <= b.start < completed_at
        ]
        data: dict = {"completed_at": completed_at.isoformat(), **self._feedback_context(task.id)}
        if worked:
            data["blocks"] = [
                [b.start.isoformat(), min(b.end, completed_at).isoformat()] for b in worked
            ]
            if completed_at <= max(b.end for b in worked) + grace:
                data["observed_minutes"] = round(
                    sum((min(b.end, completed_at) - b.start).total_seconds() for b in worked) / 60,
                    1,
                )
        self.db.add_feedback(
            FeedbackKind.COMPLETED, task.id, worked[-1].id if worked else None, **data
        )

    # ------------------------------------------------------------------ learning
    def _context_for(self, task: TodoistTask) -> TaskContext:
        category = None
        if self.ai is not None and (cached := self.ai.cached(task)) is not None:
            category = cached.category
        else:
            row = self._estimate_rows.get(task.id)
            category = row.category if row else None
        scheduled = self.settings.todoist.scheduled_label
        return TaskContext(
            category=category,
            project=self._projects.get(task.project_id or "") or None,
            labels=tuple(sorted(label for label in task.labels if label != scheduled)),
        )

    def _context_for_id(self, task_id: str) -> TaskContext:
        task = self.db.get_task(task_id)
        return self._context_for(task) if task is not None else TaskContext()

    def learning_evidence(self) -> tuple[list[DurationObservation], list[TimeSignal]]:
        if not self._projects:
            self._projects = self.db.project_names()
            self._estimate_rows = self.db.task_estimates()
        return extract_evidence(self.db.feedback(limit=FEEDBACK_LIMIT), self._context_for_id)

    def learning_summary(self, now: datetime) -> dict:
        """What has been learned so far, for the API and CLI."""
        return summarize(self.learned_model(now), *self.learning_evidence())

    def learned_model(self, now: datetime) -> LearnedModel:
        """Build the learned model from the feedback table (best effort)."""
        cfg = self.settings.learning
        if not cfg.enabled:
            return LearnedModel(min_samples=cfg.min_samples)
        try:
            observations, signals = self.learning_evidence()
            return build_model(observations, signals, cfg, now, self.tz)
        except Exception:  # learning must never break scheduling
            log.exception("learning failed; planning without learned preferences")
            return LearnedModel(min_samples=cfg.min_samples)

    # ------------------------------------------------------------------ step 4
    def list_busy_events(self, window: Interval, report: CycleReport | None = None) -> list[BusyEvent]:
        """All events from busy calendars and feeds, before filtering."""
        events = list(self.calendar.list_busy_events(window))
        if self.feeds is not None:
            events += self.feeds.list_busy_events(window)
            if report is not None:
                report.warnings.extend(self.feeds.warnings)
        return events

    def _busy_intervals(self, events: list[BusyEvent], extra: list[Interval]) -> list[Interval]:
        cal = self.settings.calendar
        return list(extra) + [ev.interval for ev in events if ignore_reason(ev, cal) is None]

    def _context_events(self, events: list[BusyEvent], horizon_end: datetime) -> list[BusyEvent]:
        """Events worth linking tasks to: blocking ones plus all-day, free and tentative ones
        (an all-day exam or trip matters), but not those ignored by title or length rules."""
        cal = self.settings.calendar
        seen: dict[str, BusyEvent] = {}
        for ev in events:
            reason = ignore_reason(ev, cal)
            if reason not in (None, "all-day", "shown as free", "tentative"):
                continue
            if ev.all_day and ev.interval.duration > timedelta(days=3):
                continue  # semester, holidays and similar spans
            if ev.interval.start >= horizon_end:
                continue
            seen.setdefault(event_key(ev), ev)
        return sorted(seen.values(), key=lambda ev: (ev.interval.start, ev.summary))

    def _task_hash(self, task: TodoistTask) -> str:
        return task_hash(task, ignore_labels={self.settings.todoist.scheduled_label})

    def _plannable_tasks(
        self,
        now: datetime,
        report: CycleReport,
        events: list[BusyEvent],
        preview_misses: dict[str, list[BlockRow]],
    ) -> tuple[list[PlannableTask], dict[str, Estimate]]:
        projects = self.db.project_names()
        self._projects = projects
        self._estimate_rows = self.db.task_estimates()
        user_id = self.db.get_kv(KV_USER_ID)
        today = now.astimezone(self.tz).date()
        committed: dict[str, int] = defaultdict(int)
        frozen = self._frozen_until(now)
        preview_missed_ids = {block.id for blocks in preview_misses.values() for block in blocks}
        for block in self.db.active_blocks():
            if block.id in preview_missed_ids:
                continue
            # Locked, ongoing and just-ended (within grace period) blocks cover work time.
            if block.status == BlockStatus.LOCKED or block.start <= frozen:
                committed[block.task_id] += block.interval.minutes

        self._remaining_notes.clear()
        candidates: list[tuple[TodoistTask, list[str], int | None, datetime | None]] = []
        for task in self.db.all_tasks(open_only=True):
            reported = remaining_hint(task)
            reported_at = self.db.sync_task_progress(task.id, reported, now)
            if not check_eligibility(task, self.settings, projects, user_id, today).eligible:
                continue
            suspended, skip_dates = self.db.task_state(task.id)
            if suspended:
                if suspended == self._task_hash(task):
                    continue
                self.db.set_task_state(task.id, suspended_hash=None)  # task changed → resume
            candidates.append((task, skip_dates, reported, reported_at))

        if self.ai is not None:
            report.warnings.extend(self.ai.refresh([t for t, *_ in candidates], projects))
        self._link_notes.clear()
        context_events: dict[str, BusyEvent] = {}
        if self.links is not None and events:
            linkable = self._context_events(events, self._horizon_end(now))
            context_events = {event_key(ev): ev for ev in linkable}
            report.warnings.extend(
                self.links.refresh(
                    [t for t, *_ in candidates if not (t.due_datetime and t.due_datetime > now)],
                    linkable,  # from local midnight, so the list is stable all day
                    projects,
                    today,
                )
            )

        model = self.learned_model(now)
        self.last_model = model
        learned = LearnedDurationEstimator(
            self.estimators, model, self._context_for, self.settings.learning
        )
        estimate_rows: list[TaskEstimateRow] = []
        out: list[PlannableTask] = []
        estimates: dict[str, Estimate] = {}
        for task, skip_dates, reported, reported_at in candidates:
            base = learned.base(task)
            estimate = learned.estimate(task)
            estimates[task.id] = estimate
            context = self._context_for(task)
            estimate_rows.append(
                TaskEstimateRow(
                    task_id=task.id,
                    base_minutes=base.minutes,
                    base_source=base.source,
                    minutes=estimate.minutes,
                    adjustment=estimate.adjustment,
                    category=context.category,
                )
            )
            remaining = self._remaining_minutes(
                task, estimate.minutes, committed[task.id], reported, reported_at, now,
                preview_misses.get(task.id, []),
            )
            if remaining <= 0:
                continue
            blocked = {d for d in (date.fromisoformat(x) for x in skip_dates) if d >= today}
            if len(blocked) != len(skip_dates):
                self.db.set_task_state(task.id, skip_dates=[d.isoformat() for d in blocked])
            plannable = build_plannable(
                task, estimate, remaining, self.settings, now, blocked,
                hour_preference=hour_preference_for(model, context),
            )
            link = self.links.link_for(task, context_events) if self.links else None
            if link and (note := apply_link(plannable, link, self.settings, now)):
                self._link_notes[task.id] = note
            out.append(plannable)
        self.db.save_task_estimates(estimate_rows)
        report.eligible_tasks = len(out)
        return out, estimates

    def _remaining_minutes(
        self,
        task: TodoistTask,
        estimate: int,
        committed: int,
        reported: int | None,
        reported_at: datetime | None,
        now: datetime,
        preview_misses: list[BlockRow],
    ) -> int:
        sched = self.settings.scheduling
        credit_start = now - MISSED_CREDIT_WINDOW
        if task.due_is_recurring and task.due_date:
            credit_start = max(credit_start, local_midnight(task.due_date, self.tz))
        if reported_at is not None:
            credit_start = max(credit_start, reported_at)
            preview_missed_ids = {block.id for block in preview_misses}
            committed = sum(
                block.interval.minutes
                for block in self.db.blocks(
                    task_id=task.id,
                    statuses=(*ACTIVE_BLOCK_STATUSES, BlockStatus.DONE),
                    start_at=reported_at,
                )
                if block.id not in preview_missed_ids
                and (block.start <= self._frozen_until(now) or block.status == BlockStatus.LOCKED)
            )

        missed_minutes = 0
        if sched.missed_block_credit and sched.max_missed_credit_fraction:
            missed = self.db.blocks(
                task_id=task.id, statuses=(BlockStatus.MISSED,), start_at=credit_start
            )
            missed_minutes = sum(
                block.interval.minutes
                for block in [*missed, *preview_misses]
                if credit_start <= block.start < now
            )
        credit = min(
            missed_minutes * sched.missed_block_credit,
            estimate * sched.max_missed_credit_fraction,
        )
        budget = estimate if reported is None else reported
        remaining = max(0, ceil(budget - committed - credit))
        if reported is not None or credit:
            if remaining:
                remaining = max(remaining, sched.min_block_minutes)
            reason = "reported" if reported is not None else "after missed blocks"
            self._remaining_notes[task.id] = f"Remaining: {remaining} min ({reason})"
        return remaining

    def _block_inputs(
        self, now: datetime, horizon_end: datetime
    ) -> tuple[list[Interval], list[ExistingBlock]]:
        fixed: list[Interval] = []
        existing: list[ExistingBlock] = []
        for block in self.db.active_blocks():
            if block.end <= now or block.start >= horizon_end:
                continue
            if block.status == BlockStatus.LOCKED or block.start <= self._frozen_until(now):
                fixed.append(block.interval)
            else:
                existing.append(
                    ExistingBlock(block.id, block.task_id, block.chunk_index, block.interval, False)
                )
        return fixed, existing

    # ------------------------------------------------------------------ step 5
    def _apply(
        self,
        placements: list,
        estimates: dict[str, Estimate],
        now: datetime,
        report: CycleReport,
        dry: bool,
    ) -> None:
        projects = self.db.project_names()
        by_task: dict[str, list] = defaultdict(list)
        for p in placements:
            by_task[p.task_id].append(p)

        movable: dict[str, list[BlockRow]] = defaultdict(list)  # future planned blocks
        pinned: dict[str, list[BlockRow]] = defaultdict(list)  # locked / ongoing blocks
        for block in self.db.active_blocks():
            if block.end <= now:
                continue
            if block.status == BlockStatus.PLANNED and block.start > self._frozen_until(now):
                movable[block.task_id].append(block)
            else:
                pinned[block.task_id].append(block)

        for task_id in sorted(set(by_task) | set(movable) | set(pinned)):
            task = self.db.get_task(task_id)
            wanted = sorted(by_task.get(task_id, []), key=lambda p: p.interval.start)
            pool = {b.id: b for b in movable.get(task_id, [])}
            reserved = {p.reused_block_id for p in wanted if p.reused_block_id in pool}
            # Chronological numbering over everything that will exist for this task.
            slots: list[tuple[datetime, object]] = [(b.start, b) for b in pinned.get(task_id, [])]
            slots += [(p.interval.start, p) for p in wanted]
            slots.sort(key=lambda x: x[0])
            count = len(slots)
            for index, (_, item) in enumerate(slots):
                if task is None or not task.is_open:
                    break
                report.plan.append(
                    self._plan_row(task, item, index, count, report.due_date_slips.get(task_id))
                )
                if isinstance(item, BlockRow):  # pinned: refresh text only
                    self._ensure_event(
                        task, item, item.interval, index, count, projects, estimates, report, dry
                    )
                    continue
                block = pool.pop(item.reused_block_id, None) if item.reused_block_id else None
                spare = [k for k in pool if k not in reserved]
                if block is None and spare:
                    # Prefer recycling an unreserved block of the same task over delete+create.
                    block = pool.pop(min(spare, key=lambda k: pool[k].start))
                if block is None:
                    self._create_event(
                        task, item.interval, index, count, projects, estimates, report, dry
                    )
                else:
                    self._ensure_event(
                        task, block, item.interval, index, count, projects, estimates, report, dry
                    )
            for block in pool.values():  # obsolete blocks
                if not dry:
                    self._delete_event(block, report, reason="no longer planned")
                else:
                    report.actions.append(
                        Action("delete", task_id, task.content if task else "?", block.start,
                               block.end, block.uid, "no longer planned")
                    )

    def _draft(self, task, uid, interval, index, count, projects, estimates, report: CycleReport):
        extra = None
        try:
            extra = self.ext.preparer.prepare(task)
        except Exception:
            log.exception("task preparer failed for %s", task.id)
        late = report.due_date_slips.get(task.id)
        return make_draft(
            uid=uid,
            task=task,
            interval=interval,
            timezone=self.settings.timezone,
            chunk_index=index,
            chunk_count=count,
            project_name=projects.get(task.project_id or ""),
            estimate=estimates.get(task.id),
            extra=extra,
            remaining_note=self._remaining_notes.get(task.id),
            link_note=self._link_notes.get(task.id),
            due_date_slip=date.fromisoformat(late) if late else None,
            mark_late_blocks=self.settings.scheduling.mark_late_blocks,
        )

    def _create_event(self, task, interval, index, count, projects, estimates, report, dry):
        uid = new_uid(task.id)
        draft = self._draft(task, uid, interval, index, count, projects, estimates, report)
        report.actions.append(
            Action("create", task.id, task.content, interval.start, interval.end, uid)
        )
        if dry:
            return
        try:
            ev = self.calendar.create_event(draft)
        except GatewayError as exc:
            report.errors.append(f"create failed for task {task.id}: {exc}")
            return
        self.db.add_block(
            BlockRow(
                task_id=task.id,
                chunk_index=index,
                uid=uid,
                href=ev.href,
                etag=ev.etag,
                start=interval.start,
                end=interval.end,
                written_start=interval.start,
                written_end=interval.end,
                status=BlockStatus.PLANNED,
                content_hash=draft.content_hash,
            )
        )

    def _ensure_event(
        self, task, block: BlockRow, interval, index, count, projects, estimates, report, dry
    ):
        draft = self._draft(task, block.uid, interval, index, count, projects, estimates, report)
        moved = not _same(interval, block.interval)
        if not moved and draft.content_hash == block.content_hash:
            return
        kind = "move" if moved else "refresh"
        report.actions.append(Action(kind, task.id, task.content, interval.start, interval.end, block.uid))
        if dry:
            return
        if not block.href:
            report.errors.append(f"block {block.uid} has no href; cannot update")
            return
        try:
            ev = self.calendar.update_event(block.href, draft, block.etag)
        except ConflictError:
            report.warnings.append(f"block {block.uid} changed concurrently; will retry")
            return
        except GatewayError as exc:
            report.errors.append(f"update failed for task {task.id}: {exc}")
            return
        self.db.update_block(
            block.id,
            href=ev.href,
            etag=ev.etag,
            start=interval.start,
            end=interval.end,
            written_start=interval.start,
            written_end=interval.end,
            chunk_index=index,
            content_hash=draft.content_hash,
        )

    def _delete_event(
        self, block: BlockRow, report: CycleReport, *, reason: str, status: str = BlockStatus.REMOVED
    ) -> None:
        report.actions.append(
            Action("delete", block.task_id, "", block.start, block.end, block.uid, reason)
        )
        if block.href:
            try:
                self.calendar.delete_event(block.href, None)
            except GatewayError as exc:
                report.errors.append(f"delete failed for {block.uid}: {exc}")
                return
        self.db.update_block(block.id, status=status)

    # ------------------------------------------------------------------ step 6
    def _write_back(self, now: datetime, report: CycleReport, dry: bool) -> None:
        cfg = self.settings.todoist
        if cfg.write_back is not WriteBackMode.LABEL or dry:
            return
        label = cfg.scheduled_label
        scheduled = {b.task_id for b in self.db.active_blocks() if b.end > now}
        for task in self.db.all_tasks(open_only=True):
            has = label in task.labels
            want = task.id in scheduled
            if has == want:
                continue
            labels = [l for l in task.labels if l != label] + ([label] if want else [])
            try:
                self.todoist.set_labels(task.id, labels)
                task.labels = labels
                self.db.upsert_tasks([task])
            except GatewayError as exc:
                report.errors.append(f"label write-back failed for {task.id}: {exc}")

    # ------------------------------------------------------------------ views
    def _plan_row(
        self, task: TodoistTask, item: object, index: int, count: int, late: str | None
    ) -> dict:
        if isinstance(item, BlockRow):
            interval, status = item.interval, item.status
            if status == BlockStatus.PLANNED:
                status = "ongoing"
        else:
            interval = item.interval  # type: ignore[attr-defined]
            status = "kept" if item.reused_block_id else "planned"  # type: ignore[attr-defined]
        return {
            "task_id": task.id,
            "title": task.content,
            "chunk": f"{index + 1}/{count}",
            "start": interval.start.astimezone(self.tz).isoformat(),
            "end": interval.end.astimezone(self.tz).isoformat(),
            "minutes": interval.minutes,
            "status": str(status),
            "priority": task.priority,
            "deadline": task.deadline.isoformat() if task.deadline else None,
            "late": late,
            "link": self._link_notes.get(task.id),
        }
