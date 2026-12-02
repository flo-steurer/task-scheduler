# autoscheduler

A self-hosted, headless **auto-scheduler for Todoist and Apple Calendar (iCloud)**.

It continuously plans your open Todoist tasks into free time in your iCloud calendar, much like
Motion/Reclaim/Synora, but without a separate app. You keep working in the tools you already use:

* **Todoist** – capture tasks, set priority, due date, *deadline* and duration (or a hint like `(45m)`).
* **Apple Calendar** – see your tasks as time blocks in a dedicated calendar, *Todoist Schedule*.
  Drag a block to pin it, or delete it to skip it.

```
Todoist ──(Sync API v1)──► autoscheduler ──(CalDAV)──► iCloud "Todoist Schedule" calendar
                                ▲                         │
                                └──── busy time ◄─────────┘ all your other calendars
```

## Features (MVP)

| | |
|---|---|
| Todoist API v1 | Incremental sync (`/api/v1/sync`). Picks up new, changed, completed and deleted tasks within one interval. |
| iCloud CalDAV | Reads all your calendars (recurring events expanded locally) and writes blocks to its own calendar. |
| Smart placement | Orders tasks by priority, hard deadline and soft due date, then places each one in the earliest free slot. |
| Your rules | Working hours per weekday, breaks, buffers around meetings, gaps between tasks, daily/weekday capacity, minimum/maximum block length, splitting of long tasks, lead time, granularity. |
| Re-planning | A new meeting that overlaps a block moves the block. Missed blocks are rescheduled. Replanning is stable: valid blocks are not reshuffled. |
| Manual control | A block you drag is **locked** and never moved again. A block you delete causes that task to skip that day (configurable). |
| No duplicates | Blocks are updated in place. Calendar events carry `X-AUTOSCHEDULER-*` properties, so a lost database is re-adopted instead of duplicated. |
| Deadlines ≠ scheduled time | The scheduler **never** changes a Todoist due date or deadline. Scheduled times live only in the calendar. |
| Durations | Todoist `duration`, or a title hint (`(30m)`, `[1.5h]`, `~2h`), or a per-label default, or the global default. |
| Ops | Docker image, HTTP API (`/healthz`, `/status`, `/plan`, `/preview`, `/run`, `/runs`), dry-run mode, run history in SQLite. |
| Future-ready | Extension points for AI duration estimation, task preparation, task breakdown and preference learning (see `src/autoscheduler/ai`). |

## How scheduling works

Each cycle (default: every 5 minutes):

1. **Sync Todoist** incrementally. A full resync runs once a day as a safety net.
2. **Inspect the schedule calendar.** The scheduler compares each block with the time it last
   wrote. A block at a different time was moved by you and is locked. A missing block was deleted
   by you. A block that has ended while its task is still open is marked *missed*. Blocks of
   completed or deleted tasks are removed if they are in the future, or kept as history if past.
3. **Collect busy time** from your other calendars, plus buffers, plus locked or ongoing blocks.
4. **Plan.** Fixed-time tasks come first (a due date *with a time* means "do it then"). Then tasks
   are ordered by score: priority weight + hard-deadline urgency + soft due-date urgency. Each
   task goes into the earliest slot that respects working hours, breaks, capacity and gaps. Long
   tasks are split into chunks. When it is a task's turn, its existing blocks are kept if they
   are still valid and still free. More important tasks are planned first, so an old block of
   a less important task never takes their room. It moves instead.
5. **Apply the diff** to the calendar: create, move, refresh, or delete. Blocks use the configured
   `timezone`. Existing future blocks written in UTC are refreshed in place to use that time zone.

### Due date vs. deadline

Todoist has two separate fields, and the scheduler treats them differently:

* **Deadline** (Todoist's *Deadline* field) is a hard limit. The task should be finished by the
  end of that day. If it cannot fit, it is still scheduled as early as possible and reported as
  *deadline at risk*.
* **Due date** is your intended date. How it is used depends on `due_date_mode`:
  * `soft_deadline` (default): an urgency signal. Tasks due today or overdue come first.
  * `start_date`: the task is not scheduled before its due date (a "do date"). Once that date
    has arrived, overdue tasks come before tasks due today, which come before later ones.
  * `target_date`: the task is planned **on** its due date. If that day is full, it moves to
    the closest earlier day with room; it moves past the due date only when nothing earlier
    fits. A whole block on an earlier day is preferred over splitting the task on the due
    date. Once the due date has room again (e.g. something else got done or moved), a block
    that had to move earlier goes back to the due date. An earlier deadline, or an event the
    task has to be done before, becomes the target day instead. Overdue tasks target today.
  * `ignore`: the due date is not used.
* A due date **with a time** (e.g. "Thu 15:30") is placed exactly at that time when
  `respect_due_times: true`.

When a task has a due date of today or later and any planned block runs past the end of
that local day, all of its blocks get an *After due date* note and a ⚠ in their calendar
titles. The CLI report and dashboard also flag the slip. This applies to tasks without a
fixed start in `soft_deadline`, `start_date`, and `target_date` modes. Set
`scheduling.mark_late_blocks: false` to hide the title prefix while keeping the note and
reporting.

Which tasks get scheduled at all:

* Tasks with **neither a due date nor a deadline** are skipped (`include_undated: false`).
* Tasks due **more than 14 days ahead** are skipped (`max_days_until_due: 14`). The earlier of due
  date and deadline counts, so a task due next month with a deadline on Friday is scheduled.
  Once the date moves into the window, the task is planned automatically. If you push a task's
  due date out of the window, its blocks are removed.
* Overdue tasks are always scheduled.

Neither field is ever modified by the scheduler. The time you will actually work on a task is the
calendar block.

### Controlling it from Todoist and Calendar

| You do… | Effect |
|---|---|
| Add a task in Todoist | It is scheduled within seconds with [webhooks](#instant-updates-via-todoist-webhooks), otherwise within one interval. |
| Set a duration in Todoist, or add `(45m)` to the title | That duration is used. |
| Write `rest 30m` (or `left 1h`, `noch 45 min`, `[rest 1,5 Std]`) in the title or description | Only that much is still planned, minus blocks you work from now on. Remove it to go back to the full estimate. |
| Miss a block (it ends and you don't tick off the task) | The task is rescheduled and the past block is labeled `✗ ` by default. Half of the missed time counts as done, up to half of the estimate (`missed_block_credit`). |
| Add the label `no-autoschedule` | The task is never scheduled, and its planned blocks are removed. |
| Complete or delete the task | Its future blocks disappear. Past blocks stay as history. |
| Drag a block in Calendar | The block is locked at the new time. |
| Delete a block in Calendar | Default: the task is rescheduled on another day (`deleted_event_policy`). |
| Create your own event in the *Todoist Schedule* calendar | It is treated as busy time. |

If a task is still open when `missed_grace_minutes` expires, the scheduler keeps the missed
block in Calendar by default, prefixes its title with `missed_block_marker`, and adds a note
to its description. Completing the task later leaves that marker in the history.
Set `missed_block_marker: ""` to keep missed blocks as they were, or set
`keep_past_blocks: false` to delete missed events as they are settled.

### Which calendar events block time

Every event in your iCloud calendars (except the scheduler's own calendar and
`calendar.ignore_calendars`) blocks time, plus a buffer before and after. These never block:
cancelled events, events without duration, all-day events (`all_day_events_block`), and events
shown as *free* (`transparent_events_block`).

**Subscriptions.** iCloud does not expose subscribed calendars (webcal links) to other apps.
Add the subscription URL as a feed instead. Most uni systems and Google/Outlook ("secret address
in iCal format") offer one:

```yaml
calendar:
  ics_feeds:
    - name: TU Wien
      url: webcal://…            # contains a secret token: keep config.yaml private
```

Feeds are refreshed every 30 minutes. If a refresh fails, the last copy is used and a warning is
logged.

**Events that should not block.** Timetables often contain events you don't attend, such as
"lab open 08:00–21:00", registration markers, or parallel exercise groups. Ignore them by title
(case-insensitive regex) or by length, for all calendars or per calendar:

```yaml
calendar:
  ignore_event_titles: ["^Anmeldebeginn", "Kreuzerl"]
  calendar_rules:
    TU Wien:
      ignore_titles: ["DSLab"]
      ignore_longer_than_hours: 8
```

To check the result, list the next days' events and see which ones block:

```bash
docker compose run --rm autoscheduler busy --days 7
```
```
Mon 30.11.2026
  ■ 10:00–13:00       194.143 VU Information Systems Engineering  [TU Wien]
  · 08:00–21:00       194.024 VU Verteilte Systeme  [TU Wien]   (ignored: longer than 8 h)
```

### Instant updates via Todoist webhooks

Without webhooks, Todoist is checked every `sync.interval_minutes` (default 5). With them, a
change in Todoist triggers replanning within a few seconds. Several changes in a row are batched
(`todoist.webhook_debounce_seconds`). Polling stays on as a fallback, because Todoist doesn't
guarantee delivery. Webhooks need the public HTTPS hostname from the Traefik setup.

1. Create an app in the [Todoist App Management Console](https://app.todoist.com/app/settings/integrations/app-management):
   * **OAuth redirect URL**: `https://<your host>/oauth/todoist/callback`
   * **Webhook callback URL**: `https://<your host>/webhooks/todoist`, with the `item:*`,
     `project:*`, `section:*` and `label:*` events. Then click *Activate webhook*.
2. Put the app's credentials into `.env` and restart with `docker compose up -d`:
   ```bash
   TODOIST_CLIENT_ID=...
   TODOIST_CLIENT_SECRET=...
   ```
3. Open `https://<your host>/oauth/todoist/start?key=<AUTOSCHEDULER_API_KEY>` in your browser
   and approve the app. Todoist only sends webhooks after this step, even for your own
   account. The scheduler doesn't keep the token it receives; it keeps using
   `TODOIST_API_TOKEN` to read your tasks.
4. Check it with `docker compose run --rm autoscheduler check`, which shows whether the
   connection is active. `/status` shows `webhooks_received` and `last_webhook_at`.

Requests without a valid Todoist signature are rejected. Events from other Todoist users, and
comment, reminder and filter events, are ignored.

### AI duration estimates

Most tasks have no duration in Todoist, so without help they all get
`default_duration_minutes`. With `ai.enabled`, a model estimates each task's duration and
category (focus, admin, communication, errand, chore, quick):

* Each task is estimated **once per content change** (title, description, project, labels) and
  cached in the database. Rescheduling or changing the due date doesn't trigger a new call.
* New and changed tasks are sent together in one call per cycle (up to 25 per call).
* Explicit values still win: a Todoist duration, a `(45m)` title hint, or a `label_durations`
  entry is used instead of the AI estimate.
* The calendar event shows `Estimated duration: 45 min (AI estimate) · focus`.
* If the model is unavailable, the task gets the default duration, `/status` shows a warning,
  and retries back off from 5 minutes up to 2 hours.

It runs through the **Claude Code CLI**, which is included in the Docker image, so a Claude Pro
or Max subscription works without buying API credits:

1. On a machine where Claude Code is logged in to your subscription, run `claude setup-token`
   and copy the token (valid for one year).
2. In `.env`: `CLAUDE_CODE_OAUTH_TOKEN=<token>` and `AUTOSCHEDULER_AI_ENABLED=true`.
3. `docker compose up -d`, then `docker compose run --rm autoscheduler check` estimates two
   sample tasks to confirm it works.

Usage counts against your subscription's limits. It's small, since the default model is Claude
Haiku with low effort and each task is estimated once. An Anthropic API key
(`ANTHROPIC_API_KEY`) works instead of the token.

The CLI adds about 550 MB to the image. If you don't use AI, build without it:
`docker compose build --build-arg INSTALL_CLAUDE_CODE=false`.

**Privacy:** task titles, the first 500 characters of descriptions
(`ai.send_descriptions: false` turns that off), project names and labels are sent to Anthropic.
With [event links](#linking-tasks-to-calendar-events) (on by default), so are the titles and
times of your upcoming calendar events. The CLI runs with all tools disabled and without the scheduler's other
secrets in its environment.

### AI preparation notes

With AI enabled, tasks of an hour or more (`ai.prepare_min_minutes`) that are planned within the
next 48 hours (`ai.prepare_horizon_hours`) get a short note in the calendar event, in the
language of the task:

```
Prep (AI):
→ Öffne das Übungsblatt und wähle die Aufgaben aus, die du in 90 Minuten schaffst.
🧰 Übungsblatt, Skript und Formelsammlung, Taschenrechner
💡 Rechne Zwischenergebnisse sauber mit, damit du Folgefehler schnell findest.
```

Notes are generated once per task version, in one batch per cycle (at most
`ai.max_preparations_per_cycle`). Trivial tasks get no note. The data sent and the failure
handling are the same as for estimates. Turn notes off with `ai.prepare_notes: false`; use
`ai.prepare_model: sonnet` for richer notes.

### Linking tasks to calendar events

A task like "Flugvorbereitung" is useless after the flight. With AI enabled, the model also sees
your upcoming calendar events and links each task that clearly belongs to one of them:

| Link | Examples | Effect on planning |
|---|---|---|
| **before** | Flugvorbereitung → flight, Theorie für Abgabegespräch → the meeting, Geschenk für Lisa → her party | Every block ends before the event starts (minus `buffer_before_events_minutes`). The task becomes as urgent as a deadline on that day. If there is not enough free time before the event, the task is listed as unscheduled instead of being planned after it. |
| **after** | Protokoll Teammeeting → the meeting, Reisekosten abrechnen → the trip | No block before the event ends. |

Most tasks get no link. Only links with a confidence of at least 0.7 (`ai.link_min_confidence`)
are used. The calendar event shows the link (`Before: Flug VIE → ZRH (Fri 2026-12-04 07:10)`),
and so does `plan` in the terminal.

* Events considered: everything in your busy calendars and feeds within the planning horizon,
  including all-day and "free" events (an all-day exam counts), but not events your
  `ignore_event_titles` / length rules drop, and not all-day spans longer than three days.
* The answers are cached per task. They are asked again when the task changes, when the event
  list changes, and once a day. All open tasks go in one call per 25 tasks.
* If the linked event is moved, the link is dropped until the next answer; if it is deleted, the
  task plans as before. Tasks with a fixed due time are never linked.
* A start date (`start_date` mode) on the day of the event, which would leave no room before
  it, is ignored for a "before" link.
* **Abbreviations:** tell the model what your calendar titles mean with `ai.glossary`. It is
  sent with every AI call (estimates, notes, links), and editing it re-checks all links:

  ```yaml
  ai:
    user_context: "Student at TU Wien"
    glossary:
      UE: "Übung (exercise class; the exercise sheet is due before it)"
      VO: "Vorlesung (lecture)"
  ```
* **Privacy:** only event titles and start/end times are sent, never descriptions, locations or
  attendees. Turn it off with `ai.link_events: false`.

### Learning from your behaviour

The scheduler watches what you do with its blocks and adapts. Nothing needs to be set up; the
data is recorded automatically.

**Durations.** Work time is measured from when the block started until you tick off the task. A
task finished 30 minutes into a 60-minute block counts as 30 minutes. A task that overran into a
missed block and was finished in the next block counts the missed block as well. A block you
resize in Calendar counts as "this needs that long". From this, the scheduler learns a
correction factor per AI category, project and label (for example `category:focus ×1.3`) and
applies it to AI, default and label estimates. Your explicit Todoist durations and `(45m)` title
hints are never changed. The event shows it: `Estimated duration: 80 min (AI estimate, ×1.3
from your history) · focus`.

**Preferred times.** Blocks you drag *to* a time make that time more attractive for similar
tasks. The time you dragged them *away* from, missed blocks and deleted blocks make it less
attractive. Completed blocks count positively. New blocks then trade a little free time for a
better hour. A preference never pushes a task past its due date or deadline, and urgent tasks
stay on their day.

How cautious it is:
* A group needs `learning.min_samples` (default 3) observations before anything is applied.
* Few observations move a factor only a little. One odd task can't skew it, because the median
  is used.
* Factors stay between ×0.5 and ×2. Older observations fade, with a half-life of 60 days.

You can also state preferences directly. They apply immediately and combine with what is
learned:

```yaml
learning:
  preferred_times:
    focus: ["08:00-12:00"]            # AI category
    label:calls: ["14:00-17:00"]
    project:Uni: ["09:00-13:00"]
scheduling:
  preference_strength_minutes: 180    # how much free time a preferred hour is worth
  preference_max_shift_days: 1        # how far a task may move to reach a preferred hour
```

See what has been learned so far with `docker compose run --rm autoscheduler learning`, or at
`GET /learning`.

## Installation

### Prerequisites

1. **Todoist API token**: Todoist → Settings → Integrations → Developer → *API token*.
2. **iCloud app-specific password**: <https://account.apple.com> → *Sign-In and Security* →
   *App-Specific Passwords*. This requires two-factor authentication. Use your Apple ID email as
   the username. Your normal Apple ID password will **not** work.
3. A server with Docker and Docker Compose (e.g. Ubuntu 22.04/24.04).
4. A running [Traefik](https://traefik.io) v2/v3 container with the Docker provider, attached to
   a Docker network, and a DNS name pointing at the server (e.g. `scheduler.example.com`).
   Without Traefik, see [Running without Traefik](#running-without-traefik).

### Deploy on Ubuntu with Docker

```bash
# 1. Install Docker (skip if already installed)
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker $USER && newgrp docker

# 2. Get the code
git clone <your-repo-url> autoscheduler && cd autoscheduler
#   (or copy this directory to the server, e.g. with rsync/scp)

# 3. Configure
cp .env.example .env
cp config/config.example.yaml config/config.yaml
nano .env                     # tokens, API key, hostname and Traefik settings
nano config/config.yaml       # working hours, calendars, rules
chmod 600 .env

# 4. Build and check connectivity
docker compose build
docker compose run --rm autoscheduler check

# 5. Preview what would be scheduled (writes nothing)
docker compose run --rm autoscheduler plan

# 6. Start the service
docker compose up -d
docker compose logs -f
```

`.env.example` starts with `AUTOSCHEDULER_DRY_RUN=true`, so the service only logs its plans at
first. When you are happy with the plan, set it to `false` and run `docker compose up -d` again.

The SQLite database lives in the named volume `autoscheduler-data`, mounted at `/data`. The
config directory is mounted read-only.

### Traefik

The compose file publishes no host port. The container joins your existing Traefik network,
and Traefik routes `https://$AUTOSCHEDULER_HOST` to port 8080 inside the container. Match these
`.env` values to your Traefik setup:

| Variable | Default | Where to find it |
|---|---|---|
| `AUTOSCHEDULER_HOST` | (required) | The DNS name you pointed at the server. |
| `TRAEFIK_NETWORK` | `proxy` | `docker inspect <traefik-container> --format '{{json .NetworkSettings.Networks}}'` |
| `TRAEFIK_ENTRYPOINT` | `websecure` | `entryPoints` in Traefik's static config (the HTTPS one, often `websecure` or `https`). |
| `TRAEFIK_CERTRESOLVER` | `letsencrypt` | `certificatesResolvers` in Traefik's static config. |

If Traefik runs with `exposedByDefault=false`, the `traefik.enable=true` label already opts the
container in. Check the route with:

```bash
curl https://scheduler.example.com/healthz
curl -H "X-API-Key: $AUTOSCHEDULER_API_KEY" https://scheduler.example.com/status
```

The service is now reachable from the internet, so **set `AUTOSCHEDULER_API_KEY`**. Without it,
anyone who knows the hostname can read your task titles and trigger runs; the service logs a
warning at startup in that case. Prefer the `X-API-Key` header over `?key=`, because query
strings end up in Traefik's access log. You can add more protection with your usual Traefik
middlewares (IP allow-list, basic auth, forward auth), e.g.
`traefik.http.routers.autoscheduler.middlewares=my-allowlist@file`.

### Running without Traefik

Remove the `networks:` and `labels:` sections from `docker-compose.yml` (and the top-level
`networks:` block) and publish a free port on localhost instead:

```yaml
    ports:
      - "127.0.0.1:8085:8080"
```

Bind it to `127.0.0.1` and reach it via SSH tunnel or Tailscale rather than exposing it directly.

### Updating

```bash
git pull
docker compose build && docker compose up -d
```

### Backups

Everything stateful is in `/data/autoscheduler.db`:

```bash
docker compose exec autoscheduler python -c "import sqlite3; s=sqlite3.connect('/data/autoscheduler.db'); s.backup(sqlite3.connect('/data/backup.db'))"
docker compose cp autoscheduler:/data/backup.db ./backup.db
```

Losing the database is not fatal. Existing blocks are re-adopted from their calendar properties.
Locks you set by dragging are re-learned only from future moves.

### Uninstall or reset

```bash
docker compose run --rm autoscheduler cleanup          # shows how many future blocks would be deleted
docker compose run --rm autoscheduler cleanup --yes    # deletes future planned blocks
docker compose down -v                                 # removes the container and the database
```

You can also delete the *Todoist Schedule* calendar in Apple Calendar.

## Configuration

All options are in [`config/config.example.yaml`](config/config.example.yaml) with comments.
These environment variables override the YAML values:

| Variable | Purpose |
|---|---|
| `TODOIST_API_TOKEN` | Todoist personal API token |
| `ICLOUD_USERNAME` / `ICLOUD_APP_PASSWORD` | Apple ID email and app-specific password |
| `CALDAV_URL` | Default `https://caldav.icloud.com` |
| `AUTOSCHEDULER_API_KEY` | Protects every HTTP endpoint except `/healthz` |
| `AUTOSCHEDULER_DRY_RUN` | `true` = compute and log only |
| `AUTOSCHEDULER_TIMEZONE`, `AUTOSCHEDULER_LOG_LEVEL`, `AUTOSCHEDULER_DB`, `AUTOSCHEDULER_CONFIG` | Self-explanatory |

The most important settings:

| Setting | Default | Meaning |
|---|---|---|
| `scheduling.working_hours` | Mon–Fri 09–17 | Local time ranges per weekday. Leave a day out to keep it free. |
| `scheduling.breaks` | 12:00–13:00 | Recurring breaks, optionally limited to certain days. |
| `scheduling.buffer_before/after_events_minutes` | 5 | Free time kept around appointments. |
| `scheduling.daily_capacity_minutes` | 360 | Maximum task time per day (`weekday_capacity_minutes` overrides it per day). |
| `scheduling.min/max_block_minutes`, `allow_splitting` | 15 / 120 / true | Tasks longer than `max_block_minutes` are split into even parts (135 min with a 120 max → 70 + 65). |
| `scheduling.split_penalty_minutes` | 120 | How much free time a task may skip to get one whole block instead of a fragment now and the rest later. Counted for every extra piece a split leads to, so squeezing a task into several small gaps costs more than one split. Raise it (e.g. 180) to keep focus work in one block more often; `0` fills every gap. |
| `scheduling.horizon_days` | 14 | How far ahead to plan. |
| `scheduling.keep_past_blocks` | `true` | Keep missed events and past events from recurring tasks whose due dates have advanced. |
| `scheduling.missed_block_marker` | `"✗ "` | Title prefix for retained missed events. Use `""` to leave their titles and descriptions as they were. |
| `scheduling.missed_grace_minutes` | 60 | After a block ends, how long you have to tick off the task before it is rescheduled. |
| `scheduling.missed_block_credit`, `max_missed_credit_fraction` | 0.5, 0.5 | Share of a missed block counted as done, and the cap as a share of the estimate. `0` = reschedule the full duration. |
| `scheduling.due_date_mode` | `soft_deadline` | `soft_deadline`, `start_date`, `target_date` or `ignore`. See [Due date vs. deadline](#due-date-vs-deadline). |
| `scheduling.mark_late_blocks` | `true` | Prefix calendar titles with ⚠ when a task is planned past its due date. |
| `scheduling.manual_move_policy` | `lock` | `lock` = dragged blocks stay put. `ignore` = they may be moved again. |
| `scheduling.deleted_event_policy` | `skip_day` | `reschedule`, `skip_day`, or `unschedule` (until the task changes). |
| `calendar.busy_calendars` | all | Which calendars block time. `ignore_calendars` excludes some. |
| `calendar.ics_feeds` | – | Subscription URLs that block time. See [Which calendar events block time](#which-calendar-events-block-time). |
| `calendar.ignore_event_titles`, `ignore_events_longer_than_hours`, `calendar_rules` | – | Events that should not block time. |
| `ai.enabled`, `ai.model`, `ai.user_context` | `false`, `haiku`, – | [AI duration estimates](#ai-duration-estimates). |
| `ai.glossary` | `{}` | Your abbreviations for all AI calls, e.g. `UE: Übung`. |
| `ai.link_events`, `ai.link_min_confidence` | `true`, `0.7` | [Linking tasks to calendar events](#linking-tasks-to-calendar-events). |
| `learning.enabled`, `learning.preferred_times` | `true`, – | [Learning from your behaviour](#learning-from-your-behaviour). |
| `calendar.target_calendar` | `Todoist Schedule` | Calendar owned by the scheduler. Don't put important events there. |
| `todoist.include_undated` | `false` | Also schedule tasks without due date and deadline. |
| `todoist.max_days_until_due` | 14 | Skip tasks due further ahead than this. `null` = no limit. |
| `todoist.require_labels` / `exclude_labels` / `include_projects` | – | Choose which tasks get scheduled. |
| `todoist.write_back` | `none` | `label` adds the `scheduled` label to tasks that have a block. |

## HTTP API

The service listens on port 8080 inside the container; Traefik serves it at
`https://$AUTOSCHEDULER_HOST`. When `AUTOSCHEDULER_API_KEY` is set, send it as the `X-API-Key`
header or the `?key=` parameter.

| Method & path | Purpose |
|---|---|
| `GET /healthz` | Liveness and last-run status (no auth; used by the Docker healthcheck). |
| `GET /` | Dashboard for your phone (see below). Log in at `/login`. |
| `GET /login`, `POST /login`, `GET /logout` | Cookie login for the dashboard (90 days). |
| `POST /ui/run`, `POST /ui/preview` | Dashboard buttons. |
| `GET /status` | Loop state, last run, next run. |
| `GET /plan` | Upcoming blocks from the database (no external calls). |
| `POST /preview` | Dry-run cycle against live data. Writes nothing. |
| `POST /run?full_sync=true&wait=true` | Run a cycle now. Useful from an iOS Shortcut after adding tasks. |
| `POST /webhooks/todoist` | Todoist webhook receiver (signature-checked, no API key). |
| `GET /oauth/todoist/start` | One-time Todoist connection that activates webhooks (API key required). |
| `GET /runs` | Recent cycle history with warnings and errors. |
| `GET /learning` | Learned duration factors and preferred times, with the evidence behind them. |
| `GET /docs` | OpenAPI UI. |

Through Traefik the API is reachable from your phone, e.g. an iOS Shortcut can call
`POST https://scheduler.example.com/run` with the `X-API-Key` header after you add tasks.

### Dashboard

Open `https://<your host>/` on your phone and log in once with `AUTOSCHEDULER_API_KEY`. You stay
logged in for 90 days, and changing the key logs out all sessions. In Safari, *Share → Add to
Home Screen* gives you an app icon.

It shows:
* status, the last and next run, and webhook activity
* the blocks for today, tomorrow and the rest of the week, with how each duration was
  estimated (AI, learned factor, reported rest)
* anything that needs attention: errors, warnings, unscheduled tasks, deadline risks
* what has been learned

**Plan now** queues a cycle; **Preview** shows what a cycle would change without writing
anything. The cookie also works for the JSON endpoints, so `/status` and `/learning` open
directly in the browser.

## Development

```bash
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/pytest
.venv/bin/ruff check src tests
cp config/config.example.yaml config/config.yaml   # then:
AUTOSCHEDULER_CONFIG=config/config.yaml AUTOSCHEDULER_DB=./data/dev.db \
  TODOIST_API_TOKEN=… ICLOUD_USERNAME=… ICLOUD_APP_PASSWORD=… .venv/bin/autoscheduler plan
python scripts/caldav_probe.py   # quick iCloud connectivity check
```

The architecture, the API research notes and the roadmap are in [`docs/PLAN.md`](docs/PLAN.md).
The scheduling engine (`src/autoscheduler/engine`) is a pure function and is covered by unit
tests. The full cycle is tested end-to-end against in-memory fakes (`tests/fakes.py`).

### Project layout

```
src/autoscheduler/
  config.py      YAML + env settings          domain.py   shared dataclasses
  ports.py       TaskSource / CalendarGateway db.py       SQLite repository
  todoist/       Todoist API v1 client        calendar/   CalDAV gateway + iCalendar
  engine/        availability, scoring, placement (pure)
  estimation/    duration estimator chain     ai/         AI extension points
  tasks.py       eligibility + event text     reconcile.py  one scheduling cycle
  service.py     loop, locking, backoff       web/        FastAPI
```

## Roadmap

* **Task breakdown**: `ai.TaskBreakdown` proposes Todoist subtasks for large or vague tasks.

## Limitations

* Only one Todoist account and one iCloud account per instance.
* iCloud has no push for third-party CalDAV clients, so calendar changes are picked up on the
  next poll (`sync.interval_minutes`). Todoist changes arrive instantly with webhooks.
* Recurring Todoist tasks are scheduled for their next occurrence only, and never before its due date.
* A task with locked blocks gets only its remaining estimated time planned.

## License

MIT
