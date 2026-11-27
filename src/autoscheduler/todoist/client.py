"""Synchronous client for the Todoist v1 Sync API."""

from __future__ import annotations

import json
import math
import time
from collections.abc import Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Self
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx

from ..ports import GatewayError, TodoistSyncResult
from .mapping import item_to_task, project_from_json

_COMMAND_BATCH_SIZE = 100


def _nonnegative_seconds(value: object) -> float | None:
    if isinstance(value, (str, int, float)) and not isinstance(value, bool):
        try:
            seconds = float(value)
        except (ValueError, OverflowError):
            return None
        if math.isfinite(seconds) and seconds >= 0:
            return seconds
    return None


def _retry_after(response: httpx.Response) -> float | None:
    header = response.headers.get("Retry-After")
    if header is not None:
        seconds = _nonnegative_seconds(header)
        if seconds is not None:
            return seconds
        try:
            retry_time = parsedate_to_datetime(header)
            if retry_time.tzinfo is None:
                retry_time = retry_time.replace(tzinfo=UTC)
            return max(0.0, (retry_time - datetime.now(UTC)).total_seconds())
        except (ValueError, OverflowError):
            pass

    try:
        payload = response.json()
    except ValueError:
        return None
    if isinstance(payload, dict) and isinstance(extra := payload.get("error_extra"), dict):
        return _nonnegative_seconds(extra.get("retry_after"))
    return None


class TodoistClient:
    """Read task snapshots and write labels via Todoist's Sync API."""

    def __init__(
        self,
        token: str,
        tz: ZoneInfo,
        base_url: str = "https://api.todoist.com/api/v1",
        timeout: float = 20.0,
        http: httpx.Client | None = None,
        max_retries: int = 3,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if max_retries < 0:
            raise ValueError("max_retries must be nonnegative")
        self._url = f"{base_url.rstrip('/')}/sync"
        self._token = token
        self._tz = tz
        self._timeout = timeout
        self._owns_http = http is None
        self._http = httpx.Client() if http is None else http
        self._max_retries = max_retries
        self._sleep = sleep

    def _redact(self, text: str) -> str:
        return text.replace(self._token, "[redacted]") if self._token else text

    def _post_sync(self, data: dict[str, str]) -> dict:
        headers = {"Authorization": f"Bearer {self._token}", "User-Agent": "autoscheduler/0.1"}
        backoff = 1.0
        for attempt in range(self._max_retries + 1):
            delay = None
            try:
                response = self._http.post(
                    self._url, headers=headers, data=data, timeout=self._timeout
                )
            except httpx.TransportError as exc:
                failure = f"Todoist transport error ({type(exc).__name__})"
            else:
                status = response.status_code
                if response.is_success:
                    try:
                        payload = response.json()
                    except ValueError:
                        raise GatewayError("Todoist returned invalid JSON") from None
                    if not isinstance(payload, dict):
                        raise GatewayError("Todoist returned an invalid sync response")
                    return payload
                if status in (401, 403):
                    raise GatewayError("Todoist authentication failed – check TODOIST_API_TOKEN")

                snippet = self._redact(response.text).strip()[:200]
                failure = f"Todoist sync failed (HTTP {status})"
                if snippet:
                    failure = f"{failure}: {snippet}"
                if status != 429 and not response.is_server_error:
                    raise GatewayError(failure)
                if attempt < self._max_retries:
                    delay = _retry_after(response)

            if attempt == self._max_retries:
                raise GatewayError(failure)
            self._sleep(backoff if delay is None else delay)
            backoff = min(backoff * 2, 60.0)

    def sync(self, sync_token: str | None) -> TodoistSyncResult:
        token = "*" if sync_token is None else sync_token
        payload = self._post_sync(
            {"sync_token": token, "resource_types": json.dumps(["items", "projects", "user"])}
        )
        next_token = payload.get("sync_token")
        if not isinstance(next_token, str) or not next_token:
            raise GatewayError("Todoist sync response is missing a valid sync token")
        user_id = (payload.get("user") or {}).get("id")
        return TodoistSyncResult(
            sync_token=next_token,
            full_sync=payload.get("full_sync", token == "*"),
            tasks=[item_to_task(item, self._tz) for item in payload.get("items", [])],
            projects=[project_from_json(p) for p in payload.get("projects", [])],
            user_id=str(user_id) if user_id is not None else None,
        )

    def execute_commands(self, commands: list[dict]) -> dict:
        """Send commands in order and return their statuses keyed by command UUID."""
        statuses = {}
        for start in range(0, len(commands), _COMMAND_BATCH_SIZE):
            batch = commands[start : start + _COMMAND_BATCH_SIZE]
            # Retries reuse the serialized command UUIDs, which Todoist deduplicates.
            payload = self._post_sync({"commands": json.dumps(batch)})
            batch_statuses = payload.get("sync_status")
            if not isinstance(batch_statuses, dict):
                raise GatewayError("Todoist command response is missing sync_status")
            statuses.update(batch_statuses)
        return statuses

    def set_labels(self, task_id: str, labels: list[str]) -> None:
        command_id = str(uuid4())
        command = {
            "type": "item_update",
            "uuid": command_id,
            "args": {"id": task_id, "labels": labels},
        }
        status = self.execute_commands([command]).get(command_id)
        if status == "ok":
            return
        detail = status
        if isinstance(status, dict):
            detail = status.get("error") or status.get("error_tag") or status
        message = self._redact(str(detail or "missing command status"))
        raise GatewayError(f"Todoist label update failed: {message}")

    def close(self) -> None:
        if self._owns_http:
            self._http.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.close()
