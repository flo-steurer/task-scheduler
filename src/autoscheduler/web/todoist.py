"""Todoist webhook delivery and the one-time OAuth connection flow."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
from collections import OrderedDict
from collections.abc import Callable
from datetime import UTC, datetime
from time import time
from urllib.parse import urlencode

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from ..reconcile import KV_USER_ID
from ..service import SchedulerService
from ..todoist import KV_OAUTH_CONNECTED_AT

WEBHOOK_PATH = "/webhooks/todoist"
CALLBACK_PATH = "/oauth/todoist/callback"
KV_OAUTH_STATE = "todoist.oauth_state"
STATE_TTL_SECONDS = 600
DELIVERY_CACHE_SIZE = 1000
EVENT_RESOURCES = {"item", "project", "section", "label"}


def register_todoist_routes(
    app: FastAPI,
    service: SchedulerService,
    require_key: Callable[..., None],
    oauth_transport: httpx.BaseTransport | None,
) -> None:
    config = service.settings.todoist
    server = service.settings.server
    deliveries: OrderedDict[str, None] = OrderedDict()

    def require_enabled() -> None:
        if not config.webhooks_enabled:
            raise HTTPException(404)

    def callback_url() -> str:
        if not server.public_url:
            raise HTTPException(400, "Set AUTOSCHEDULER_PUBLIC_URL or AUTOSCHEDULER_HOST first.")
        return server.public_url.rstrip("/") + CALLBACK_PATH

    @app.post(WEBHOOK_PATH, dependencies=[Depends(require_enabled)])
    async def webhook(request: Request) -> Response:
        body = await request.body()
        expected = base64.b64encode(hmac.digest(config.client_secret.encode(), body, "sha256"))
        signature = request.headers.get("X-Todoist-Hmac-SHA256", "")
        if not hmac.compare_digest(expected, signature.encode()):
            return Response(status_code=401)

        service.record_webhook()
        try:
            payload = json.loads(body)
        except (ValueError, RecursionError):
            return Response(status_code=200)
        if not isinstance(payload, dict):
            return Response(status_code=200)
        event = payload.get("event_name")
        if not isinstance(event, str):
            return Response(status_code=200)
        resource, _, action = event.partition(":")
        if resource not in EVENT_RESOURCES or not action:
            return Response(status_code=200)
        user_id = await run_in_threadpool(service.db.get_kv, KV_USER_ID)
        if user_id is not None and str(payload.get("user_id")) != user_id:
            return Response(status_code=200)

        delivery_id = request.headers.get("X-Todoist-Delivery-ID")
        if delivery_id:
            if delivery_id in deliveries:
                deliveries.move_to_end(delivery_id)
                return Response(status_code=200)
            deliveries[delivery_id] = None
            if len(deliveries) > DELIVERY_CACHE_SIZE:
                deliveries.popitem(last=False)
        service.request_run("todoist_webhook", config.webhook_debounce_seconds)
        return Response(status_code=200)

    @app.get("/oauth/todoist/start", dependencies=[Depends(require_enabled), Depends(require_key)])
    def oauth_start() -> RedirectResponse:
        if not server.api_key:
            raise HTTPException(401, "Configure an API key to start Todoist OAuth.")
        redirect_uri = callback_url()
        state = secrets.token_urlsafe(32)
        digest = hashlib.sha256(state.encode()).hexdigest()
        service.db.set_kv(KV_OAUTH_STATE, f"{digest}:{time() + STATE_TTL_SECONDS}")
        query = urlencode(
            {
                "client_id": config.client_id,
                "scope": "data:read",
                "state": state,
                "redirect_uri": redirect_uri,
            }
        )
        return RedirectResponse(
            f"https://app.todoist.com/oauth/authorize?{query}",
            status_code=302,
            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
        )

    @app.get(CALLBACK_PATH, dependencies=[Depends(require_enabled)])
    def oauth_callback(code: str = "", state: str = "") -> HTMLResponse:
        saved = service.db.get_kv(KV_OAUTH_STATE)
        if state and saved:
            digest, _, expiry = saved.partition(":")
            if (
                hmac.compare_digest(digest, hashlib.sha256(state.encode()).hexdigest())
                and service.db.delete_kv_if_value(KV_OAUTH_STATE, saved)
                and float(expiry) > time()
            ):
                if code:
                    return exchange_code(code)
                return HTMLResponse("<p>Todoist authorization was not granted.</p>", 400)
        return HTMLResponse("<p>Invalid, expired, or already used OAuth state. Start again.</p>", 400)

    def exchange_code(code: str) -> HTMLResponse:
        try:
            with httpx.Client(transport=oauth_transport, timeout=15) as client:
                response = client.post(
                    "https://api.todoist.com/oauth/access_token",
                    data={
                        "client_id": config.client_id,
                        "client_secret": config.client_secret,
                        "code": code,
                        "redirect_uri": callback_url(),
                    },
                )
                response.raise_for_status()
                result = response.json()
        except (httpx.HTTPError, ValueError):
            result = None
        if not isinstance(result, dict) or not result.get("access_token"):
            return HTMLResponse("<p>Todoist token exchange failed. Start OAuth again.</p>", 502)
        service.db.set_kv(KV_OAUTH_CONNECTED_AT, datetime.now(UTC).isoformat())
        return HTMLResponse("<p>Todoist webhooks are now active.</p>")
