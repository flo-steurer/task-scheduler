"""AI duration estimates and task categories.

Once per cycle, ``AIEstimateService.refresh`` sends every eligible task that has no cached
estimate for its current content (title, description, project, labels) to the model, in batches,
and stores the results in the ``ai_estimates`` table. ``AIDurationEstimator`` then serves the
cached minutes inside the normal estimator chain – after explicit Todoist durations, title hints
and label durations, before the default. Nothing is called again until a task's content changes.

Failures never break scheduling: the task falls back to the default duration, a warning is
reported, and further calls back off exponentially (5 min … 2 h).
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from ..config import AIConfig
from ..db import Database
from ..domain import TodoistTask
from ..estimation import Estimate
from .claude_code import LLMError, StructuredLLM

log = logging.getLogger(__name__)

CATEGORIES: dict[str, str] = {
    "focus": "deep work needing concentration: studying, exercises, writing, programming, design",
    "admin": "paperwork, planning, bookkeeping, forms, organising, email triage",
    "communication": "calls, messages, arranging or preparing to talk to someone",
    "errand": "needs going somewhere: shopping, appointments, post office, pick-ups",
    "chore": "household or routine physical tasks at home",
    "quick": "trivial, a few minutes at most: take medication, send one link, check something",
}

SYSTEM_PROMPT = f"""You estimate tasks from one person's to-do list for an automatic calendar \
planner that reserves time for each task.

For every task in the input, return:
- minutes: realistic working time for this person to do the task as written, including short \
setup. For open-ended tasks such as "study X" or "practice Y", estimate one sensible session. \
Use multiples of 5, between 5 and 480.
- category: exactly one of {", ".join(CATEGORIES)}:
{chr(10).join(f"  - {name}: {desc}" for name, desc in CATEGORIES.items())}
- confidence: 0 to 1, how sure you are about the minutes.

Titles can be in any language. Use description, project and labels as context; \
"glossary" explains abbreviations the person uses. Return exactly \
one entry per input task, with the same id."""

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "estimates": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "minutes": {"type": "integer"},
                    "category": {"type": "string", "enum": list(CATEGORIES)},
                    "confidence": {"type": "number"},
                },
                "required": ["id", "minutes", "category", "confidence"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["estimates"],
    "additionalProperties": False,
}

KV_BACKOFF_UNTIL = "ai.backoff_until"
KV_FAILURES = "ai.consecutive_failures"
MAX_BACKOFF = timedelta(hours=2)
DESCRIPTION_CHARS = 500


def context_fields(cfg: AIConfig) -> dict[str, Any]:
    """Background sent with every model call: ``about_the_user`` and ``glossary``."""
    fields: dict[str, Any] = {}
    if context := cfg.user_context.strip():
        fields["about_the_user"] = context
    glossary = {k.strip(): v.strip() for k, v in cfg.glossary.items() if k.strip() and v.strip()}
    if glossary:
        fields["glossary"] = glossary
    return fields


def ai_input_hash(task: TodoistTask, send_descriptions: bool = True) -> str:
    """Hash of everything the model sees; a change triggers a new estimate."""
    payload = {
        "title": task.content.strip(),
        "description": task.description.strip()[:DESCRIPTION_CHARS] if send_descriptions else "",
        "project": task.project_id,
        "labels": sorted(task.labels),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:16]


@dataclass(frozen=True, slots=True)
class AIEstimate:
    minutes: int
    category: str
    confidence: float


def _clamp_minutes(value: Any) -> int | None:
    try:
        minutes = int(value)
    except (TypeError, ValueError):
        return None
    if minutes <= 0:
        return None
    return max(5, min(480, int(round(minutes / 5)) * 5))


class AIEstimateService:
    def __init__(
        self,
        db: Database,
        llm: StructuredLLM,
        cfg: AIConfig,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.db = db
        self.llm = llm
        self.cfg = cfg
        self.clock = clock
        self._cache: dict[str, tuple[str, AIEstimate]] = {}
        self._load()

    def _load(self) -> None:
        self._cache = {
            row.task_id: (row.input_hash, AIEstimate(row.minutes, row.category, row.confidence))
            for row in self.db.ai_estimates().values()
        }

    def cached(self, task: TodoistTask) -> AIEstimate | None:
        entry = self._cache.get(task.id)
        if entry and entry[0] == ai_input_hash(task, self.cfg.send_descriptions):
            return entry[1]
        return None

    def _backoff_until(self) -> datetime | None:
        raw = self.db.get_kv(KV_BACKOFF_UNTIL)
        return datetime.fromisoformat(raw) if raw else None

    def _record_failure(self) -> timedelta:
        failures = int(self.db.get_kv(KV_FAILURES, "0") or 0) + 1
        delay = min(timedelta(minutes=5) * 2 ** (failures - 1), MAX_BACKOFF)
        self.db.set_kv(KV_FAILURES, str(failures))
        self.db.set_kv(KV_BACKOFF_UNTIL, (self.clock() + delay).isoformat())
        return delay

    def _record_success(self) -> None:
        self.db.set_kv(KV_FAILURES, "0")
        self.db.set_kv(KV_BACKOFF_UNTIL, "")

    def _payload(self, tasks: Sequence[TodoistTask], projects: dict[str, str]) -> str:
        items = []
        for task in tasks:
            item: dict[str, Any] = {"id": task.id, "title": task.content.strip()}
            if self.cfg.send_descriptions and task.description.strip():
                item["description"] = task.description.strip()[:DESCRIPTION_CHARS]
            if project := projects.get(task.project_id or ""):
                item["project"] = project
            if task.labels:
                item["labels"] = list(task.labels)
            items.append(item)
        payload: dict[str, Any] = {"tasks": items, **context_fields(self.cfg)}
        return json.dumps(payload, ensure_ascii=False)

    def refresh(self, tasks: Sequence[TodoistTask], projects: dict[str, str]) -> list[str]:
        """Estimate tasks without a current cached estimate. Returns warnings."""
        missing = [t for t in tasks if self.cached(t) is None][: self.cfg.max_tasks_per_cycle]
        if not missing:
            return []
        until = self._backoff_until()
        if until and self.clock() < until:
            return []  # still backing off; the previous failure was already reported

        estimated = 0
        for start in range(0, len(missing), self.cfg.batch_size):
            batch = missing[start : start + self.cfg.batch_size]
            try:
                output = self.llm.complete(SYSTEM_PROMPT, self._payload(batch, projects), SCHEMA)
            except LLMError as exc:
                delay = self._record_failure()
                minutes = int(delay.total_seconds() // 60)
                return [f"AI estimation failed: {exc} (next attempt in {minutes} min)"]
            by_id = {t.id: t for t in batch}
            for entry in output.get("estimates", []):
                task = by_id.get(str(entry.get("id")))
                minutes = _clamp_minutes(entry.get("minutes"))
                category = entry.get("category")
                if task is None or minutes is None or category not in CATEGORIES:
                    continue
                confidence = max(0.0, min(1.0, float(entry.get("confidence") or 0.5)))
                input_hash = ai_input_hash(task, self.cfg.send_descriptions)
                self.db.save_ai_estimate(
                    task.id, input_hash, minutes, category, confidence, self.llm.name
                )
                self._cache[task.id] = (input_hash, AIEstimate(minutes, category, confidence))
                estimated += 1
        self._record_success()
        log.info("AI estimated %d of %d new or changed tasks", estimated, len(missing))
        return []


class AIDurationEstimator:
    """Serves cached AI estimates inside the estimator chain (never calls the model)."""

    def __init__(self, service: AIEstimateService) -> None:
        self.service = service

    def estimate(self, task: TodoistTask) -> Estimate | None:
        cached = self.service.cached(task)
        if cached is None:
            return None
        return Estimate(cached.minutes, "ai", cached.confidence, category=cached.category)
