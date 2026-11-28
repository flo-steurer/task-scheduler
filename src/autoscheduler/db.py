"""SQLite persistence (SQLAlchemy 2.x).

Tables
------
* ``tasks``       – local mirror of Todoist tasks (source of truth stays Todoist)
* ``projects``    – Todoist project id -> name (for include/exclude filters)
* ``blocks``      – every calendar block the scheduler created, with what it last wrote
* ``kv``          – small key/value store (Todoist sync token, timestamps …)
* ``runs``        – history of scheduling cycles
* ``feedback``    – user behaviour signals (manual moves, deletions, completions, misses)
                    kept for future preference learning / duration estimation
* ``ai_estimates`` – cached AI duration/category per task version (one model call per change)
* ``ai_preparations`` – cached calendar preparation text per task version
* ``task_estimates`` – the estimate last used for each task (base + learned adjustment), so
                    completions can be compared with what was planned
* ``task_progress`` – the latest reported remaining minutes and when they were first seen
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    TypeDecorator,
    UniqueConstraint,
    create_engine,
    delete,
    event,
    select,
)
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker
from sqlalchemy.pool import StaticPool

from .domain import ACTIVE_BLOCK_STATUSES, BlockStatus, Interval, TodoistTask


def utcnow() -> datetime:
    return datetime.now(UTC)


class UTCDateTime(TypeDecorator):
    """Store aware datetimes as naive UTC; always return aware UTC datetimes."""

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Any) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("naive datetime passed to UTCDateTime column")
        return value.astimezone(UTC).replace(tzinfo=None)

    def process_result_value(self, value: datetime | None, dialect: Any) -> datetime | None:
        return None if value is None else value.replace(tzinfo=UTC)


class Base(DeclarativeBase):
    pass


class TaskRow(Base):
    __tablename__ = "tasks"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    data: Mapped[dict] = mapped_column(JSON)  # serialised TodoistTask
    is_open: Mapped[bool] = mapped_column(Boolean, index=True)
    # Scheduler-side state:
    suspended_hash: Mapped[str | None] = mapped_column(String, nullable=True)
    """When set, auto-scheduling is suspended until the task's content hash differs."""
    skip_dates: Mapped[list] = mapped_column(JSON, default=list)  # ISO local dates to avoid
    first_seen: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    last_synced: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)


class ProjectRow(Base):
    __tablename__ = "projects"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    name: Mapped[str] = mapped_column(String)
    is_deleted: Mapped[bool] = mapped_column(Boolean, default=False)


class BlockRow(Base):
    __tablename__ = "blocks"
    __table_args__ = (UniqueConstraint("uid", name="uq_blocks_uid"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[str] = mapped_column(String, index=True)
    chunk_index: Mapped[int] = mapped_column(Integer, default=0)
    uid: Mapped[str] = mapped_column(String)
    href: Mapped[str | None] = mapped_column(String, nullable=True)
    etag: Mapped[str | None] = mapped_column(String, nullable=True)
    start: Mapped[datetime] = mapped_column(UTCDateTime)  # current time on the server
    end: Mapped[datetime] = mapped_column(UTCDateTime)
    written_start: Mapped[datetime] = mapped_column(UTCDateTime)  # what *we* last wrote
    written_end: Mapped[datetime] = mapped_column(UTCDateTime)
    status: Mapped[str] = mapped_column(String, index=True, default=BlockStatus.PLANNED)
    content_hash: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)

    @property
    def interval(self) -> Interval:
        return Interval(self.start, self.end)

    @property
    def written_interval(self) -> Interval:
        return Interval(self.written_start, self.written_end)


class KVRow(Base):
    __tablename__ = "kv"

    key: Mapped[str] = mapped_column(String, primary_key=True)
    value: Mapped[str] = mapped_column(Text)


class AIEstimateRow(Base):
    __tablename__ = "ai_estimates"

    task_id: Mapped[str] = mapped_column(String, primary_key=True)
    input_hash: Mapped[str] = mapped_column(String)  # hash of what was sent to the model
    minutes: Mapped[int] = mapped_column(Integer)
    category: Mapped[str] = mapped_column(String)
    confidence: Mapped[float] = mapped_column(Float)
    model: Mapped[str] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class AIPreparationRow(Base):
    __tablename__ = "ai_preparations"

    task_id: Mapped[str] = mapped_column(String, primary_key=True)
    input_hash: Mapped[str] = mapped_column(String)
    text: Mapped[str] = mapped_column(Text)
    model: Mapped[str] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class AIEventLinkRow(Base):
    """The model's answer whether a task depends on a calendar event (see ai/links.py)."""

    __tablename__ = "ai_event_links"

    task_id: Mapped[str] = mapped_column(String, primary_key=True)
    task_hash: Mapped[str] = mapped_column(String)
    events_hash: Mapped[str] = mapped_column(String)
    relation: Mapped[str] = mapped_column(String)  # before | after | none
    event_uid: Mapped[str] = mapped_column(String, default="")
    event_start: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    confidence: Mapped[float] = mapped_column(Float, default=0.0)
    model: Mapped[str] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class TaskEstimateRow(Base):
    __tablename__ = "task_estimates"

    task_id: Mapped[str] = mapped_column(String, primary_key=True)
    base_minutes: Mapped[int] = mapped_column(Integer)  # before learned adjustment
    base_source: Mapped[str] = mapped_column(String)
    minutes: Mapped[int] = mapped_column(Integer)  # what was planned
    adjustment: Mapped[float | None] = mapped_column(Float, nullable=True)
    category: Mapped[str | None] = mapped_column(String, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class TaskProgressRow(Base):
    __tablename__ = "task_progress"

    task_id: Mapped[str] = mapped_column(String, primary_key=True)
    reported_minutes: Mapped[int] = mapped_column(Integer)
    reported_at: Mapped[datetime] = mapped_column(UTCDateTime)


class RunRow(Base):
    __tablename__ = "runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    started_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    status: Mapped[str] = mapped_column(String, default="running")  # running|ok|error
    trigger: Mapped[str] = mapped_column(String, default="timer")
    dry_run: Mapped[bool] = mapped_column(Boolean, default=False)
    summary: Mapped[dict] = mapped_column(JSON, default=dict)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


class FeedbackRow(Base):
    __tablename__ = "feedback"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, index=True)
    kind: Mapped[str] = mapped_column(String, index=True)  # see FeedbackKind in learning
    task_id: Mapped[str] = mapped_column(String, index=True)
    block_id: Mapped[int | None] = mapped_column(ForeignKey("blocks.id"), nullable=True)
    data: Mapped[dict] = mapped_column(JSON, default=dict)


# --------------------------------------------------------------------------------------
# Task (de)serialisation
# --------------------------------------------------------------------------------------


def _ser(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return value


def task_to_json(task: TodoistTask) -> dict:
    return {name: _ser(getattr(task, name)) for name in TodoistTask.__slots__}  # type: ignore[attr-defined]


_DATE_FIELDS = {"due_date", "deadline"}
_DATETIME_FIELDS = {"due_datetime", "added_at", "updated_at", "completed_at"}


def task_from_json(data: dict) -> TodoistTask:
    kwargs = {}
    for name in TodoistTask.__slots__:  # type: ignore[attr-defined]
        if name not in data:
            continue
        value = data[name]
        if value is not None and name in _DATE_FIELDS:
            value = date.fromisoformat(value)
        elif value is not None and name in _DATETIME_FIELDS:
            value = datetime.fromisoformat(value)
        kwargs[name] = value
    return TodoistTask(**kwargs)


# --------------------------------------------------------------------------------------
# Repository
# --------------------------------------------------------------------------------------


class Database:
    def __init__(self, path: str | Path) -> None:
        path = str(path)
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        if path == ":memory:":
            self.engine = create_engine(
                "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
            )
        else:
            self.engine = create_engine(
                f"sqlite:///{path}", connect_args={"check_same_thread": False}
            )

        @event.listens_for(self.engine, "connect")
        def _pragmas(dbapi_conn: Any, _record: Any) -> None:  # pragma: no cover - trivial
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()

        Base.metadata.create_all(self.engine)
        self._sessions = sessionmaker(self.engine, expire_on_commit=False)

    @contextmanager
    def session(self) -> Iterator[Session]:
        with self._sessions() as session:
            try:
                yield session
                session.commit()
            except BaseException:
                session.rollback()
                raise

    # ---- kv -----------------------------------------------------------------------
    def get_kv(self, key: str, default: str | None = None) -> str | None:
        with self.session() as s:
            row = s.get(KVRow, key)
            return row.value if row else default

    def set_kv(self, key: str, value: str) -> None:
        with self.session() as s:
            s.merge(KVRow(key=key, value=value))

    def delete_kv_if_value(self, key: str, value: str) -> bool:
        """Atomically remove a value if it still matches the caller's read."""
        with self.session() as s:
            return s.execute(
                delete(KVRow)
                .where(KVRow.key == key, KVRow.value == value)
                .returning(KVRow.key)
            ).scalar_one_or_none() is not None

    # ---- tasks --------------------------------------------------------------------
    def upsert_tasks(self, tasks: Iterable[TodoistTask]) -> None:
        with self.session() as s:
            for task in tasks:
                row = s.get(TaskRow, task.id)
                if row is None:
                    row = TaskRow(id=task.id, skip_dates=[])
                    s.add(row)
                row.data = task_to_json(task)
                row.is_open = task.is_open

    def get_task(self, task_id: str) -> TodoistTask | None:
        with self.session() as s:
            row = s.get(TaskRow, task_id)
            return task_from_json(row.data) if row else None

    def all_tasks(self, open_only: bool = False) -> list[TodoistTask]:
        with self.session() as s:
            stmt = select(TaskRow)
            if open_only:
                stmt = stmt.where(TaskRow.is_open.is_(True))
            return [task_from_json(r.data) for r in s.scalars(stmt)]

    def task_state(self, task_id: str) -> tuple[str | None, list[str]]:
        """Return (suspended_hash, skip_dates) for a task."""
        with self.session() as s:
            row = s.get(TaskRow, task_id)
            if row is None:
                return None, []
            return row.suspended_hash, list(row.skip_dates or [])

    def set_task_state(
        self,
        task_id: str,
        *,
        suspended_hash: str | None | type[...] = ...,
        skip_dates: list[str] | None = None,
    ) -> None:
        with self.session() as s:
            row = s.get(TaskRow, task_id)
            if row is None:
                return
            if suspended_hash is not ...:
                row.suspended_hash = suspended_hash  # type: ignore[assignment]
            if skip_dates is not None:
                row.skip_dates = sorted(set(skip_dates))

    def sync_task_progress(
        self, task_id: str, minutes: int | None, now: datetime
    ) -> datetime | None:
        """Keep the first timestamp for an unchanged remaining-time report."""
        with self.session() as s:
            row = s.get(TaskProgressRow, task_id)
            if minutes is None:
                if row is not None:
                    s.delete(row)
                return None
            if row is not None and row.reported_minutes == minutes:
                return row.reported_at

            stmt = insert(TaskProgressRow).values(
                task_id=task_id, reported_minutes=minutes, reported_at=now
            )
            return s.scalar(
                stmt.on_conflict_do_update(
                    index_elements=[TaskProgressRow.task_id],
                    set_={"reported_minutes": minutes, "reported_at": now},
                    where=TaskProgressRow.reported_minutes != minutes,
                ).returning(TaskProgressRow.reported_at)
            ) or s.scalar(
                select(TaskProgressRow.reported_at).where(TaskProgressRow.task_id == task_id)
            )

    def mark_missing_tasks_deleted(self, seen_ids: set[str]) -> list[str]:
        """After a full sync: tasks we know as open but Todoist no longer returns."""
        gone = []
        with self.session() as s:
            for row in s.scalars(select(TaskRow).where(TaskRow.is_open.is_(True))):
                if row.id not in seen_ids:
                    data = dict(row.data)
                    data["is_deleted"] = True
                    row.data = data
                    row.is_open = False
                    gone.append(row.id)
        return gone

    # ---- projects -----------------------------------------------------------------
    def upsert_projects(self, projects: Iterable[tuple[str, str, bool]]) -> None:
        with self.session() as s:
            for pid, name, deleted in projects:
                s.merge(ProjectRow(id=pid, name=name, is_deleted=deleted))

    def project_names(self) -> dict[str, str]:
        with self.session() as s:
            return {r.id: r.name for r in s.scalars(select(ProjectRow))}

    # ---- blocks -------------------------------------------------------------------
    def blocks(
        self,
        *,
        statuses: Iterable[str] | None = None,
        task_id: str | None = None,
        start_at: datetime | None = None,
    ) -> list[BlockRow]:
        with self.session() as s:
            stmt = select(BlockRow)
            if statuses is not None:
                stmt = stmt.where(BlockRow.status.in_([str(x) for x in statuses]))
            if task_id is not None:
                stmt = stmt.where(BlockRow.task_id == task_id)
            if start_at is not None:
                stmt = stmt.where(BlockRow.start >= start_at)
            return list(s.scalars(stmt.order_by(BlockRow.start)))

    def active_blocks(self) -> list[BlockRow]:
        return self.blocks(statuses=ACTIVE_BLOCK_STATUSES)

    def block_by_uid(self, uid: str) -> BlockRow | None:
        with self.session() as s:
            return s.scalars(select(BlockRow).where(BlockRow.uid == uid)).first()

    def add_block(self, block: BlockRow) -> BlockRow:
        with self.session() as s:
            s.add(block)
            s.flush()
            return block

    def update_block(self, block_id: int, **fields: Any) -> None:
        with self.session() as s:
            row = s.get(BlockRow, block_id)
            if row is None:
                raise KeyError(block_id)
            for key, value in fields.items():
                setattr(row, key, value)

    # ---- runs & feedback ------------------------------------------------------------
    def start_run(self, trigger: str, dry_run: bool) -> int:
        with self.session() as s:
            run = RunRow(trigger=trigger, dry_run=dry_run, summary={})
            s.add(run)
            s.flush()
            return run.id

    def finish_run(self, run_id: int, status: str, summary: dict, error: str | None = None) -> None:
        with self.session() as s:
            run = s.get(RunRow, run_id)
            if run is None:
                return
            run.status = status
            run.summary = json.loads(json.dumps(summary, default=str))
            run.error = error
            run.finished_at = utcnow()

    def recent_runs(self, limit: int = 20) -> list[RunRow]:
        with self.session() as s:
            return list(s.scalars(select(RunRow).order_by(RunRow.id.desc()).limit(limit)))

    def add_feedback(
        self, kind: str, task_id: str, block_id: int | None = None, **data: Any
    ) -> None:
        with self.session() as s:
            s.add(
                FeedbackRow(
                    kind=kind,
                    task_id=task_id,
                    block_id=block_id,
                    data=json.loads(json.dumps(data, default=str)),
                )
            )

    # ---- AI estimates -----------------------------------------------------------------
    def ai_estimates(self) -> dict[str, AIEstimateRow]:
        with self.session() as s:
            return {row.task_id: row for row in s.scalars(select(AIEstimateRow))}

    def save_ai_estimate(
        self, task_id: str, input_hash: str, minutes: int, category: str,
        confidence: float, model: str,
    ) -> None:
        with self.session() as s:
            s.merge(
                AIEstimateRow(
                    task_id=task_id, input_hash=input_hash, minutes=minutes,
                    category=category, confidence=confidence, model=model, created_at=utcnow(),
                )
            )

    def ai_preparations(self) -> dict[str, AIPreparationRow]:
        with self.session() as s:
            return {row.task_id: row for row in s.scalars(select(AIPreparationRow))}

    def save_ai_preparations(self, rows: Iterable[AIPreparationRow]) -> None:
        with self.session() as s:
            for row in rows:
                s.merge(row)

    def ai_event_links(self) -> dict[str, AIEventLinkRow]:
        with self.session() as s:
            return {row.task_id: row for row in s.scalars(select(AIEventLinkRow))}

    def save_ai_event_links(self, rows: Iterable[AIEventLinkRow]) -> None:
        with self.session() as s:
            for row in rows:
                s.merge(row)

    # ---- task estimates ---------------------------------------------------------------
    def task_estimates(self) -> dict[str, TaskEstimateRow]:
        with self.session() as s:
            return {row.task_id: row for row in s.scalars(select(TaskEstimateRow))}

    def save_task_estimates(self, rows: Iterable[TaskEstimateRow]) -> None:
        """Upsert, touching only rows whose values changed."""
        with self.session() as s:
            for row in rows:
                current = s.get(TaskEstimateRow, row.task_id)
                values = (row.base_minutes, row.base_source, row.minutes, row.adjustment,
                          row.category)
                if current and values == (current.base_minutes, current.base_source,
                                          current.minutes, current.adjustment, current.category):
                    continue
                row.updated_at = utcnow()
                s.merge(row)

    def feedback(self, kind: str | None = None, limit: int = 500) -> list[FeedbackRow]:
        with self.session() as s:
            stmt = select(FeedbackRow).order_by(FeedbackRow.id.desc()).limit(limit)
            if kind:
                stmt = stmt.where(FeedbackRow.kind == kind)
            return list(s.scalars(stmt))
