"""Server-rendered scheduler dashboard and session routes."""

from __future__ import annotations

import hmac
import secrets
from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from html import escape
from threading import Lock
from time import monotonic
from urllib.parse import parse_qs, urlsplit

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from .. import __version__
from ..db import BlockRow, TaskEstimateRow
from ..domain import BlockStatus, TodoistTask
from ..service import SchedulerService
from ..tasks import remaining_hint

COOKIE = "as_session"
SESSION_MAX_AGE = 90 * 24 * 60 * 60
LOGIN_LIMIT = 10
LOGIN_WINDOW = 600

STYLE = """
:root{color-scheme:light dark;font:100%/1.5 system-ui;background:#f5f7fa;color:#172539}
@media(prefers-color-scheme:dark){:root{background:#141c27;color:#edf3fc}}
body{max-width:44rem;margin:auto;padding:1rem 1rem 2rem}
h1,h2,h3,p{margin:.4rem 0}h2{font-size:1.25rem}h3{font-size:1rem}
section,header{margin-bottom:.85rem;padding:.9rem;border:1px solid #8995a466;border-radius:.8rem}
.actions,footer{display:flex;flex-wrap:wrap;align-items:center;gap:.65rem;margin:1rem 0}
button,input{font:inherit;padding:.6rem .8rem;border:1px solid #8995a4;border-radius:.5rem}
button{background:#174a77;color:white;cursor:pointer}
a{color:inherit;text-underline-offset:.15em}
.pill{display:inline-block;border:1px solid #8995a4;border-radius:1rem;padding:0 .55rem}
.ok{background:#245e45;color:white}.partial,.dry{background:#795618;color:white}
.error{background:#942f40;color:white}
.block{padding:.55rem 0;border-top:1px solid #8995a466;overflow-wrap:anywhere}
small{font-size:.85rem}ul{margin:.4rem 0;padding-left:1.3rem}
"""


def _session_token(api_key: str) -> str:
    return hmac.digest(api_key.encode(), b"autoscheduler:dashboard-session:v1", "sha256").hex()


def has_session(request: Request, api_key: str | None) -> bool:
    return bool(api_key) and secrets.compare_digest(
        request.cookies.get(COOKIE, "").encode(), _session_token(api_key).encode()
    )


def _secure(request: Request) -> bool:
    return request.url.scheme == "https" or (
        request.headers.get("x-forwarded-proto", "").strip().lower() == "https"
    )


def _same_origin(request: Request) -> None:
    scheme = "https" if _secure(request) else "http"

    def origin(url: str) -> tuple:
        parts = urlsplit(url)
        port = 443 if parts.scheme == "https" else 80
        return parts.scheme, parts.hostname, parts.port or port

    try:
        expected = origin(f"{scheme}://{request.headers.get('host', request.url.netloc)}")
        for name in ("origin", "referer"):
            value = request.headers.get(name)
            if value is not None and origin(value) != expected:
                raise ValueError
    except ValueError:
        raise HTTPException(status_code=403, detail="cross-origin form submission") from None


def _page(body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(
        f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="autoscheduler">
<meta name="theme-color" content="#f5f7fa" media="(prefers-color-scheme: light)">
<meta name="theme-color" content="#141c27" media="(prefers-color-scheme: dark)">
<title>autoscheduler</title><style>{STYLE}</style></head><body>{body}</body></html>""",
        status_code=status,
        headers={"Cache-Control": "no-store", "Referrer-Policy": "same-origin"},
    )


def _login_form(error: str = "", status: int = 200) -> HTMLResponse:
    message = f'<p role="alert">{escape(error)}</p>' if error else ""
    return _page(
        f"""<main><h1>autoscheduler</h1>{message}
<form action="/login" method="post">
<p><label for="key">API key</label></p>
<p><input id="key" name="key" type="password" autocomplete="current-password" required></p>
<button>Log in</button></form></main>""",
        status,
    )


def _relative(when: datetime | None, now: datetime) -> str:
    if when is None:
        return "—"
    seconds = (when - now).total_seconds()
    minutes = int(abs(seconds) // 60)
    if minutes == 0:
        return "just now" if seconds <= 0 else "in less than a minute"
    if minutes < 60:
        duration = f"{minutes} min"
    elif minutes < 1440:
        duration = f"{minutes // 60} hr"
    else:
        duration = f"{minutes // 1440} d"
    return f"{duration} ago" if seconds < 0 else f"in {duration}"


def _estimate(estimate: TaskEstimateRow | None, block: BlockRow, task: TodoistTask | None) -> str:
    reported = remaining_hint(task) if task else None
    if reported is not None:
        return f"{reported} min · reported rest"
    if estimate is None:
        return f"{block.interval.minutes} min scheduled"
    source = "AI" if estimate.base_source == "ai" else estimate.base_source
    if estimate.adjustment is not None:
        source += f", learned ×{estimate.adjustment:g}"
    return f"{estimate.minutes} min · {source}"


def _schedule(
    service: SchedulerService,
    now: datetime,
    task_for: Callable[[str], TodoistTask | None],
    plan: list[dict],
) -> str:
    tz = service.settings.tz
    today = now.astimezone(tz).date()
    active = service.db.active_blocks()
    chunk_counts: dict[str, int] = defaultdict(int)
    for block in active:
        chunk_counts[block.task_id] = max(chunk_counts[block.task_id], block.chunk_index + 1)
    projects = service.db.project_names()
    estimates = service.db.task_estimates()
    late_blocks = {
        (row["task_id"], row["start"], row["end"]): row["late"]
        for row in plan
        if row.get("late")
    }
    days: dict[int, list[str]] = defaultdict(list)
    for block in active:
        start, end = block.start.astimezone(tz), block.end.astimezone(tz)
        day = max(0, (start.date() - today).days)
        if block.end <= now or day >= 7:
            continue
        task = task_for(block.task_id)
        title = escape(task.content if task else block.task_id)
        project = escape(projects.get(task.project_id, "")) if task else ""
        link = f'<a href="{escape(task.url)}">{title}</a>' if task else title
        badges = []
        if block.status == BlockStatus.LOCKED:
            badges.append("Locked")
        if block.start <= now:
            badges.append("Ongoing")
        chunks = chunk_counts[block.task_id]
        if chunks > 1:
            badges.append(f"Chunk {block.chunk_index + 1}/{chunks}")
        if late := late_blocks.get((block.task_id, start.isoformat(), end.isoformat())):
            badges.append(f"⚠ After due date · {late}")
        pills = " ".join(f'<span class="pill">{escape(badge)}</span>' for badge in badges)
        end_label = end.strftime("%H:%M" if end.date() == start.date() else "%a %H:%M")
        estimate = escape(_estimate(estimates.get(block.task_id), block, task))
        days[day].append(
            f'<article class="block"><small>{escape(start.strftime("%H:%M"))}–'
            f"{escape(end_label)}</small> {pills}<p>{link}</p>"
            f"<small>{project + ' · ' if project else ''}{estimate}</small></article>"
        )

    later = "".join(
        f"<h3>{escape((today + timedelta(days=day)).strftime('%A, %d %b'))}</h3>"
        + "".join(days[day])
        for day in range(2, 7)
        if days[day]
    )
    return "".join(
        f"<section><h2>{heading}</h2>{content or '<p>No upcoming blocks</p>'}</section>"
        for heading, content in (
            ("Today", "".join(days[0])),
            ("Tomorrow", "".join(days[1])),
            ("Later this week", later),
        )
    )


def _list(items: list[str], empty: str) -> str:
    if not items:
        return f"<p>{escape(empty)}</p>"
    return "<ul>" + "".join(f"<li>{escape(item)}</li>" for item in items) + "</ul>"


def _attention(
    summary: dict, task_for: Callable[[str], TodoistTask | None], error: str | None
) -> str:
    def title(task_id: str) -> str:
        task = task_for(task_id)
        return task.content if task else task_id

    errors = summary.get("errors") or ([error] if error else [])
    items = [f"Error: {message}" for message in errors]
    items.extend(f"Warning: {message}" for message in summary.get("warnings", []))
    items.extend(
        f"Unscheduled: {title(row['task_id'])} · {row['reason']}"
        for row in summary.get("unscheduled", [])
    )
    items.extend(
        f"Deadline miss: {title(task_id)} · {date}"
        for task_id, date in summary.get("deadline_misses", {}).items()
    )
    return _list(items, "Nothing needs attention")


def _learned(service: SchedulerService, now: datetime) -> str:
    try:
        summary = service.reconciler.learning_summary(now)
        items = [
            f"{row['key']} · duration ×{row['factor']:g}" for row in summary["duration_factors"]
        ]
        for row in summary["time_preferences"]:
            for key, label in (("preferred", "prefers"), ("avoided", "avoids")):
                if row.get(key):
                    items.append(f"{row['key']} · {label} {', '.join(row[key])}")
        return _list(items, "No preferences yet")
    except Exception:
        return "<p>Learning is not available</p>"


def _dashboard(
    service: SchedulerService, *, triggered: bool = False, preview: dict | None = None
) -> HTMLResponse:
    now = datetime.now(UTC)
    runs = service.db.recent_runs(1)
    latest = runs[0] if runs else None
    summary = (latest.summary or {}) if latest else {}
    tasks: dict[str, TodoistTask | None] = {}

    def task_for(task_id: str) -> TodoistTask | None:
        if task_id not in tasks:
            tasks[task_id] = service.db.get_task(task_id)
        return tasks[task_id]

    state = service.state
    status = escape(
        state.last_status or (latest.status if latest and latest.finished_at else "never")
    )
    last = state.last_finished or (latest.finished_at if latest else None)
    dry = '<span class="pill dry">Dry run</span>' if service.settings.sync.dry_run else ""
    flash = '<p role="status">Planning requested</p>' if triggered else ""
    preview_section = ""
    if preview is not None:
        counts = [f"{kind}: {count}" for kind, count in preview["counts"].items()]
        messages = preview["warnings"] + preview["errors"]
        preview_section = (
            f"<section><h2>Preview results</h2>{_list(counts + messages, 'No changes')}</section>"
        )

    return _page(f"""<header><h1>autoscheduler</h1>
<span class="pill {status}">{status}</span> {dry}
<p>Last run {escape(_relative(last, now))} · Next run {escape(_relative(state.next_run, now))}</p>
<p>Webhooks received {escape(str(state.webhooks_received))}
· Last webhook {escape(_relative(state.last_webhook_at, now))}</p></header>
<main><div class="actions">
<form action="/ui/run" method="post"><button>Plan now</button></form>
<form action="/ui/preview" method="post"><button>Preview</button></form>
</div>{flash}{preview_section}
{_schedule(service, now, task_for, summary.get("plan", []))}
<section><h2>Needs attention</h2>{_attention(summary, task_for, latest.error if latest else None)}
</section><section><h2>Learned</h2>{_learned(service, now)}</section></main>
<footer><small>v{escape(__version__)}</small><a href="/docs">API docs</a>
<a href="/runs">Runs (JSON)</a><a href="/learning">Learning (JSON)</a>
<a href="/logout">Log out</a></footer>""")


def register_dashboard_routes(
    app: FastAPI, service: SchedulerService, require_key: Callable[..., None]
) -> None:
    failures: dict[str, tuple[float, int]] = {}
    lock = Lock()

    @app.get("/login", response_class=HTMLResponse)
    def login_form():
        if not service.settings.server.api_key:
            return RedirectResponse("/", status_code=303)
        return _login_form()

    @app.post("/login", response_class=HTMLResponse)
    async def login(request: Request):
        expected = service.settings.server.api_key
        if not expected:
            return RedirectResponse("/", status_code=303)
        _same_origin(request)
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > 8192:
                raise HTTPException(status_code=413, detail="login form too large")
            body.extend(chunk)
        given = parse_qs(body.decode(errors="replace")).get("key", [""])[0]
        peer = request.client.host if request.client else ""
        ip = request.headers.get("x-forwarded-for", "").split(",", 1)[0].strip() or peer
        now = monotonic()
        valid = secrets.compare_digest(given.encode(), expected.encode())
        with lock:
            for client, (expiry, _) in list(failures.items()):
                if expiry <= now:
                    del failures[client]
            expiry, count = failures.get(ip, (now + LOGIN_WINDOW, 0))
            if count >= LOGIN_LIMIT:
                return _login_form("Too many attempts. Try again later.", 429)
            if not valid:
                failures[ip] = (expiry, count + 1)
                return _login_form("Invalid API key", 401)
            failures.pop(ip, None)
        response = RedirectResponse("/", status_code=303)
        response.set_cookie(
            COOKIE,
            _session_token(expected),
            max_age=SESSION_MAX_AGE,
            path="/",
            secure=_secure(request),
            httponly=True,
            samesite="strict",
        )
        return response

    @app.get("/logout")
    def logout(request: Request):
        response = RedirectResponse("/login", status_code=303)
        response.delete_cookie(
            COOKIE, path="/", secure=_secure(request), httponly=True, samesite="strict"
        )
        return response

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request, triggered: bool = False):
        try:
            require_key(request, request.headers.get("x-api-key"), request.query_params.get("key"))
        except HTTPException:
            accept = request.headers.get("accept", "")
            if any(
                part.split(";", 1)[0].strip().lower() == "text/html" for part in accept.split(",")
            ):
                return RedirectResponse("/login", status_code=303)
            raise
        return _dashboard(service, triggered=triggered)

    @app.post("/ui/run", dependencies=[Depends(require_key), Depends(_same_origin)])
    def ui_run():
        service.trigger()
        return RedirectResponse("/?triggered=true", status_code=303)

    @app.post(
        "/ui/preview",
        response_class=HTMLResponse,
        dependencies=[Depends(require_key), Depends(_same_origin)],
    )
    def ui_preview():
        report = service.run_once(trigger="preview", dry_run=True)
        return _dashboard(service, preview=report.to_dict())
