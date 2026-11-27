"""Structured LLM calls through the Claude Code CLI in print mode.

Claude Code can authenticate with a Claude Pro/Max subscription token (``claude setup-token`` →
``CLAUDE_CODE_OAUTH_TOKEN``), so personal use needs no separate API credits. An Anthropic API
key (``ANTHROPIC_API_KEY`` or ``ai.api_key``) works as well.

Each call runs ``claude -p`` with all tools, MCP servers and slash commands disabled, in an
empty temporary directory, with a minimal environment (the scheduler's own secrets such as the
Todoist token are not passed on), and asks for output matching a JSON schema.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import tempfile
from collections.abc import Callable
from typing import Any, Protocol

from ..config import AIConfig

log = logging.getLogger(__name__)

# Environment variables passed through to the CLI. Everything else is withheld.
_PASSTHROUGH = (
    "PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "TZ", "TMPDIR", "CLAUDE_CONFIG_DIR",
    "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY",
    "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "https_proxy", "http_proxy", "no_proxy",
)


class LLMError(Exception):
    """A model call failed. The message is safe to log (no prompt content or secrets)."""


class StructuredLLM(Protocol):
    name: str

    def complete(self, system: str, prompt: str, schema: dict[str, Any]) -> dict[str, Any]: ...


class ClaudeCodeLLM:
    def __init__(
        self,
        cfg: AIConfig,
        *,
        runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
        environ: dict[str, str] | None = None,
    ) -> None:
        self.cfg = cfg
        self.name = f"claude-code:{cfg.model}"
        self._run = runner
        self._environ = dict(os.environ if environ is None else environ)

    def _env(self) -> dict[str, str]:
        env = {k: v for k, v in self._environ.items() if k in _PASSTHROUGH}
        if self.cfg.api_key:
            env["ANTHROPIC_API_KEY"] = self.cfg.api_key
        env.update(
            DISABLE_AUTOUPDATER="1",
            CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
        )
        return env

    def _command(self, system: str, schema: dict[str, Any]) -> list[str]:
        cmd = [
            self.cfg.binary, "-p", "Process the JSON input on stdin as instructed.",
            "--model", self.cfg.model,
            "--output-format", "json",
            "--json-schema", json.dumps(schema, separators=(",", ":")),
            "--system-prompt", system,
            "--tools", "",
            "--strict-mcp-config",
            "--disable-slash-commands",
            "--no-session-persistence",
            "--max-turns", "3",
        ]
        if self.cfg.effort:
            cmd += ["--effort", self.cfg.effort]
        return cmd

    def complete(self, system: str, prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
        with tempfile.TemporaryDirectory(prefix="autoscheduler-ai-") as workdir:
            try:
                proc = self._run(
                    self._command(system, schema),
                    input=prompt,
                    capture_output=True,
                    text=True,
                    cwd=workdir,
                    env=self._env(),
                    timeout=self.cfg.timeout_seconds,
                    check=False,
                )
            except FileNotFoundError:
                raise LLMError(
                    f"Claude Code CLI {self.cfg.binary!r} not found – rebuild the Docker image "
                    "or install Claude Code"
                ) from None
            except subprocess.TimeoutExpired:
                raise LLMError(f"Claude Code timed out after {self.cfg.timeout_seconds}s") from None

        try:
            result = json.loads(proc.stdout)
        except json.JSONDecodeError:
            detail = (proc.stderr or proc.stdout or "").strip().splitlines()[-1:] or ["no output"]
            raise LLMError(f"Claude Code failed (exit {proc.returncode}): {detail[0][:200]}") from None
        if not isinstance(result, dict):
            raise LLMError("Claude Code returned unexpected output")
        if result.get("is_error") or proc.returncode != 0:
            message = str(result.get("result") or result.get("subtype") or "unknown error")
            lowered = message.lower()
            if any(word in lowered for word in ("login", "auth", "credential", "api key", "token")):
                message += (
                    " – set CLAUDE_CODE_OAUTH_TOKEN (run `claude setup-token`) or ANTHROPIC_API_KEY"
                )
            raise LLMError(f"Claude Code error: {message[:300]}")
        output = result.get("structured_output")
        if not isinstance(output, dict):
            raise LLMError("Claude Code returned no structured output")
        log.debug(
            "Claude Code call: %s turns, est. cost $%s",
            result.get("num_turns"), result.get("total_cost_usd"),
        )
        return output
