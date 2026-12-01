"""Configuration model.

Configuration is loaded from a YAML file (default ``/config/config.yaml`` or the path in
``AUTOSCHEDULER_CONFIG``). Secrets may be supplied via environment variables, which always
override YAML values:

* ``TODOIST_API_TOKEN``
* ``ICLOUD_USERNAME`` / ``ICLOUD_APP_PASSWORD``
* ``AUTOSCHEDULER_API_KEY``
"""

from __future__ import annotations

import os
import re
from datetime import time
from enum import StrEnum
from pathlib import Path
from typing import Annotated
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TimeRange(_Model):
    """A local wall-clock range within a day, e.g. 09:00-12:00."""

    start: time
    end: time

    @model_validator(mode="after")
    def _check_order(self) -> TimeRange:
        if self.end <= self.start:
            raise ValueError(f"time range end {self.end} must be after start {self.start}")
        return self

    @classmethod
    def parse(cls, value: str | dict | TimeRange) -> TimeRange:
        if isinstance(value, TimeRange):
            return value
        if isinstance(value, dict):
            return cls.model_validate(value)
        start, end = (part.strip() for part in value.split("-", 1))
        return cls(start=time.fromisoformat(start), end=time.fromisoformat(end))


def _parse_ranges(value: object) -> list[TimeRange]:
    if value is None:
        return []
    if isinstance(value, (str, dict, TimeRange)):
        value = [value]
    return [TimeRange.parse(v) for v in value]  # type: ignore[union-attr]


class BreakRule(_Model):
    """A recurring break, e.g. lunch. Applies to the given weekdays (default: all)."""

    start: time
    end: time
    days: list[str] = Field(default_factory=lambda: list(WEEKDAYS))

    @field_validator("days")
    @classmethod
    def _check_days(cls, days: list[str]) -> list[str]:
        days = [d.lower()[:3] for d in days]
        for d in days:
            if d not in WEEKDAYS:
                raise ValueError(f"unknown weekday {d!r}")
        return days


class DueDateMode(StrEnum):
    """How the Todoist *due* date is interpreted. The Todoist *deadline* is always a hard limit."""

    SOFT_DEADLINE = "soft_deadline"  # finish by the due date if possible (urgency signal)
    START_DATE = "start_date"  # do not schedule before the due date ("do date")
    # Plan on the due date; earlier if that day is full, later only if nothing earlier fits.
    TARGET_DATE = "target_date"
    IGNORE = "ignore"  # due date is not used for scheduling


class ManualMovePolicy(StrEnum):
    LOCK = "lock"  # a block moved by the user is pinned at its new time
    IGNORE = "ignore"  # the scheduler may move it again


class DeletedEventPolicy(StrEnum):
    RESCHEDULE = "reschedule"  # recreate the block at the next free slot
    SKIP_DAY = "skip_day"  # do not reschedule the task on that same day
    UNSCHEDULE = "unschedule"  # stop auto-scheduling the task until it changes in Todoist


class WriteBackMode(StrEnum):
    NONE = "none"  # never modify Todoist tasks
    LABEL = "label"  # add/remove a label (e.g. "scheduled") on tasks that have a block


class TodoistConfig(_Model):
    api_token: str = Field(default="", repr=False)
    client_id: str = ""
    client_secret: str = Field(default="", repr=False)
    webhook_debounce_seconds: float = Field(5, ge=0, allow_inf_nan=False)
    base_url: str = "https://api.todoist.com/api/v1"
    # Task selection (all applied locally after sync):
    include_projects: list[str] = Field(default_factory=list)  # project names; empty = all
    exclude_projects: list[str] = Field(default_factory=list)
    require_labels: list[str] = Field(default_factory=list)  # task must have one of these
    exclude_labels: list[str] = Field(default_factory=lambda: ["no-autoschedule"])
    include_undated: bool = False  # schedule tasks without due date / deadline
    # Skip tasks whose due date (or deadline, whichever is earlier) is more than this many days
    # ahead; they become eligible once they move into the window. None = no limit.
    max_days_until_due: int | None = Field(14, ge=0)
    include_subtasks: bool = True
    only_assigned_to_me: bool = True
    write_back: WriteBackMode = WriteBackMode.NONE
    scheduled_label: str = "scheduled"
    full_sync_interval_hours: int = 24  # periodic full resync as safety net
    request_timeout_seconds: float = 20.0

    @property
    def webhooks_enabled(self) -> bool:
        return bool(self.client_id and self.client_secret)


def _check_patterns(patterns: list[str]) -> list[str]:
    for pattern in patterns:
        try:
            re.compile(pattern)
        except re.error as exc:
            raise ValueError(f"invalid title pattern {pattern!r}: {exc}") from None
    return patterns


class IcsFeed(_Model):
    """A read-only calendar subscription (webcal/ICS URL) whose events block time."""

    name: str
    url: str  # https:// or webcal://; often contains a secret token – never logged
    refresh_minutes: int = Field(30, ge=1)

    @field_validator("url")
    @classmethod
    def _normalise_url(cls, value: str) -> str:
        value = value.strip()
        if value.lower().startswith("webcal://"):
            value = "https://" + value[len("webcal://") :]
        if not value.lower().startswith(("https://", "http://")):
            raise ValueError("ICS feed url must start with https://, http:// or webcal://")
        return value


class EventFilter(_Model):
    """Per-calendar rules for events that should not block time."""

    ignore_titles: list[str] = Field(default_factory=list)  # case-insensitive regexes
    ignore_longer_than_hours: float | None = Field(None, gt=0)

    @field_validator("ignore_titles")
    @classmethod
    def _valid_patterns(cls, value: list[str]) -> list[str]:
        return _check_patterns(value)


class CalendarConfig(_Model):
    url: str = "https://caldav.icloud.com"
    username: str = ""
    password: str = Field(default="", repr=False)  # app-specific password
    # Calendars whose events block time. Empty = all calendars except the target calendar.
    busy_calendars: list[str] = Field(default_factory=list)
    ignore_calendars: list[str] = Field(default_factory=list)
    target_calendar: str = "Todoist Schedule"
    create_target_calendar: bool = True
    event_title_prefix: str = ""
    all_day_events_block: bool = False  # all-day events block the whole working day
    transparent_events_block: bool = False  # events marked "free" (TRANSP:TRANSPARENT)
    tentative_events_block: bool = True
    # Subscriptions that are not visible via iCloud CalDAV (uni, Google/Outlook ICS links …).
    ics_feeds: list[IcsFeed] = Field(default_factory=list)
    # Events whose title matches one of these case-insensitive regexes never block time.
    ignore_event_titles: list[str] = Field(default_factory=list)
    # Timed events longer than this never block time (e.g. "lab open 08:00–21:00").
    ignore_events_longer_than_hours: float | None = Field(None, gt=0)
    # Per-calendar (or per-feed, by name) rules; titles add to the global list, the hour
    # limit replaces the global one.
    calendar_rules: dict[str, EventFilter] = Field(default_factory=dict)

    @field_validator("ignore_event_titles")
    @classmethod
    def _valid_patterns(cls, value: list[str]) -> list[str]:
        return _check_patterns(value)

    @model_validator(mode="after")
    def _unique_feed_names(self) -> CalendarConfig:
        names = [feed.name for feed in self.ics_feeds]
        if len(names) != len(set(names)):
            raise ValueError("ics_feeds names must be unique")
        return self
    request_timeout_seconds: float = 30.0


class SchedulingConfig(_Model):
    horizon_days: int = Field(14, ge=1, le=90)
    working_hours: dict[str, list[TimeRange]] = Field(
        default_factory=lambda: {
            d: [TimeRange(start=time(9), end=time(17))] for d in WEEKDAYS[:5]
        }
    )
    breaks: list[BreakRule] = Field(
        default_factory=lambda: [BreakRule(start=time(12), end=time(13))]
    )
    buffer_before_events_minutes: int = Field(5, ge=0)
    buffer_after_events_minutes: int = Field(5, ge=0)
    gap_between_tasks_minutes: int = Field(5, ge=0)
    daily_capacity_minutes: int = Field(360, ge=0)  # max minutes of task blocks per day
    weekday_capacity_minutes: dict[str, int] = Field(default_factory=dict)  # per-day override
    min_block_minutes: int = Field(15, ge=5)
    max_block_minutes: int = Field(120, ge=5)
    allow_splitting: bool = True
    default_duration_minutes: int = Field(30, ge=5)
    label_durations: dict[str, int] = Field(default_factory=dict)  # label -> minutes
    granularity_minutes: int = Field(5, ge=1, le=60)  # start times are rounded up to this
    lead_time_minutes: int = Field(10, ge=0)  # never schedule sooner than now + lead
    due_date_mode: DueDateMode = DueDateMode.SOFT_DEADLINE
    mark_late_blocks: bool = True  # prefix calendar titles when a task slips past its due date
    respect_due_times: bool = True  # tasks with a due *time* are placed exactly at that time
    manual_move_policy: ManualMovePolicy = ManualMovePolicy.LOCK
    deleted_event_policy: DeletedEventPolicy = DeletedEventPolicy.SKIP_DAY
    keep_past_blocks: bool = True  # leave past/missed blocks in the calendar as history
    missed_block_marker: str = "✗ "  # title prefix for kept missed blocks
    # A block that ended less than this long ago still counts as "work done" while the user
    # catches up on ticking off the task; only afterwards is it treated as missed.
    missed_block_credit: float = Field(0.5, ge=0, le=1)
    max_missed_credit_fraction: float = Field(0.5, ge=0, le=1)
    missed_grace_minutes: int = Field(60, ge=0)
    stable_replanning: bool = True  # keep existing valid blocks instead of reshuffling
    # Time preferences (PlannableTask.hour_preference): how many minutes of delay a fully
    # preferred hour is worth compared with a neutral one, and how many local days a task may
    # be shifted beyond its earliest feasible day to reach a preferred hour.
    preference_strength_minutes: int = Field(180, ge=0)
    preference_max_shift_days: int = Field(1, ge=0, le=7)
    # How many minutes of free working time a task may skip to get one block instead of being
    # split into pieces (e.g. a 15-minute fragment now plus the rest later). Charged for every extra
    # piece a split leads to. 0 = fill gaps greedily.
    split_penalty_minutes: int = Field(120, ge=0)
    priority_weights: dict[int, float] = Field(
        default_factory=lambda: {4: 40.0, 3: 25.0, 2: 10.0, 1: 0.0}
    )

    @field_validator("working_hours", mode="before")
    @classmethod
    def _parse_working_hours(cls, value: object) -> dict[str, list[TimeRange]]:
        if not isinstance(value, dict):
            raise ValueError("working_hours must be a mapping of weekday -> ranges")
        out: dict[str, list[TimeRange]] = {}
        for day, ranges in value.items():
            key = str(day).lower()[:3]
            if key not in WEEKDAYS:
                raise ValueError(f"unknown weekday {day!r}")
            out[key] = _parse_ranges(ranges)
        return out

    @field_validator("breaks", mode="before")
    @classmethod
    def _parse_breaks(cls, value: object) -> list[object]:
        if value is None:
            return []
        out = []
        for item in value:  # type: ignore[union-attr]
            if isinstance(item, str):
                rng = TimeRange.parse(item)
                out.append({"start": rng.start, "end": rng.end})
            else:
                out.append(item)
        return out

    @model_validator(mode="after")
    def _check_blocks(self) -> SchedulingConfig:
        if self.max_block_minutes < self.min_block_minutes:
            raise ValueError("max_block_minutes must be >= min_block_minutes")
        return self

    def capacity_for(self, weekday: str) -> int:
        return self.weekday_capacity_minutes.get(weekday, self.daily_capacity_minutes)


class LearningConfig(_Model):
    """Learning from behaviour: duration corrections and preferred times."""

    enabled: bool = True
    # Explicit preferred local times, keyed by "category:<name>", "project:<name>",
    # "label:<name>" or a bare category name, e.g. {"focus": ["08:00-12:00"]}.
    preferred_times: dict[str, list[TimeRange]] = Field(default_factory=dict)
    learn_durations: bool = True
    learn_times: bool = True
    # Estimate sources whose minutes are corrected by learned factors. Explicit Todoist
    # durations ("todoist") and title hints ("title") are never adjusted unless listed.
    adjust_sources: list[str] = Field(default_factory=lambda: ["ai", "default", "label"])
    min_samples: int = Field(3, ge=1)  # observations needed before a key is used
    max_duration_factor: float = Field(2.0, ge=1.0, le=5.0)  # factors are clamped to [1/x, x]
    half_life_days: int = Field(60, ge=1)  # older observations count less
    lookback_days: int = Field(180, ge=1)  # observations older than this are ignored

    @field_validator("preferred_times", mode="before")
    @classmethod
    def _parse_preferred(cls, value: object) -> dict[str, list[TimeRange]]:
        if not isinstance(value, dict):
            raise ValueError("preferred_times must map a key to time ranges")
        return {str(k): _parse_ranges(v) for k, v in value.items()}


class SyncConfig(_Model):
    interval_minutes: int = Field(5, ge=1)
    dry_run: bool = False  # compute and log the plan, but never write to calendar/Todoist
    lookback_days: int = Field(7, ge=0)  # how far back managed events are inspected


class ServerConfig(_Model):
    public_url: str | None = None
    enabled: bool = True
    host: str = "0.0.0.0"
    port: int = 8080
    api_key: str = Field(default="", repr=False)  # required for mutating endpoints when set


class AIProvider(StrEnum):
    # Claude Code CLI in print mode. Authenticates with CLAUDE_CODE_OAUTH_TOKEN (a Claude
    # Pro/Max subscription token from `claude setup-token`) or ANTHROPIC_API_KEY.
    CLAUDE_CODE = "claude_code"


class AIConfig(_Model):
    """AI duration estimation and task categorisation (more features to come)."""

    enabled: bool = False
    provider: AIProvider = AIProvider.CLAUDE_CODE
    model: str = "haiku"  # Claude Code model alias or full model name
    effort: str | None = "low"  # low | medium | high … ; None = model default
    # Optional Anthropic API key; otherwise CLAUDE_CODE_OAUTH_TOKEN / ANTHROPIC_API_KEY env.
    api_key: str = Field(default="", repr=False)
    binary: str = "claude"
    timeout_seconds: int = Field(120, ge=10)
    batch_size: int = Field(25, ge=1, le=100)  # tasks per model call
    max_tasks_per_cycle: int = Field(50, ge=1)  # bounds work (and usage) per cycle
    send_descriptions: bool = True  # include task descriptions (first 500 chars) in prompts
    # Optional background that improves estimates, e.g. "Student, slow reader, owns a car".
    user_context: str = ""
    # Abbreviations and terms used in task and event titles, e.g. {"UE": "Übung (exercise class)"}.
    glossary: dict[str, str] = Field(default_factory=dict)
    prepare_notes: bool = True
    prepare_min_minutes: int = Field(60, ge=1)
    prepare_horizon_hours: int = Field(48, ge=1)
    prepare_model: str | None = None
    max_preparations_per_cycle: int = Field(10, ge=1)
    # Link tasks to the calendar events they belong to ("Flight prep" -> before the flight,
    # "Expense report" -> after the trip). Sends event titles and times (never descriptions,
    # locations or attendees) of the scheduling horizon to the model.
    link_events: bool = True
    link_min_confidence: float = Field(0.7, ge=0, le=1)
    link_max_events: int = Field(150, ge=1)  # nearest events sent per call


class Settings(_Model):
    timezone: str = "Europe/Vienna"
    database_path: Path = Path("/data/autoscheduler.db")
    log_level: str = "INFO"
    todoist: TodoistConfig = Field(default_factory=TodoistConfig)
    calendar: CalendarConfig = Field(default_factory=CalendarConfig)
    scheduling: SchedulingConfig = Field(default_factory=SchedulingConfig)
    sync: SyncConfig = Field(default_factory=SyncConfig)
    server: ServerConfig = Field(default_factory=ServerConfig)
    ai: AIConfig = Field(default_factory=AIConfig)
    learning: LearningConfig = Field(default_factory=LearningConfig)

    @field_validator("timezone")
    @classmethod
    def _check_tz(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown timezone {value!r}") from exc
        return value

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    def validate_credentials(self) -> list[str]:
        """Return a list of human-readable problems with required credentials."""
        problems = []
        if not self.todoist.api_token:
            problems.append("todoist.api_token / TODOIST_API_TOKEN is not set")
        if not self.calendar.username:
            problems.append("calendar.username / ICLOUD_USERNAME is not set")
        if not self.calendar.password:
            problems.append("calendar.password / ICLOUD_APP_PASSWORD is not set")
        return problems


ENV_OVERRIDES: dict[str, tuple[str, ...]] = {
    "TODOIST_CLIENT_ID": ("todoist", "client_id"),
    "TODOIST_CLIENT_SECRET": ("todoist", "client_secret"),
    "AUTOSCHEDULER_PUBLIC_URL": ("server", "public_url"),
    "TODOIST_API_TOKEN": ("todoist", "api_token"),
    "ICLOUD_USERNAME": ("calendar", "username"),
    "ICLOUD_APP_PASSWORD": ("calendar", "password"),
    "CALDAV_URL": ("calendar", "url"),
    "AUTOSCHEDULER_API_KEY": ("server", "api_key"),
    "AUTOSCHEDULER_DB": ("database_path",),
    "AUTOSCHEDULER_TIMEZONE": ("timezone",),
    "AUTOSCHEDULER_DRY_RUN": ("sync", "dry_run"),
    "AUTOSCHEDULER_LOG_LEVEL": ("log_level",),
    "AUTOSCHEDULER_AI_ENABLED": ("ai", "enabled"),
}

DEFAULT_CONFIG_PATH = Path("/config/config.yaml")


def load_settings(
    path: str | Path | None = None, env: Annotated[dict[str, str] | None, "env"] = None
) -> Settings:
    env = dict(os.environ if env is None else env)
    path = Path(path or env.get("AUTOSCHEDULER_CONFIG") or DEFAULT_CONFIG_PATH)
    data: dict = {}
    if path.exists():
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    for var, keys in ENV_OVERRIDES.items():
        if env.get(var):
            node = data
            for key in keys[:-1]:
                node = node.setdefault(key, {})
            node[keys[-1]] = env[var]
    if host := env.get("AUTOSCHEDULER_HOST"):
        server = data.setdefault("server", {})
        if not server.get("public_url"):
            server["public_url"] = f"https://{host}"
    return Settings.model_validate(data)
