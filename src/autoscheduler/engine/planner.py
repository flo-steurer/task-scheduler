"""Deterministic placement of tasks into working time.

New blocks can trade free working time for a better local-hour preference
within a bounded search window. Valid existing blocks retain their times.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from math import fsum
from zoneinfo import ZoneInfo

from ..config import WEEKDAYS, DueDateMode, SchedulingConfig
from ..domain import ExistingBlock, Interval, Placement, PlannableTask, PlanResult, UnscheduledTask
from .availability import _midnight, _subtract, _utc, _utc_interval, free_intervals
from .scoring import score_task

_MINUTE = timedelta(minutes=1)
_DAY = timedelta(days=1)


def _is_aligned(local: datetime, granularity: int) -> bool:
    return (
        local.second == local.microsecond == 0
        and (local.hour * 60 + local.minute) % granularity == 0
    )


def _round_up(moment: datetime, tz: ZoneInfo, granularity: int) -> datetime:
    # Advance in elapsed time so skipped wall times are ignored and repeated times
    # can be selected in chronological order.
    while not _is_aligned(local := moment.astimezone(tz), granularity):
        moment += _MINUTE - timedelta(seconds=local.second, microseconds=local.microsecond)
    return moment


def _count_minutes(used: dict[date, timedelta], block: Interval, tz: ZoneInfo) -> None:
    start = block.start
    day = start.astimezone(tz).date()
    while start < block.end:
        end = min(block.end, _midnight(day + _DAY, tz))
        used[day] = used.get(day, timedelta()) + (end - start)
        start = end
        day += _DAY


@dataclass
class _Schedule:
    cfg: SchedulingConfig
    tz: ZoneInfo
    free: list[Interval]
    used: dict[date, timedelta]

    def capacity(self, day: date) -> timedelta:
        weekday = WEEKDAYS[day.weekday()]
        return self.cfg.capacity_for(weekday) * _MINUTE - self.used.get(day, timedelta())

    def reserve(self, block: Interval) -> None:
        gap = self.cfg.gap_between_tasks_minutes * _MINUTE
        self.free = _subtract(self.free, [Interval(block.start - gap, block.end + gap)])
        _count_minutes(self.used, block, self.tz)


@dataclass(frozen=True)
class _RankedTask:
    task: PlannableTask
    score: float
    earliest: datetime
    deadline_end: datetime | None
    today: date
    latest_end: datetime | None = None
    target_day: date | None = None  # ``target_date`` mode: the day the task should be done


def _fits_split(remaining: int, cfg: SchedulingConfig) -> bool:
    """Can the minutes fit into valid blocks, regardless of slot availability?"""
    if remaining <= cfg.max_block_minutes:
        return True

    step = cfg.granularity_minutes
    minimum = cfg.min_block_minutes
    maximum = cfg.max_block_minutes
    chunk_min = minimum + (-minimum % step)
    chunk_max = maximum - maximum % step
    # Nonfinal chunks are multiples of the step, so the last chunk must have
    # the same remainder modulo the step as the total duration.
    tail_min = minimum + (remaining - minimum) % step
    tail_max = maximum - (maximum - remaining) % step
    if chunk_min > chunk_max or tail_min > tail_max:
        return False
    fewest_chunks = (remaining - tail_max + chunk_max - 1) // chunk_max
    most_chunks = (remaining - tail_min) // chunk_min
    return fewest_chunks <= most_chunks


def _block_size(remaining: int, limit: int, splittable: bool, cfg: SchedulingConfig) -> int:
    if not splittable:
        return remaining if remaining <= limit else 0
    if remaining <= min(limit, cfg.max_block_minutes):
        return remaining

    step = cfg.granularity_minutes
    # Even parts instead of full blocks plus a small rest (135 min → 70 + 65, not 120 + 15).
    parts = -(-remaining // cfg.max_block_minutes)
    even = -(-remaining // (parts * step)) * step
    largest = min(limit, cfg.max_block_minutes, even, remaining - cfg.min_block_minutes)
    size = largest - largest % step
    if size < cfg.min_block_minutes:
        return 0
    if not _fits_split(remaining, cfg):
        # The configured sizes cannot fit the full duration, but a partial plan is possible.
        return size
    for candidate in range(size, cfg.min_block_minutes - 1, -step):
        if _fits_split(remaining - candidate, cfg):
            return candidate
    return 0


def _block_at(
    start: datetime,
    end: datetime,
    ranked: _RankedTask,
    remaining: int,
    splittable: bool,
    schedule: _Schedule,
) -> Interval | None:
    """Size a block at an aligned start inside a free interval."""
    if ranked.latest_end is not None:
        end = min(end, ranked.latest_end)
        if end <= start:
            return None
    day = start.astimezone(schedule.tz).date()
    if day in ranked.task.blocked_dates:
        return None
    limit = min(end - start, schedule.capacity(day)) // _MINUTE
    size = _block_size(remaining, limit, splittable, schedule.cfg)
    return Interval(start, start + size * _MINUTE) if size else None


def _earliest_block(
    ranked: _RankedTask,
    remaining: int,
    splittable: bool,
    schedule: _Schedule,
    min_minutes: int = 0,
) -> Interval | None:
    for free in schedule.free:
        if ranked.latest_end is not None and free.start >= ranked.latest_end:
            break
        if free.end <= ranked.earliest:
            continue
        start = _round_up(
            max(free.start, ranked.earliest), schedule.tz, schedule.cfg.granularity_minutes
        )
        if start >= free.end:
            continue
        block = _block_at(start, free.end, ranked, remaining, splittable, schedule)
        if block is not None and block.minutes >= min_minutes:
            return block
    return None


def _preference_window_end(ranked: _RankedTask, day: date, schedule: _Schedule) -> datetime:
    """Cap the search by the configured local-day shift, task urgency and ``latest_end``."""
    last_day = day + timedelta(days=schedule.cfg.preference_max_shift_days)
    for limit in (ranked.task.due_date, ranked.task.deadline):
        if limit is not None and limit <= ranked.today:
            last_day = day
            break
        if limit is not None and day <= limit:
            last_day = min(last_day, limit)
    end = _midnight(last_day + _DAY, schedule.tz)
    return end if ranked.latest_end is None else min(end, ranked.latest_end)


def _preference_candidates(
    ranked: _RankedTask,
    earliest: Interval,
    remaining: int,
    splittable: bool,
    schedule: _Schedule,
) -> Iterator[tuple[Interval, float]]:
    """Yield feasible blocks and their free-time delay in chronological order."""
    tz, cfg = schedule.tz, schedule.cfg
    first_day = earliest.start.astimezone(tz).date()
    window_end = _preference_window_end(ranked, first_day, schedule)
    skipped = timedelta()
    for free in schedule.free:
        if free.end <= earliest.start:
            continue
        if free.start >= window_end:
            break
        start = max(free.start, earliest.start)
        end = min(free.end, window_end)
        candidate = _round_up(start, tz, cfg.granularity_minutes)
        while candidate < end:
            block = _block_at(candidate, end, ranked, remaining, splittable, schedule)
            if block is not None:
                day = candidate.astimezone(tz).date()
                delay = (skipped + candidate - start) / _MINUTE
                yield block, delay + 60 * (day - first_day).days
            candidate = _round_up(candidate + _MINUTE, tz, cfg.granularity_minutes)
        skipped += end - start


def _preference_cost(
    block: Interval, delay: float, preferences: tuple[float, ...], schedule: _Schedule
) -> float:
    """Weight local-hour preferences by elapsed minutes, including repeated hours."""
    weighted = []
    cursor = block.start
    while cursor < block.end:
        local = cursor.astimezone(schedule.tz)
        end = min(block.end, cursor + (60 - local.minute) * _MINUTE)
        if (end - _MINUTE).astimezone(schedule.tz).utcoffset() != local.utcoffset():
            # An offset change can occur partway through a wall-clock hour.
            end = cursor + _MINUTE
        weighted.append(preferences[local.hour] * ((end - cursor) / _MINUTE))
        cursor = end
    return delay - schedule.cfg.preference_strength_minutes * fsum(weighted) / block.minutes


def _piece_count(remaining: int, cfg: SchedulingConfig) -> int:
    """How many blocks the task needs with unlimited room (more than one above max size)."""
    pieces = 0
    while remaining > 0 and (size := _block_size(remaining, remaining, True, cfg)):
        remaining -= size
        pieces += 1
    return pieces + (remaining > 0)


def _pieces_after(
    ranked: _RankedTask, after: datetime, remaining: int, schedule: _Schedule
) -> int:
    """How many blocks it takes to fit ``remaining`` minutes into the free time after ``after``
    when filling every gap in turn (what a split leads to). Minutes that do not fit count as
    one more piece."""
    tz, cfg = schedule.tz, schedule.cfg
    gap = cfg.gap_between_tasks_minutes * _MINUTE
    pieces = 0
    for free in schedule.free:
        if remaining <= 0:
            break
        if free.end <= after:
            continue
        start = _round_up(max(free.start, after), tz, cfg.granularity_minutes)
        while remaining > 0 and start < free.end:
            block = _block_at(start, free.end, ranked, remaining, True, schedule)
            if block is None:
                break
            pieces += 1
            remaining -= block.minutes
            start = _round_up(block.end + gap, tz, cfg.granularity_minutes)
        if ranked.latest_end is not None and free.end >= ranked.latest_end:
            break
    return pieces + (remaining > 0)


def _best_block(
    ranked: _RankedTask,
    remaining: int,
    splittable: bool,
    schedule: _Schedule,
    min_minutes: int = 0,
) -> Interval | None:
    """The earliest block, unless a later one is worth the wait.

    A later block wins when its cost is lower. Cost = free working minutes skipped to reach it
    (+60 per extra day), minus the hour-preference bonus, plus ``split_penalty_minutes`` for
    every extra piece when the block is only part of what the task could use in one go: a
    short block leads to more pieces when the rest has to be squeezed into small gaps too.
    Blocks shorter than ``min_minutes`` are not considered.
    """
    cfg = schedule.cfg
    earliest = _earliest_block(ranked, remaining, splittable, schedule, min_minutes)
    if earliest is None or ranked.task.fixed_start is not None:
        return earliest
    preferences = ranked.task.hour_preference if cfg.preference_strength_minutes else None
    penalty = cfg.split_penalty_minutes if splittable else 0
    # The size the task would get with unlimited room: smaller blocks split it.
    full = _block_size(remaining, remaining, splittable, cfg) if penalty else 0
    if preferences is None and earliest.minutes >= full:
        return earliest
    needed = _piece_count(remaining, cfg) if penalty else 0
    gap = cfg.gap_between_tasks_minutes * _MINUTE

    def cost(block: Interval, delay: float, best_cost: float = float("inf")) -> float:
        value = _preference_cost(block, delay, preferences, schedule) if preferences else delay
        if block.minutes >= full:
            return value
        value += penalty
        if value >= best_cost:
            return value  # loses anyway; skip the look-ahead
        pieces = 1 + _pieces_after(ranked, block.end + gap, remaining - block.minutes, schedule)
        return value + penalty * max(0, pieces - needed - 1)

    best, best_cost = earliest, cost(earliest, 0)
    for candidate, delay in _preference_candidates(ranked, earliest, remaining, splittable, schedule):
        if preferences is None and delay >= best_cost:
            break  # without preferences, cost only grows from here
        if candidate.minutes < min_minutes:
            continue
        candidate_cost = cost(candidate, delay, best_cost)
        if candidate_cost < best_cost:
            best, best_cost = candidate, candidate_cost
    return best


def _target_windows(ranked: _RankedTask, tz: ZoneInfo) -> Iterator[_RankedTask]:
    """``ranked`` limited to its target day, then to each earlier day (latest first), then to
    everything after the target day."""
    target = ranked.target_day
    assert target is not None
    days: list[tuple[date, date | None]] = [(target, target + _DAY)]
    day = target - _DAY
    while day >= ranked.today:
        days.append((day, day + _DAY))
        day -= _DAY
    days.append((target + _DAY, None))
    for first, stop in days:
        earliest = max(ranked.earliest, _midnight(first, tz))
        ends = [end for end in (ranked.latest_end, stop and _midnight(stop, tz)) if end]
        latest = min(ends, default=None)
        if latest is None or earliest < latest:
            yield replace(ranked, earliest=earliest, latest_end=latest)


def _next_block(
    ranked: _RankedTask, remaining: int, splittable: bool, schedule: _Schedule
) -> Interval | None:
    """The next block for ``ranked`` (see ``_best_block``).

    With a target day (``due_date_mode: target_date``) the target day is tried first, then
    earlier days (closest first), then later days – first for a block that does not split the
    task, then for any block.
    """
    if ranked.target_day is None or ranked.task.fixed_start is not None:
        return _best_block(ranked, remaining, splittable, schedule)
    windows = list(_target_windows(ranked, schedule.tz))
    full = _block_size(remaining, remaining, splittable, schedule.cfg)
    for min_minutes in (full, 0):
        for window in windows:
            block = _best_block(window, remaining, splittable, schedule, min_minutes)
            if block is not None:
                return block
    return None


def _reuse_blocks(
    ranked: _RankedTask,
    existing: Sequence[ExistingBlock],
    schedule: _Schedule,
    placements: list[Placement],
) -> None:
    task, cfg, tz = ranked.task, schedule.cfg, schedule.tz
    remaining = task.duration_minutes
    splittable = cfg.allow_splitting and task.splittable
    for block in existing:
        interval = _utc_interval(block.interval)
        local_start = interval.start.astimezone(tz)
        day = local_start.date()
        size = interval.minutes
        if (
            size <= 0
            # A block smaller than what the task can use in one go would leave a fragment
            # (e.g. after the remaining time grew); plan the task afresh instead.
            or (splittable and size < _block_size(remaining, remaining, True, cfg))
            or interval.duration != size * _MINUTE
            or size > remaining
            or (not splittable and size != remaining)
            or (splittable and not min(cfg.min_block_minutes, remaining) <= size <= cfg.max_block_minutes)
            or 0 < remaining - size < cfg.min_block_minutes
            or (splittable and _fits_split(remaining, cfg) and not _fits_split(remaining - size, cfg))
            or interval.start < ranked.earliest
            or not _is_aligned(local_start, cfg.granularity_minutes)
            or day in task.blocked_dates
            or interval.duration > schedule.capacity(day)
            or (ranked.deadline_end is not None and interval.end > ranked.deadline_end)
            or (ranked.latest_end is not None and interval.end > ranked.latest_end)
            # Off the target day (e.g. moved earlier while that day was full): plan it afresh,
            # so it returns to the target day once there is room.
            or (ranked.target_day is not None and day != ranked.target_day)
            or not any(free.start <= interval.start and interval.end <= free.end for free in schedule.free)
        ):
            continue
        schedule.reserve(interval)
        placements.append(Placement(task.task_id, 0, interval, reused_block_id=block.block_id))
        remaining -= size
        if remaining == 0:
            break


def _target_day(
    task: PlannableTask, cfg: SchedulingConfig, tz: ZoneInfo, today: date
) -> date | None:
    """``target_date`` mode: the due date, or an earlier deadline or linked event; overdue
    tasks target today."""
    if cfg.due_date_mode is not DueDateMode.TARGET_DATE or task.due_date is None:
        return None
    days = [task.due_date]
    if task.deadline is not None:
        days.append(task.deadline)
    if task.latest_end is not None:
        days.append(_utc(task.latest_end).astimezone(tz).date())
    return max(today, min(days))


def _deadline_end(task: PlannableTask, tz: ZoneInfo) -> datetime | None:
    """The earlier of the end of the deadline day and ``latest_end``."""
    ends = [_utc(task.latest_end)] if task.latest_end else []
    if task.deadline:
        ends.append(_midnight(task.deadline + _DAY, tz))
    return min(ends, default=None)


def _missed_deadline(ranked: _RankedTask, placements: Sequence[Placement]) -> bool:
    deadline_end = ranked.deadline_end
    return deadline_end is not None and (
        sum(p.interval.minutes for p in placements) < ranked.task.duration_minutes
        or any(p.interval.end > deadline_end for p in placements)
    )


def _plan_tasks(
    tasks: Sequence[_RankedTask],
    initial: _Schedule,
    existing: dict[str, list[ExistingBlock]],
    reuse_disabled: set[str],
) -> tuple[dict[str, list[Placement]], set[str]]:
    schedule = _Schedule(initial.cfg, initial.tz, initial.free, initial.used.copy())
    placements: dict[str, list[Placement]] = {entry.task.task_id: [] for entry in tasks}
    for entry in tasks:
        task_id = entry.task.task_id
        if task_id in existing and task_id not in reuse_disabled:
            _reuse_blocks(entry, existing[task_id], schedule, placements[task_id])

    misses = set()
    for entry in tasks:
        task = entry.task
        chunks = placements[task.task_id]
        remaining = task.duration_minutes - sum(chunk.interval.minutes for chunk in chunks)
        splittable = schedule.cfg.allow_splitting and task.splittable
        while remaining > 0:
            block = _next_block(entry, remaining, splittable, schedule)
            if block is None:
                break
            schedule.reserve(block)
            chunks.append(Placement(task.task_id, 0, block))
            remaining -= block.minutes
        if _missed_deadline(entry, chunks):
            misses.add(task.task_id)
    return placements, misses


def _plan_with_repair(
    tasks: Sequence[_RankedTask],
    initial: _Schedule,
    existing: dict[str, list[ExistingBlock]],
) -> dict[str, list[Placement]]:
    scores = {entry.task.task_id: entry.score for entry in tasks}
    disabled: set[str] = set()
    placements, misses = _plan_tasks(tasks, initial, existing, disabled)
    while misses:
        reused = {
            task_id
            for task_id, chunks in placements.items()
            if any(chunk.reused_block_id is not None for chunk in chunks)
        }
        if not reused:
            break
        earlier_successes: set[str] = set()
        for task_id, score in scores.items():
            if task_id not in misses:
                earlier_successes.add(task_id)
                continue
            own = {task_id} & reused
            lower = {other for other in existing.keys() - disabled if scores.get(other, score) < score}
            options = [option for option in (own, lower, lower | own) if option & reused]
            tried: set[frozenset[str]] = set()
            for option in options:
                key = frozenset(option)
                if key in tried:
                    continue
                tried.add(key)
                candidate_disabled = disabled | option
                candidate, candidate_misses = _plan_tasks(
                    tasks, initial, existing, candidate_disabled
                )
                if task_id not in candidate_misses and earlier_successes.isdisjoint(candidate_misses):
                    disabled = candidate_disabled
                    placements, misses = candidate, candidate_misses
                    break
            else:
                continue
            # An accepted repair disables at least one active reuse. Recheck in score order.
            break
        else:
            break
    return placements


def plan(
    tasks: Sequence[PlannableTask],
    busy: Sequence[Interval],
    existing: Sequence[ExistingBlock],
    cfg: SchedulingConfig,
    tz: ZoneInfo,
    now: datetime,
    *,
    fixed: Sequence[Interval] = (),
    horizon_end: datetime | None = None,
    hints: object | None = None,
) -> PlanResult:
    """Place tasks within the local-day horizon, using existing blocks as reuse hints.

    Preference-learning hints are reserved for a future implementation.
    """
    now = _utc(now)
    today = now.astimezone(tz).date()
    start = _round_up(now + cfg.lead_time_minutes * _MINUTE, tz, cfg.granularity_minutes)
    end = (
        _midnight(today + timedelta(days=cfg.horizon_days + 1), tz)
        if horizon_end is None
        else _utc(horizon_end)
    )

    ranked = sorted(
        (
            _RankedTask(
                task,
                score_task(
                    task, today, cfg,
                    _utc(task.latest_end).astimezone(tz).date() if task.latest_end else None,
                ),
                max(start, _utc(task.earliest_start)) if task.earliest_start else start,
                _deadline_end(task, tz),
                today,
                _utc(task.latest_end) if task.latest_end else None,
                _target_day(task, cfg, tz, today),
            )
            for task in tasks
            if task.duration_minutes > 0
        ),
        key=lambda entry: (
            -entry.score,
            entry.task.deadline or date.max,
            entry.task.due_date or date.max,
            entry.task.order_hint,
            entry.task.task_id,
        ),
    )
    result = PlanResult()
    occupied = list(map(_utc_interval, fixed))
    appointments = list(map(_utc_interval, busy))
    normal = []
    pinned: dict[str, list[Placement]] = {}
    last_day = (end - _MINUTE).astimezone(tz).date()
    for entry in ranked:
        task = entry.task
        fixed_start = _utc(task.fixed_start) if task.fixed_start is not None else None
        if entry.target_day is not None and entry.target_day > last_day:
            continue  # planned once its target day is within the horizon
        if fixed_start is None or fixed_start < now:
            normal.append(entry)
            continue
        interval = Interval(fixed_start, fixed_start + task.duration_minutes * _MINUTE)
        pinned[task.task_id] = []
        if interval.end <= end:
            pinned[task.task_id].append(Placement(task.task_id, 0, interval))
            occupied.append(interval)
            if any(interval.overlaps(event) for event in appointments):
                result.warnings.append(f"Fixed start for task {task.task_id} overlaps a calendar event.")

    reusable: dict[str, list[ExistingBlock]] = defaultdict(list)
    if cfg.stable_replanning:
        for block in existing:
            if not block.locked:
                reusable[block.task_id].append(block)
        for blocks in reusable.values():
            blocks.sort(key=lambda block: (_utc_interval(block.interval), block.block_id))

    used: dict[date, timedelta] = {}
    for interval in occupied:
        _count_minutes(used, interval, tz)
    free = free_intervals(Interval(start, end), appointments, cfg, tz, fixed=occupied) if start < end else []
    placements = _plan_with_repair(normal, _Schedule(cfg, tz, free, used), reusable) | pinned
    for entry in ranked:
        task = entry.task
        if task.task_id not in placements:
            result.unscheduled.append(
                UnscheduledTask(task.task_id, "Due after the planning horizon.", 0)
            )
            continue
        chunks = placements[task.task_id]
        for index, chunk in enumerate(sorted(chunks, key=lambda p: p.interval.start)):
            chunk.chunk_index = index
            result.placements.append(chunk)
        minutes = sum(chunk.interval.minutes for chunk in chunks)
        if minutes < task.duration_minutes:
            if task.task_id in pinned:
                reason = "Fixed-start block falls outside the scheduling horizon."
            elif task.latest_end is not None:
                reason = "Not enough free time before the event it has to be done by."
            elif minutes:
                reason = "Insufficient eligible time to schedule the remaining minutes within the horizon."
            else:
                reason = "No eligible time for a task block within the horizon."
            result.unscheduled.append(UnscheduledTask(task.task_id, reason, minutes))
        if task.deadline is not None and _missed_deadline(entry, chunks):
            result.deadline_misses[task.task_id] = task.deadline
            result.warnings.append(f"Task {task.task_id} misses its deadline of {task.deadline}.")
        due_date = task.due_date
        if (
            cfg.due_date_mode is not DueDateMode.IGNORE
            and task.fixed_start is None
            and due_date is not None
            and today <= due_date < date.max
        ):
            due_end = _midnight(due_date + _DAY, tz)
            if any(chunk.interval.end > due_end for chunk in chunks):
                result.due_date_slips[task.task_id] = due_date
    result.placements.sort(key=lambda chunk: (chunk.interval.start, chunk.task_id))
    return result
