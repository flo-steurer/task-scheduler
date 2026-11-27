"""Turn the ``feedback`` table into learning evidence.

Duration observations
    * ``completed`` with ``observed_minutes``: the task was ticked off during or shortly after
      its blocks. Observed effort = block time worked until completion (including blocks of the
      last 72 h that were missed, which captures tasks that overran into another session).
    * ``manual_move`` where the block's length changed: the user resized the block, which says
      "this needs that long" – ratio new length / old length.

Time signals
    * ``manual_move`` (start changed): +1 for the new time, -0.5 for the old one.
    * ``completed``: +0.5 for each block worked in.
    * ``missed`` / ``user_deleted``: -0.5 for that block's time.

Each feedback row carries the task's context (AI category, project, labels) as it was when the
row was written. Older rows without it fall back to the task's current context.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime

from ..ai import FeedbackKind
from ..db import FeedbackRow
from .model import DurationObservation, TaskContext, TimeSignal

RESIZE_MIN_DELTA_MINUTES = 10
FEEDBACK_LIMIT = 5000


def context_to_data(context: TaskContext) -> dict:
    return {
        "category": context.category,
        "project": context.project,
        "labels": list(context.labels),
    }


def context_from_data(data: dict | None) -> TaskContext | None:
    if not isinstance(data, dict):
        return None
    return TaskContext(
        category=data.get("category") or None,
        project=data.get("project") or None,
        labels=tuple(sorted(str(x) for x in data.get("labels") or ())),
    )


def _dt(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else None


def _minutes(start: datetime, end: datetime) -> float:
    return (end - start).total_seconds() / 60


def extract_evidence(
    rows: Iterable[FeedbackRow],
    fallback_context: Callable[[str], TaskContext],
) -> tuple[list[DurationObservation], list[TimeSignal]]:
    observations: list[DurationObservation] = []
    signals: list[TimeSignal] = []
    for row in rows:
        data = row.data or {}
        ctx = context_from_data(data.get("context")) or fallback_context(row.task_id)
        at = row.at

        def signal(start: object, end: object, polarity: float, kind: str,
                   _row: FeedbackRow = row, _ctx: TaskContext = ctx) -> None:
            s, e = _dt(start), _dt(end)
            if s and e and e > s:
                signals.append(TimeSignal(_row.task_id, _row.at, _ctx, s, e, polarity, kind))

        if row.kind == FeedbackKind.MANUAL_MOVE:
            fs, fe = _dt(data.get("from_start")), _dt(data.get("from_end"))
            ts, te = _dt(data.get("to_start")), _dt(data.get("to_end"))
            if not (fs and fe and ts and te):
                continue
            if fs != ts:
                signal(data["to_start"], data["to_end"], 1.0, "moved_to")
                signal(data["from_start"], data["from_end"], -0.5, "moved_from")
            old_len, new_len = _minutes(fs, fe), _minutes(ts, te)
            if old_len > 0 and new_len > 0 and abs(new_len - old_len) >= RESIZE_MIN_DELTA_MINUTES:
                observations.append(
                    DurationObservation(
                        task_id=row.task_id,
                        at=at,
                        context=ctx,
                        estimate_minutes=round(old_len),
                        estimate_source=str(data.get("base_source") or "default"),
                        observed_minutes=new_len,
                        kind="resize",
                    )
                )
        elif row.kind == FeedbackKind.COMPLETED:
            for start, end in data.get("blocks") or ():
                signal(start, end, 0.5, "completed")
            observed = data.get("observed_minutes")
            base = data.get("base_minutes")
            if (
                isinstance(observed, (int, float)) and observed > 0
                and isinstance(base, int) and base > 0
            ):
                observations.append(
                    DurationObservation(
                        task_id=row.task_id,
                        at=at,
                        context=ctx,
                        estimate_minutes=base,
                        estimate_source=str(data.get("base_source") or "default"),
                        observed_minutes=float(observed),
                        kind="completion",
                    )
                )
        elif row.kind == FeedbackKind.MISSED:
            signal(data.get("start"), data.get("end"), -0.5, "missed")
        elif row.kind == FeedbackKind.USER_DELETED:
            signal(data.get("start"), data.get("end"), -0.5, "deleted")
    return observations, signals
