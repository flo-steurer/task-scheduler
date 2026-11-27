"""Small HTTP API for health checks, status, plan inspection and manual triggers.

Daily use does not need this API: it exists for monitoring (Docker healthcheck, Uptime Kuma),
debugging and automation (e.g. an iOS Shortcut that calls ``POST /run``).
"""

from __future__ import annotations

import html
import secrets
from datetime import UTC, datetime

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.responses import HTMLResponse

from .. import __version__
from ..domain import ACTIVE_BLOCK_STATUSES
from ..service import SchedulerService
from .todoist import register_todoist_routes


def create_app(
    service: SchedulerService, *, oauth_transport: httpx.BaseTransport | None = None
) -> FastAPI:
    app = FastAPI(title="autoscheduler", version=__version__, docs_url="/docs")
    settings = service.settings
    tz = settings.tz

    def require_key(
        x_api_key: str | None = Header(default=None),
        key: str | None = Query(default=None),
    ) -> None:
        expected = settings.server.api_key
        if not expected:
            return
        given = x_api_key or key or ""
        if not secrets.compare_digest(given.encode(), expected.encode()):
            raise HTTPException(status_code=401, detail="invalid or missing API key")

    register_todoist_routes(app, service, require_key, oauth_transport)

    @app.get("/healthz")
    def healthz() -> dict:
        st = service.state
        return {
            "status": "ok",
            "version": __version__,
            "last_status": st.last_status,
            "consecutive_failures": st.consecutive_failures,
        }

    @app.get("/status", dependencies=[Depends(require_key)])
    def status() -> dict:
        st = service.state
        return {
            "running": st.running,
            "dry_run": settings.sync.dry_run,
            "interval_minutes": settings.sync.interval_minutes,
            "last_started": st.last_started,
            "last_finished": st.last_finished,
            "last_status": st.last_status,
            "last_error": st.last_error,
            "last_counts": st.last_counts,
            "consecutive_failures": st.consecutive_failures,
            "next_run": st.next_run,
            "last_webhook_at": st.last_webhook_at,
            "webhooks_received": st.webhooks_received,
            "last_trigger_reason": st.last_trigger_reason,
        }

    def _blocks(include_inactive: bool) -> list[dict]:
        now = datetime.now(UTC)
        out = []
        statuses = None if include_inactive else ACTIVE_BLOCK_STATUSES
        for b in service.db.blocks(statuses=statuses):
            if not include_inactive and b.end <= now:
                continue
            task = service.db.get_task(b.task_id)
            out.append(
                {
                    "id": b.id,
                    "task_id": b.task_id,
                    "title": task.content if task else None,
                    "start": b.start.astimezone(tz).isoformat(),
                    "end": b.end.astimezone(tz).isoformat(),
                    "status": b.status,
                    "deadline": task.deadline.isoformat() if task and task.deadline else None,
                    "uid": b.uid,
                }
            )
        return out

    @app.get("/plan", dependencies=[Depends(require_key)])
    def plan() -> list[dict]:
        """Upcoming blocks as currently stored (no external calls)."""
        return _blocks(include_inactive=False)

    @app.get("/blocks", dependencies=[Depends(require_key)])
    def blocks(all: bool = False) -> list[dict]:
        return _blocks(include_inactive=all)

    @app.post("/preview", dependencies=[Depends(require_key)])
    def preview() -> dict:
        """Compute a plan against live data without writing anything (dry run)."""
        report = service.run_once(trigger="preview", dry_run=True)
        return report.to_dict()

    @app.post("/run", dependencies=[Depends(require_key)])
    def run(full_sync: bool = False, wait: bool = True) -> dict:
        if not wait:
            service.trigger()
            return {"triggered": True}
        report = service.run_once(trigger="api", force_full_sync=full_sync)
        return report.to_dict()

    @app.get("/learning", dependencies=[Depends(require_key)])
    def learning() -> dict:
        """Learned duration factors and time preferences, with the evidence behind them."""
        return service.reconciler.learning_summary(datetime.now(UTC))

    @app.get("/runs", dependencies=[Depends(require_key)])
    def runs(limit: int = 20) -> list[dict]:
        return [
            {
                "id": r.id,
                "started_at": r.started_at,
                "finished_at": r.finished_at,
                "status": r.status,
                "trigger": r.trigger,
                "dry_run": r.dry_run,
                "counts": (r.summary or {}).get("counts"),
                "warnings": (r.summary or {}).get("warnings"),
                "errors": (r.summary or {}).get("errors"),
                "unscheduled": (r.summary or {}).get("unscheduled"),
                "error": r.error,
            }
            for r in service.db.recent_runs(min(limit, 200))
        ]

    @app.get("/", response_class=HTMLResponse, dependencies=[Depends(require_key)])
    def index() -> str:
        rows = []
        for b in _blocks(include_inactive=False):
            start = datetime.fromisoformat(b["start"])
            end = datetime.fromisoformat(b["end"])
            rows.append(
                f"<tr><td>{start:%a %d.%m. %H:%M}</td><td>{end:%H:%M}</td>"
                f"<td>{html.escape(b['title'] or '?')}</td><td>{b['status']}</td>"
                f"<td>{b['deadline'] or ''}</td></tr>"
            )
        st = service.state
        return f"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>autoscheduler</title>
<style>
:root{{color-scheme:light dark;font-family:system-ui,sans-serif}}
body{{max-width:900px;margin:2rem auto;padding:0 1rem}}
table{{border-collapse:collapse;width:100%}}td,th{{padding:.35rem .5rem;border-bottom:1px solid #8884;text-align:left}}
code{{font-size:.9em}}</style></head><body>
<h1>autoscheduler</h1>
<p>Last run: <code>{st.last_finished or "–"}</code> · status <code>{st.last_status or "–"}</code>
· next run <code>{st.next_run or "–"}</code>{" · <b>DRY RUN</b>" if settings.sync.dry_run else ""}</p>
<table><thead><tr><th>Start</th><th>End</th><th>Task</th><th>Status</th><th>Deadline</th></tr></thead>
<tbody>{"".join(rows) or "<tr><td colspan=5>No upcoming blocks</td></tr>"}</tbody></table>
<p><a href="/docs">API docs</a></p></body></html>"""

    return app
