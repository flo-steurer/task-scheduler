# Implementation plan & architecture

## Goal

A headless, self-hosted service that continuously plans open Todoist tasks into free time in
iCloud Calendar. Day-to-day use happens entirely in Todoist and Apple Calendar: the user adds
tasks in Todoist and sees (and drags) time blocks in Calendar. A small HTTP API exists for
health checks, status, manual triggers and a plan preview.

## API research summary

### Todoist API v1 (`https://api.todoist.com/api/v1`)
* Auth: `Authorization: Bearer <token>` (personal token from Settings → Integrations → Developer).
* `POST /sync` (form-encoded) with `sync_token` (`*` = full sync) and
  `resource_types='["items","projects","user"]'`. Response contains `sync_token`, `full_sync`,
  `items`, `projects`, `user`. Incremental responses contain changed items, including
  `checked: true` (completed) and `is_deleted: true` items.
* Item fields used: `id` (string), `content`, `description`, `project_id`, `section_id`,
  `parent_id`, `labels` (names), `priority` (1–4, **4 = most urgent / p1**), `due`
  (`date` = `YYYY-MM-DD` | `YYYY-MM-DDTHH:MM:SS` floating | `…Z` with `timezone`; `string`,
  `is_recurring`, `timezone`, `lang`), `deadline` (`{date, lang}`), `duration`
  (`{amount, unit: minute|day}`), `checked`, `is_deleted`, `responsible_uid`, `child_order`,
  `added_at`, `updated_at`, `completed_at`.
* Writes via sync commands (`item_update` with `{id, labels}`), max 100 commands/request.
* Limits: 1000 partial syncs / 100 full syncs per user per 15 min; 15 s request timeout.
* Webhooks exist (`item:added|updated|completed|deleted`, `X-Todoist-Hmac-SHA256`) but require an
  OAuth app and a public HTTPS URL → **not used in the MVP**; polling incremental sync every few
  minutes is cheap and works behind NAT. (Webhook endpoint can be added later as a trigger.)

### iCloud CalDAV (`https://caldav.icloud.com`)
* Basic auth with Apple ID + **app-specific password** (2FA required, account.apple.com).
* Principal / calendar-home discovery via the `caldav` library (per-account `pNN-caldav` host).
* Quirks: UID search (`calendar-query` with UID filter) returns **412** → never look up events by
  UID; store the `href` and use time-range searches. PUT without DTEND is rejected → always send
  DTEND. `free-busy-query` unsupported → compute availability from events ourselves.
* Library: `caldav` 3.x (`get_davclient`, `principal.get_calendars()`, `calendar.search(start,
  end, event=True, expand=True)`, `calendar.add_event(ical)`, `make_calendar(name)`), `icalendar`
  7.x, `recurring-ical-events` for robust local recurrence expansion.

## Architecture

```
            ┌──────────────┐      ┌───────────────────────┐      ┌──────────────┐
 Todoist ◄──┤ todoist/     │      │ reconcile.Reconciler  │      │ calendar/    ├──► iCloud
  API v1    │ TodoistClient├─────►│  1 sync tasks         │◄────►│ CalDAVGateway│   CalDAV
            └──────────────┘      │  2 inspect blocks     │      └──────────────┘
                                  │  3 build tasks+busy   │
            ┌──────────────┐      │  4 engine.plan()      │      ┌──────────────┐
            │ estimation/  ├─────►│  5 diff & apply       │─────►│ db (SQLite)  │
            │ ai/ (future) │      │  6 feedback log       │      └──────────────┘
            └──────────────┘      └──────────▲────────────┘
                                             │
                                  service loop + FastAPI (web/)
```

Package layout (`src/autoscheduler`):

| Module | Responsibility |
|---|---|
| `config.py` | YAML + env configuration (pydantic) |
| `domain.py` | Provider-independent dataclasses (`TodoistTask`, `Interval`, `PlannableTask`, …) |
| `ports.py` | Protocols `TaskSource`, `CalendarGateway` |
| `db.py` | SQLite repository: task mirror, blocks, kv, runs, feedback |
| `todoist/` | API v1 client + mapping to `TodoistTask` |
| `calendar/` | CalDAV gateway + iCalendar (de)serialisation |
| `engine/` | Pure scheduling: availability, scoring, placement |
| `estimation/` | Duration estimation chain (explicit → label → title hint → default; AI later) |
| `ai/` | Extension points: task preparation, breakdown, preference learning |
| `reconcile.py` | One scheduling cycle (the orchestration described below) |
| `service.py` | Background loop with lock, backoff, run log |
| `web/` | FastAPI: `/healthz`, `/status`, `/plan`, `/run`, `/blocks`, `/runs` |

## Key concepts

* **Deadline vs. scheduled time.** Todoist `deadline` = hard latest date. Todoist `due` = the
  user's intended date (configurable: soft deadline / start date / ignored). The scheduled
  execution time lives *only* in the calendar block (and our DB) – the scheduler never
  overwrites due dates or deadlines. Optional write-back only toggles a label.
* **Blocks.** Each calendar event created by the scheduler is a block: `(task_id, chunk_index)`
  with a deterministic UID `as-<task_id>-<chunk>-<random>@autoscheduler` and X-properties
  `X-AUTOSCHEDULER-TASK-ID`, `X-AUTOSCHEDULER-CHUNK`, `X-AUTOSCHEDULER-HASH`. The DB stores
  `written_start/end` (what we wrote) and `start/end` (what is on the server now).
* **Manual moves.** If a block's server time differs from `written_*`, the user moved it → status
  `locked` (policy `lock`) and the scheduler never moves it again (it still counts against
  capacity and the task's remaining duration).
* **User deletion.** Block vanished from the server while we expected it → `user_deleted`.
  Policy: `reschedule` | `skip_day` (default; avoid that day) | `unschedule` (suspend the task
  until it changes in Todoist).
* **Missed blocks.** Block ended, task still open → status `missed` (kept as history), the task
  is planned again.
* **Completion/deletion in Todoist.** Future blocks are deleted; past/ongoing blocks stay as
  history (status `done`).
* **No duplicates.** Placements reuse existing blocks (update in place) before creating new
  ones; events with our X-properties that are unknown to the DB (e.g. after a DB loss) are
  adopted instead of re-created; creates are idempotent by UID.

## Scheduling cycle (`Reconciler.run_cycle`)

1. **Sync Todoist** incrementally (full sync on first run or every `full_sync_interval_hours`);
   upsert tasks/projects; on full sync mark vanished tasks deleted.
2. **Inspect managed calendar** in `[now - lookback, now + horizon]`:
   adopt unknown events with our X-props; detect moved (lock) and deleted (policy) blocks;
   blocks whose task is closed → delete future ones, mark past ones `done`;
   blocks that ended for open tasks → `missed`.
3. **Build inputs.** Busy intervals from busy calendars (+ buffers) and from locked/ongoing
   blocks; plannable tasks (filters, estimation, remaining minutes = estimate − locked/ongoing
   minutes, skip dates, suspension).
4. **Plan** with `engine.plan()` (pure function, deterministic).
5. **Apply diff**: unchanged → no-op; moved → `update_event` (ETag); new → `create_event`;
   obsolete planned future blocks → `delete_event`. Title/description changes (content hash)
   are pushed to future blocks. Dry-run mode only logs.
6. **Record** run summary + feedback events (for learning).

## Engine specification (`engine/`)

* `availability.free_intervals(window, busy, cfg, tz)`: working hours per weekday (local time,
  DST-safe) minus breaks minus busy intervals expanded by event buffers. Returns sorted,
  merged UTC intervals.
* Scoring: `priority_weights[p]` + deadline urgency (overdue ≫ today ≫ within 3 days …) +
  soft due urgency + small age bonus; ties by deadline, due, order_hint, task_id.
* Placement: tasks with `fixed_start` first (if in window and not overlapping busy), then by
  score: earliest feasible slot ≥ max(now + lead, earliest_start), respecting daily capacity,
  gap between tasks, `blocked_dates`, granularity, min/max block size and splitting.
  Stable re-planning: an existing unlocked block of the task is reused if it is still valid
  and the task does not lose its deadline by keeping it; if a high-priority task would miss its
  deadline, lower-scored reusable blocks may be displaced.
* Output: `PlanResult(placements, unscheduled(reason), warnings, deadline_misses)`.

## Future AI extension points (`ai/`, `estimation/`)

* `DurationEstimator` chain – an `LLMDurationEstimator` can be inserted before the default.
* `TaskPreparer` – generates preparation notes placed in the event description.
* `TaskBreakdown` – proposes subtasks for large tasks (would create Todoist subtasks).
* `PreferenceLearner` – consumes the `feedback` table (manual moves, deletions, misses,
  completion times) and yields `SchedulingHints` (preferred hours per label/project,
  duration correction factors) consumed by the engine scoring.

## Milestones

1. Scaffold, config, domain, DB, ports ✔
2. Todoist client, CalDAV gateway, engine (parallel) ✔
3. Reconciler + service loop + API + CLI ✔
4. Docker, README, end-to-end tests with fakes ✔
5. First live run, Traefik deployment, ICS feeds and busy-event rules ✔
6. AI duration + category estimates via Claude Code CLI (subscription token) ✔
7. Learning from behaviour: duration factors and preferred hours per category/project/label ✔
8. Todoist webhooks (OAuth connect) and partial progress (remaining-time hints, missed credit) ✔
9. AI preparation notes, mobile dashboard with cookie login ✔
10. Later: opt-in breakdown
