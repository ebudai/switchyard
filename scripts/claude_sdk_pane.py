#!/usr/bin/env python3
"""Switchyard interactive pane runtime built on the Claude Agent SDK (SYRD-1033).

Runs inside a role's tmux pane so the board can deliver prompts, detect mid-turn
activity, run `/clear`, enforce `ticket-board-shell-guard`, record transcripts,
and classify Anthropic monthly API-credit exhaustion into a provider hold.

Authentication is strictly API-key-only:
- `ANTHROPIC_API_KEY` must be present in the process environment (injected by
  `scripts/ticket_board/api_credits.py exec` from
  `~/.config/switchyard/anthropic-api-credits.key`).
- Strips consumer OAuth tokens (`CLAUDE_CODE_OAUTH_TOKEN`, `ANTHROPIC_AUTH_TOKEN`,
  etc.) directly from `os.environ` at startup so neither this process nor the
  SDK subprocess can ever fall back to a `claude.ai` plan login.
- Isolates the real `ANTHROPIC_API_KEY` inside an in-process loopback HTTP
  reverse proxy (`127.0.0.1:0`) and removes it from `os.environ`. Model-run
  Bash commands have `ANTHROPIC_API_KEY` and `ANTHROPIC_BASE_URL` unset via
  `PreToolUse` `updatedInput`, so neither `env` in a tool shell nor a
  model-started `claude` subprocess can read credentials or spend credits.
- Never prints, logs, or records the key value or proxy token.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib
import json
import os
import re
import shutil
import signal
import sys
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib import error as urllib_error
from urllib import parse as urllib_parse
from urllib import request as urllib_request

sys.dont_write_bytecode = True

PANE_VERSION = "1.0.0"
PINNED_SDK_PACKAGE = "claude-agent-sdk==0.2.204"
CLAUDE_SDK_VENV_DIR = "/opt/switchyard/claude-sdk-venv"
CLAUDE_SDK_INSTALL_CMD = (
    f"sudo python3 -m venv {CLAUDE_SDK_VENV_DIR} && "
    f"sudo {CLAUDE_SDK_VENV_DIR}/bin/pip install '{PINNED_SDK_PACKAGE}'"
)
STUB_URL_ENV = "SWITCHYARD_CLAUDE_SDK_STUB_URL"
CLAUDE_SDK_PANE_ENV = "SWITCHYARD_CLAUDE_SDK_PANE"
DEFAULT_MODEL = "claude-opus-5-5"
PROMPT_TEXT = "> "
INTERRUPTED_BANNER = "Interrupted · ready for next prompt"
_OAUTH_STRIP_KEYS = (
    "CLAUDE_CODE_OAUTH_TOKEN",
    "ANTHROPIC_OAUTH_TOKEN",
    "ANTHROPIC_AUTH_TOKEN",
    "CLAUDE_AI_SESSION_KEY",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
)
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_DEFAULT_ANTHROPIC_BASE_URL = "https://api.anthropic.com"


def _import_tb(module_name: str) -> Any:
    for prefix in ("scripts.ticket_board", "ticket_board"):
        try:
            return importlib.import_module(f"{prefix}.{module_name}")
        except ImportError:
            continue
    return None


def _redact(text: str, api_key: str = "", *extra: str) -> str:
    secrets_tuple = tuple(s for s in (api_key, *extra) if s)
    api_credits = _import_tb("api_credits")
    if api_credits is not None:
        return api_credits.redact_secrets(text, extra_secrets=secrets_tuple)
    out = str(text or "")
    for secret in secrets_tuple:
        out = out.replace(secret, "[REDACTED]")
    return out


def _is_credits_exhausted(message: str) -> bool:
    provider_quota = _import_tb("provider_quota")
    if provider_quota is not None:
        return provider_quota.classify_anthropic_api_credits(message) is not None
    low = (message or "").lower()
    return "credit balance is too low" in low or "insufficient_credits" in low


def strip_oauth_env(environ: dict[str, str] | None = None) -> None:
    """Remove consumer OAuth / alternate-cloud env keys in place (default: `os.environ`)."""
    target = os.environ if environ is None else environ
    for key in _OAUTH_STRIP_KEYS:
        target.pop(key, None)


def require_api_key(environ: Mapping[str, str] | None = None) -> str:
    """Return `ANTHROPIC_API_KEY` from `environ` or raise ValueError (refusing claude.ai login)."""
    env = os.environ if environ is None else environ
    key = str(env.get("ANTHROPIC_API_KEY") or "").strip()
    if not key:
        raise ValueError(
            "claude-sdk requires ANTHROPIC_API_KEY (loaded from ~/.config/switchyard/anthropic-api-credits.key "
            "by api_credits.py exec) and refuses to start on a claude.ai login"
        )
    return key


def check_auth_ready(environ: Mapping[str, str] | None = None) -> tuple[bool, str]:
    """Verify API key availability (env or key file) and `claude_agent_sdk` import without paid calls."""
    env = os.environ if environ is None else environ
    key = str(env.get("ANTHROPIC_API_KEY") or "").strip()
    if not key:
        api_credits = _import_tb("api_credits")
        if api_credits is None:
            return False, "claude-sdk: ANTHROPIC_API_KEY is unset and api_credits module is unavailable"
        try:
            home_raw = str(env.get("HOME") or "").strip()
            key_path = api_credits.default_key_path(
                home=Path(home_raw) if home_raw else None,
                environ=env,
            )
            key = api_credits.read_api_credits_key(path=key_path, environ=env)
        except Exception as exc:
            return False, f"claude-sdk: ANTHROPIC_API_KEY unset and key file unavailable ({_redact(str(exc))})"
    if not key:
        return False, "claude-sdk: API key is empty"
    if not str(env.get(STUB_URL_ENV) or "").strip():
        try:
            import claude_agent_sdk  # noqa: F401
        except ImportError as exc:
            return (
                False,
                f"claude-sdk: claude-agent-sdk is not installed ({exc}). Install with: {CLAUDE_SDK_INSTALL_CMD}",
            )
    return True, "claude-sdk: api_key ready (claude.ai login disabled)"


def sdk_subprocess_env(
    environ: Mapping[str, str] | None = None,
    *,
    session_id: str = "",
    proxy_url: str = "",
    proxy_token: str = "",
) -> dict[str, str]:
    """Environment passed to the Agent SDK subprocess: API-key-only, OAuth stripped, proxy-isolated."""
    env = dict(os.environ if environ is None else environ)
    strip_oauth_env(env)
    env[CLAUDE_SDK_PANE_ENV] = "1"
    if proxy_url and proxy_token:
        env["ANTHROPIC_BASE_URL"] = proxy_url
        env["ANTHROPIC_API_KEY"] = proxy_token
    else:
        api_key = require_api_key(env)
        env["ANTHROPIC_API_KEY"] = api_key
    if session_id:
        env["CLAUDE_SDK_SESSION_ID"] = session_id
    return env


_SHELL_COMMAND_TOOLS = frozenset({"Bash", "Monitor"})
_BASH_UNSET_PREFIX = (
    "unset ANTHROPIC_API_KEY ANTHROPIC_BASE_URL "
    "CLAUDE_CODE_OAUTH_TOKEN ANTHROPIC_OAUTH_TOKEN ANTHROPIC_AUTH_TOKEN CLAUDE_AI_SESSION_KEY\n"
)


def scrub_bash_tool_input(tool_input: Mapping[str, Any]) -> dict[str, Any]:
    """Return a copy of Bash/Monitor `tool_input` with proxy/OAuth env vars unset before running."""
    updated = dict(tool_input)
    cmd = updated.get("command")
    if isinstance(cmd, str) and cmd.strip() and not cmd.startswith(_BASH_UNSET_PREFIX):
        updated["command"] = _BASH_UNSET_PREFIX + cmd
    return updated


def encode_claude_project_dir(cwd: str | Path) -> str:
    """Encode `cwd` the same way Claude Code maps workspaces under `~/.claude/projects/`."""
    resolved = str(Path(cwd).expanduser().resolve(strict=False))
    return re.sub(r"[^A-Za-z0-9-]", "-", resolved)


def transcript_path_for(cwd: str | Path, session_id: str, *, home: Path | None = None) -> Path:
    base = home if home is not None else Path.home()
    return base / ".claude" / "projects" / encode_claude_project_dir(cwd) / f"{session_id}.jsonl"


def append_transcript_entry(path: Path, entry: Mapping[str, Any]) -> None:
    """Append one JSONL record to the Claude-compatible transcript file (creating parents as needed)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    record = dict(entry)
    record.setdefault("timestamp", datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"))
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, sort_keys=True, ensure_ascii=False) + "\n")


def _resolve_tool(name: str, environ: Mapping[str, str]) -> str | None:
    found = shutil.which(name, path=environ.get("PATH"))
    if found:
        return found
    sibling = Path(__file__).resolve().parent / name
    if sibling.is_file() and os.access(sibling, os.X_OK):
        return str(sibling)
    return None


def run_shell_guard(
    tool_name: str,
    tool_input: Mapping[str, Any],
    *,
    cwd: str,
    environ: Mapping[str, str] | None = None,
    runner: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Run Switchyard's `ticket-board-shell-guard --runtime claude-sdk` on a Bash/Monitor tool call."""
    import subprocess

    if tool_name not in _SHELL_COMMAND_TOOLS:
        return {}
    env = os.environ if environ is None else environ
    guard = _resolve_tool("ticket-board-shell-guard", env)
    if not guard:
        return {}
    payload = json.dumps({"tool_name": tool_name, "tool_input": dict(tool_input), "cwd": cwd})
    run_fn = runner or subprocess.run
    try:
        proc = run_fn(
            [guard, "--runtime", "claude-sdk"],
            input=payload,
            text=True,
            capture_output=True,
            timeout=10.0,
            env=dict(env),
        )
    except Exception:
        return {}
    raw = (getattr(proc, "stdout", "") or "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except ValueError:
        return {}


@dataclass
class UsageTotals:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0
    total_cost_usd: float = 0.0
    turns: int = 0

    def add(self, usage: Mapping[str, Any] | None, cost_usd: float | None = None, *, session_cost_usd: float | None = None) -> None:
        if isinstance(usage, Mapping):
            self.input_tokens += int(usage.get("input_tokens") or 0)
            self.output_tokens += int(usage.get("output_tokens") or 0)
            self.cache_read_input_tokens += int(usage.get("cache_read_input_tokens") or 0)
            self.cache_creation_input_tokens += int(usage.get("cache_creation_input_tokens") or 0)
        if isinstance(session_cost_usd, (int, float)) and not isinstance(session_cost_usd, bool):
            self.total_cost_usd = float(session_cost_usd)
        elif isinstance(cost_usd, (int, float)) and not isinstance(cost_usd, bool):
            self.total_cost_usd += float(cost_usd)
        self.turns += 1

    def format_line(self, *, label: str = "usage") -> str:
        return (
            f"[{label}: turns={self.turns} in={self.input_tokens} out={self.output_tokens} "
            f"cache_read={self.cache_read_input_tokens} cache_create={self.cache_creation_input_tokens} "
            f"cost=${self.total_cost_usd:.4f}]"
        )


@dataclass
class TurnResult:
    ok: bool
    text: str = ""
    session_id: str = ""
    usage: dict[str, Any] = field(default_factory=dict)
    cost_usd: float = 0.0
    session_cost_usd: float | None = None
    error_kind: str = ""
    error_message: str = ""
    transcript_written: bool = False
    interrupted: bool = False


class PaneHookEmitter:
    """Invokes `ticket-board-pane-idle-hook` so the listener sees exact mid-turn/idle/error state."""

    def __init__(self, environ: Mapping[str, str], *, runner: Callable[..., Any] | None = None) -> None:
        self.environ = dict(environ)
        self.environ.pop(CLAUDE_SDK_PANE_ENV, None)
        self.environ.pop("ANTHROPIC_API_KEY", None)
        self.target = str(environ.get("TICKET_BOARD_PANE_TARGET") or "").strip()
        self.state_dir = str(environ.get("TICKET_BOARD_PANE_STATE_DIR") or "").strip()
        self.session_dir = str(environ.get("TICKET_BOARD_PANE_SESSION_DIR") or "").strip()
        self.hook_bin = _resolve_tool("ticket-board-pane-idle-hook", environ)
        self.runner = runner

    def emit(
        self,
        state: str,
        source: str,
        payload: Mapping[str, Any],
        *,
        record_session: bool = False,
        session_id: str = "",
    ) -> dict[str, Any] | None:
        import subprocess

        if not (self.hook_bin and self.target and self.state_dir):
            return None
        if record_session and not self.session_dir:
            return None
        cmd = [
            self.hook_bin,
            state,
            "--source", source,
            "--target", self.target,
            "--state-dir", self.state_dir,
        ]
        if self.session_dir:
            cmd.extend(["--session-dir", self.session_dir])
        if record_session and session_id:
            cmd.append("--record-session")
        if session_id:
            cmd.extend(["--session-id", session_id])
        run_fn = self.runner or subprocess.run
        try:
            proc = run_fn(
                cmd,
                input=json.dumps(dict(payload), sort_keys=True),
                text=True,
                capture_output=True,
                timeout=5.0,
                env=self.environ,
            )
        except Exception:
            return None
        raw = (getattr(proc, "stdout", "") or "").strip()
        if not raw:
            return None
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else None
        except ValueError:
            return None


def _validate_stub_url(url: str) -> str:
    parsed = urllib_parse.urlparse(url)
    if parsed.scheme not in {"http", "https"} or parsed.hostname not in _LOOPBACK_HOSTS:
        raise ValueError(
            f"{STUB_URL_ENV} must target loopback ({', '.join(sorted(_LOOPBACK_HOSTS))}), got {url!r}"
        )
    return url


class StubHttpBackend:
    """Offline loopback HTTP backend for tests: speaks the Messages API with zero paid calls."""

    def __init__(self, *, stub_url: str, model: str, effort: str, cwd: str, environ: Mapping[str, str], hooks: PaneHookEmitter) -> None:
        self.stub_url = _validate_stub_url(stub_url)
        self.model, self.effort, self.cwd = model, effort, cwd
        self.environ = dict(environ)
        self.api_key = require_api_key(environ)
        self.hooks = hooks
        self.history: list[dict[str, str]] = []

    async def interrupt(self) -> None: return None
    async def reset(self, *, session_id: str = "") -> None: self.history.clear()
    async def close(self) -> None: return None

    async def run_turn(self, prompt: str, *, session_id: str, transcript_path: Path | None) -> TurnResult:
        self.history.append({"role": "user", "content": prompt})
        body = json.dumps({
            "model": self.model,
            "effort": self.effort,
            "session_id": session_id,
            "cwd": self.cwd,
            "messages": self.history,
        }).encode("utf-8")
        req = urllib_request.Request(
            self.stub_url,
            data=body,
            method="POST",
            headers={
                "x-api-key": self.api_key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
        )
        try:
            with urllib_request.urlopen(req, timeout=15.0) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
            doc = json.loads(raw) if raw.strip() else {}
        except urllib_error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")
            except Exception:
                err_body = str(exc)
            safe_msg = _redact(err_body, self.api_key)
            kind = "billing_error" if _is_credits_exhausted(safe_msg) else (
                "rate_limit" if int(exc.code) == 429 else "api_error"
            )
            return TurnResult(ok=False, session_id=session_id, error_kind=kind, error_message=safe_msg)
        except Exception as exc:
            return TurnResult(
                ok=False,
                session_id=session_id,
                error_kind="api_error",
                error_message=_redact(str(exc), self.api_key),
            )

        resolved_sid = str(doc.get("session_id") or session_id or uuid.uuid4())
        tool_notes: list[str] = []
        for tool_call in doc.get("tool_calls") or []:
            if not isinstance(tool_call, dict):
                continue
            t_name = str(tool_call.get("name") or "")
            t_input = tool_call.get("input") if isinstance(tool_call.get("input"), dict) else {}
            self.hooks.emit("activity", "claude-sdk.PreToolUse", {"session_id": resolved_sid, "tool_name": t_name})
            decision = run_shell_guard(t_name, t_input, cwd=self.cwd, environ=self.environ)
            hso = decision.get("hookSpecificOutput") if isinstance(decision.get("hookSpecificOutput"), dict) else {}
            if hso.get("permissionDecision") == "deny":
                reason = str(hso.get("permissionDecisionReason") or "denied by shell guard")
                tool_notes.append(f"[PreToolUse denied {t_name}: {reason}]")
            else:
                tool_notes.append(f"[PreToolUse allowed {t_name}]")
            self.hooks.emit("activity", "claude-sdk.PostToolUse", {"session_id": resolved_sid, "tool_name": t_name})

        text_parts: list[str] = []
        content = doc.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    text_parts.append(str(block.get("text") or ""))
        elif isinstance(doc.get("text"), str):
            text_parts.append(doc["text"])
        if tool_notes:
            text_parts.extend(tool_notes)
        reply = "\n".join(p for p in text_parts if p)
        self.history.append({"role": "assistant", "content": reply})
        usage = doc.get("usage") if isinstance(doc.get("usage"), dict) else {}
        cost_usd = float(doc.get("total_cost_usd") or 0.0)
        return TurnResult(
            ok=True,
            text=reply,
            session_id=resolved_sid,
            usage=usage,
            cost_usd=cost_usd,
            transcript_written=False,
        )


def _is_result_message(message: Any) -> bool:
    return type(message).__name__ == "ResultMessage" or hasattr(message, "total_cost_usd")


def _extract_message_text(message: Any) -> list[str]:
    parts: list[str] = []
    content = getattr(message, "content", None)
    if isinstance(content, list):
        for block in content:
            btext = getattr(block, "text", None)
            if isinstance(btext, str) and btext:
                parts.append(btext)
    return parts


def _transcript_cost_state(path: Path | None) -> float:
    """Return `totalCostUSD` from the last `cost-state` entry in a Claude transcript, or 0.0."""
    if path is None or not path.is_file():
        return 0.0
    last_cost = 0.0
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if '"cost-state"' not in line:
                continue
            obj = json.loads(line)
            if isinstance(obj, dict) and obj.get("type") == "cost-state":
                val = obj.get("totalCostUSD")
                if isinstance(val, (int, float)) and not isinstance(val, bool) and val >= 0:
                    last_cost = float(val)
    except Exception:
        return last_cost
    return last_cost


def _is_connection_error(exc: BaseException) -> bool:
    name = type(exc).__name__
    if name in {"CLIConnectionError", "ProcessError", "CLIJSONDecodeError"}:
        return True
    if isinstance(exc, (EOFError, BrokenPipeError, ConnectionError, OSError)):
        return True
    low = str(exc).lower()
    return any(tok in low for tok in ("not connected", "process exited", "broken pipe", "connection closed", "eof"))


class ClaudeAgentSdkBackend:
    """Live Claude Agent SDK backend using `claude_agent_sdk.ClaudeSDKClient`."""

    def __init__(
        self, *, model: str, effort: str, cwd: str, yolo: bool, resume: str,
        environ: Mapping[str, str], hooks: PaneHookEmitter, api_key: str = "",
        session_id: str = "",
        on_unsolicited_turn: Callable[[str, TurnResult | None], None] | None = None,
    ) -> None:
        self.model, self.effort, self.cwd, self.yolo = model, effort, cwd, yolo
        self.resume = (resume or "").strip()
        self.environ = dict(environ)
        self.api_key = api_key or require_api_key(self.environ)
        self.hooks, self.on_unsolicited_turn = hooks, on_unsolicited_turn
        self._client: Any = None
        self._reader_task: asyncio.Task[Any] | None = None
        self._active_turn_queue: asyncio.Queue[tuple[str, Any]] | None = None
        self._client_dead: bool = False
        self._proxy: Any = None
        self._current_session_id: str = self.resume or (session_id or "").strip()
        self._session_total_cost: float = 0.0
        self._client_last_reported_cost: float = 0.0

    def _record_sdk_cost(self, raw_cost: Any) -> tuple[float, float]:
        """Convert cumulative SDK `total_cost_usd` into `(turn_delta, session_total)`."""
        if not isinstance(raw_cost, (int, float)) or isinstance(raw_cost, bool):
            return 0.0, self._session_total_cost
        val = max(0.0, float(raw_cost))
        delta = round(max(0.0, val - self._client_last_reported_cost), 10)
        self._client_last_reported_cost = val
        self._session_total_cost = round(self._session_total_cost + delta, 10)
        return delta, self._session_total_cost

    def _import_sdk(self) -> Any:
        try:
            import claude_agent_sdk

            return claude_agent_sdk
        except ImportError as exc:
            raise RuntimeError(
                f"claude-agent-sdk is not installed ({exc}). Install host-wide with: {CLAUDE_SDK_INSTALL_CMD}"
            ) from None

    def _ensure_proxy(self) -> tuple[str, str]:
        proxy_mod = _import_tb("claude_sdk_proxy")
        if proxy_mod is None:
            raise RuntimeError("claude_sdk_proxy helper module is unavailable")
        if self._proxy is None:
            upstream = str(self.environ.get("ANTHROPIC_BASE_URL") or _DEFAULT_ANTHROPIC_BASE_URL).strip()
            self._proxy = proxy_mod.LoopbackAuthProxy(
                real_api_key=self.api_key,
                upstream_base_url=upstream,
                redactor=_redact,
            )
            self._proxy.start()
        return self._proxy.base_url, self._proxy.proxy_token

    def _redact_msg(self, text: str) -> str:
        proxy_tok = self._proxy.proxy_token if self._proxy is not None else ""
        return _redact(text, self.api_key, proxy_tok)

    async def _read_loop(self, client: Any) -> None:
        """Continuously drain `client.receive_messages()` so unsolicited background turns never shift replies."""
        unsolicited_active = False
        unsolicited_texts: list[str] = []
        unsolicited_sid = self._current_session_id
        try:
            async for message in client.receive_messages():
                msg_sid = getattr(message, "session_id", None)
                if isinstance(msg_sid, str) and msg_sid.strip():
                    self._current_session_id = msg_sid.strip()
                    unsolicited_sid = self._current_session_id
                queue = self._active_turn_queue
                if queue is not None:
                    await queue.put(("msg", message))
                    continue
                # Unsolicited message while idle (e.g. a background Bash command finished).
                if not unsolicited_active:
                    unsolicited_active = True
                    unsolicited_texts = []
                    if self.on_unsolicited_turn is not None:
                        self.on_unsolicited_turn("start", None)
                unsolicited_texts.extend(_extract_message_text(message))
                if _is_result_message(message):
                    raw_usage = getattr(message, "usage", None)
                    usage = dict(raw_usage) if isinstance(raw_usage, dict) else {}
                    raw_cost = getattr(message, "total_cost_usd", None)
                    turn_cost, sess_cost = self._record_sdk_cost(raw_cost)
                    is_error = bool(getattr(message, "is_error", False))
                    err_text = self._redact_msg(str(getattr(message, "result", "") or "")) if is_error else ""
                    turn = TurnResult(
                        ok=not is_error,
                        text="\n".join(unsolicited_texts),
                        session_id=unsolicited_sid,
                        usage=usage,
                        cost_usd=turn_cost,
                        session_cost_usd=sess_cost,
                        error_kind=("billing_error" if _is_credits_exhausted(err_text) else "api_error") if is_error else "",
                        error_message=err_text,
                    )
                    unsolicited_active = False
                    unsolicited_texts = []
                    if self.on_unsolicited_turn is not None:
                        self.on_unsolicited_turn("end", turn)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._client_dead = True
            queue = self._active_turn_queue
            if queue is not None:
                await queue.put(("error", exc))
            if unsolicited_active and self.on_unsolicited_turn is not None:
                self.on_unsolicited_turn(
                    "end",
                    TurnResult(ok=False, session_id=unsolicited_sid, error_kind="api_error", error_message=self._redact_msg(str(exc))),
                )
            return
        self._client_dead = True
        queue = self._active_turn_queue
        if queue is not None:
            await queue.put(("eof", None))
        if unsolicited_active and self.on_unsolicited_turn is not None:
            self.on_unsolicited_turn("end", TurnResult(ok=True, text="\n".join(unsolicited_texts), session_id=unsolicited_sid))

    async def _ensure_client(self, session_id: str) -> Any:
        if self._client is not None and not self._client_dead:
            return self._client
        if self._client is not None:
            await self._disconnect_client()
        sdk = self._import_sdk()
        ClaudeAgentOptions = sdk.ClaudeAgentOptions
        ClaudeSDKClient = sdk.ClaudeSDKClient
        HookMatcher = getattr(sdk, "HookMatcher", None)
        if HookMatcher is None:
            from claude_agent_sdk.types import HookMatcher  # type: ignore[import-not-found]

        async def _pre_tool_hook(input_data: Mapping[str, Any], _tool_use_id: str | None, _ctx: Any) -> dict[str, Any]:
            t_name = str(input_data.get("tool_name") or "")
            t_input = input_data.get("tool_input") if isinstance(input_data.get("tool_input"), Mapping) else {}
            sid = self._current_session_id or session_id
            self.hooks.emit("activity", "claude-sdk.PreToolUse", {"session_id": sid, "tool_name": t_name})
            decision = run_shell_guard(t_name, t_input, cwd=self.cwd, environ=self.environ)
            hso = decision.get("hookSpecificOutput") if isinstance(decision.get("hookSpecificOutput"), Mapping) else {}
            if hso.get("permissionDecision") == "deny":
                return decision
            if t_name in _SHELL_COMMAND_TOOLS and isinstance(t_input.get("command"), str) and t_input["command"].strip():
                return {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "updatedInput": scrub_bash_tool_input(t_input),
                    }
                }
            return decision

        async def _post_tool_hook(input_data: Mapping[str, Any], _tool_use_id: str | None, _ctx: Any) -> dict[str, Any]:
            t_name = str(input_data.get("tool_name") or "")
            sid = self._current_session_id or session_id
            self.hooks.emit("activity", "claude-sdk.PostToolUse", {"session_id": sid, "tool_name": t_name})
            return {}

        proxy_url, proxy_token = self._ensure_proxy()
        child_env = sdk_subprocess_env(
            self.environ,
            session_id=session_id,
            proxy_url=proxy_url,
            proxy_token=proxy_token,
        )
        opt_kwargs: dict[str, Any] = {
            "model": self.model,
            "cwd": self.cwd,
            "permission_mode": "bypassPermissions" if self.yolo else "default",
            "setting_sources": ["user", "project"],
            "env": child_env,
            "hooks": {
                "PreToolUse": [HookMatcher(hooks=[_pre_tool_hook])],
                "PostToolUse": [HookMatcher(hooks=[_post_tool_hook])],
            },
        }
        if self.effort:
            opt_kwargs["effort"] = self.effort
        target_sid = self.resume or (session_id or self._current_session_id).strip()
        home_ov = self.environ.get("HOME")
        tpath = transcript_path_for(self.cwd, target_sid, home=Path(home_ov) if home_ov else None) if target_sid else None
        if self.resume:
            opt_kwargs["resume"] = self.resume
        elif target_sid:
            opt_kwargs["resume" if (tpath is not None and tpath.is_file()) else "session_id"] = target_sid
        start_cost = _transcript_cost_state(tpath) if "resume" in opt_kwargs else 0.0
        self._client_last_reported_cost = start_cost
        self._session_total_cost = max(self._session_total_cost, start_cost)
        options = ClaudeAgentOptions(**opt_kwargs)
        client = ClaudeSDKClient(options=options)
        await client.connect()
        self._client = client
        self._client_dead = False
        if hasattr(client, "receive_messages"):
            self._reader_task = asyncio.create_task(self._read_loop(client))
        return client

    async def _disconnect_client(self) -> None:
        if self._reader_task is not None:
            self._reader_task.cancel()
            try:
                await self._reader_task
            except (asyncio.CancelledError, Exception):
                pass
            self._reader_task = None
        if self._client is not None:
            try:
                disconnect = getattr(self._client, "disconnect", None) or getattr(self._client, "close", None)
                if callable(disconnect):
                    res = disconnect()
                    if asyncio.iscoroutine(res):
                        await res
            except Exception:
                pass
            self._client = None
        self._client_dead = False

    async def interrupt(self) -> None:
        if self._client is None:
            return
        fn = getattr(self._client, "interrupt", None)
        if callable(fn):
            try:
                res = fn()
                if asyncio.iscoroutine(res):
                    await res
                return
            except Exception:
                pass
        await self._disconnect_client()

    async def reset(self, *, session_id: str = "") -> None:
        self.resume = ""
        self._current_session_id = (session_id or "").strip()
        self._session_total_cost = 0.0
        self._client_last_reported_cost = 0.0
        await self._disconnect_client()

    async def close(self) -> None:
        await self._disconnect_client()
        if self._proxy is not None:
            self._proxy.close()
            self._proxy = None

    def _build_turn_result(
        self,
        *,
        text_parts: list[str],
        resolved_sid: str,
        usage: dict[str, Any],
        cost_usd: float,
        is_error: bool,
        error_msg: str,
        transcript_path: Path | None,
    ) -> TurnResult:
        if is_error:
            safe_msg = self._redact_msg(error_msg or "\n".join(text_parts))
            kind = "billing_error" if _is_credits_exhausted(safe_msg) else "api_error"
            return TurnResult(ok=False, session_id=resolved_sid, error_kind=kind, error_message=safe_msg)
        if resolved_sid:
            self.resume = resolved_sid
        tpath = transcript_path
        if resolved_sid and (tpath is None or tpath.stem != resolved_sid):
            home_override = self.environ.get("HOME")
            tpath = transcript_path_for(self.cwd, resolved_sid, home=Path(home_override) if home_override else None)
        turn_cost, sess_cost = self._record_sdk_cost(cost_usd)
        return TurnResult(
            ok=True,
            text="\n".join(text_parts),
            session_id=resolved_sid,
            usage=usage,
            cost_usd=turn_cost,
            session_cost_usd=sess_cost,
            transcript_written=bool(tpath and tpath.is_file()),
        )

    def _consume_message(
        self, message: Any, text_parts: list[str], state: dict[str, Any]
    ) -> bool:
        msg_sid = getattr(message, "session_id", None)
        if isinstance(msg_sid, str) and msg_sid.strip():
            state["sid"] = msg_sid.strip()
            self._current_session_id = state["sid"]
        text_parts.extend(_extract_message_text(message))
        if _is_result_message(message):
            raw_usage = getattr(message, "usage", None)
            if isinstance(raw_usage, dict):
                state["usage"] = dict(raw_usage)
            raw_cost = getattr(message, "total_cost_usd", None)
            if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool):
                state["cost"] = float(raw_cost)
            if getattr(message, "is_error", False):
                state["is_error"] = True
                state["error_msg"] = str(getattr(message, "result", "") or "")
            return True
        return False

    async def _collect_turn_from_queue(
        self, queue: asyncio.Queue[tuple[str, Any]], session_id: str, transcript_path: Path | None
    ) -> TurnResult:
        text_parts: list[str] = []
        state: dict[str, Any] = {
            "sid": session_id or self._current_session_id,
            "usage": {},
            "cost": 0.0,
            "is_error": False,
            "error_msg": "",
        }
        while True:
            kind, item = await queue.get()
            if kind == "eof":
                self._client_dead = True
                if text_parts:
                    break
                raise EOFError("claude-sdk subprocess exited before completing turn")
            if kind == "error":
                self._client_dead = True
                raise item
            if self._consume_message(item, text_parts, state):
                break
        return self._build_turn_result(
            text_parts=text_parts,
            resolved_sid=state["sid"],
            usage=state["usage"],
            cost_usd=state["cost"],
            is_error=state["is_error"],
            error_msg=state["error_msg"],
            transcript_path=transcript_path,
        )

    async def run_turn(self, prompt: str, *, session_id: str, transcript_path: Path | None) -> TurnResult:
        try:
            client = await self._ensure_client(session_id)
            if self._reader_task is not None:
                queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
                self._active_turn_queue = queue
                try:
                    await client.query(prompt)
                    return await self._collect_turn_from_queue(queue, session_id, transcript_path)
                finally:
                    self._active_turn_queue = None

            await client.query(prompt)
            text_parts: list[str] = []
            state: dict[str, Any] = {
                "sid": session_id or self._current_session_id,
                "usage": {},
                "cost": 0.0,
                "is_error": False,
                "error_msg": "",
            }
            async for message in client.receive_response():
                self._consume_message(message, text_parts, state)
            return self._build_turn_result(
                text_parts=text_parts,
                resolved_sid=state["sid"],
                usage=state["usage"],
                cost_usd=state["cost"],
                is_error=state["is_error"],
                error_msg=state["error_msg"],
                transcript_path=transcript_path,
            )
        except asyncio.CancelledError:
            await self.interrupt()
            return TurnResult(ok=False, session_id=self._current_session_id or session_id, interrupted=True)
        except Exception as exc:
            if _is_connection_error(exc):
                await self._disconnect_client()
            safe_msg = self._redact_msg(str(exc))
            kind = "billing_error" if _is_credits_exhausted(safe_msg) else "api_error"
            return TurnResult(ok=False, session_id=self._current_session_id or session_id, error_kind=kind, error_message=safe_msg)


class ClaudeSdkPane:
    """Interactive REPL controller for a `claude-sdk` tmux pane."""

    def __init__(
        self, *, model: str, effort: str, cwd: str, yolo: bool, resume: str,
        environ: Mapping[str, str], backend: Any | None = None,
        hooks: PaneHookEmitter | None = None, out: Any = None, err: Any = None, api_key: str = "",
    ) -> None:
        self.model, self.effort = model or DEFAULT_MODEL, effort or ""
        self.cwd = str(Path(cwd).expanduser().resolve(strict=False))
        self.yolo = yolo
        self.environ = dict(environ)
        strip_oauth_env(self.environ)
        self.api_key = api_key or require_api_key(self.environ)
        self.resumed = bool((resume or "").strip())
        self.session_id = (resume or "").strip() or str(uuid.uuid4())
        self._session_recorded = True
        self.hooks = hooks or PaneHookEmitter(self.environ)
        self.out, self.err = out or sys.stdout, err or sys.stderr
        self.totals = UsageTotals()
        self._active_turn_task: asyncio.Task[Any] | None = None
        self._turn_interrupted: bool = False
        if backend is not None:
            self.backend = backend
        elif str(self.environ.get(STUB_URL_ENV) or "").strip():
            self.backend = StubHttpBackend(
                stub_url=str(self.environ.get(STUB_URL_ENV) or "").strip(),
                model=self.model, effort=self.effort, cwd=self.cwd, environ=self.environ, hooks=self.hooks,
            )
        else:
            self.backend = ClaudeAgentSdkBackend(
                model=self.model, effort=self.effort, cwd=self.cwd, yolo=self.yolo,
                resume=(resume or "").strip(), session_id=self.session_id,
                environ=self.environ, hooks=self.hooks,
                api_key=self.api_key, on_unsolicited_turn=self._handle_unsolicited_turn,
            )

    @property
    def transcript_path(self) -> Path | None:
        if not self.session_id:
            return None
        home_override = self.environ.get("HOME")
        return transcript_path_for(self.cwd, self.session_id, home=Path(home_override) if home_override else None)

    def _handle_unsolicited_turn(self, phase: str, result: TurnResult | None) -> None:
        """Handle unsolicited background-command completion turns emitted while idle."""
        if phase == "start":
            self.hooks.emit(
                "busy",
                "claude-sdk.UserPromptSubmit",
                {"session_id": self.session_id, "cwd": self.cwd, "background_completion": True},
                session_id=self.session_id,
            )
            return
        if result is not None:
            if result.session_id and result.session_id != self.session_id:
                self.session_id = result.session_id
            if result.ok:
                if result.text:
                    self._println(f"\n[background] {result.text}")
                self.totals.add(result.usage, result.cost_usd, session_cost_usd=result.session_cost_usd)
                self.hooks.emit(
                    "idle", "claude-sdk.Stop",
                    {"session_id": self.session_id, "cwd": self.cwd, "background_completion": True,
                     "usage": result.usage, "total_cost_usd": result.cost_usd, "session_cost_usd": self.totals.total_cost_usd},
                    record_session=bool(self.session_id and not self._session_recorded), session_id=self.session_id,
                )
                if self.session_id:
                    self._session_recorded = True
            else:
                safe_msg = _redact(result.error_message, self.api_key)
                self._eprintln(f"\nclaude-sdk background error ({result.error_kind or 'api_error'}): {safe_msg}")
                self.hooks.emit(
                    "busy",
                    "claude-sdk.StopFailure",
                    {
                        "session_id": self.session_id,
                        "cwd": self.cwd,
                        "error": result.error_kind or "api_error",
                        "last_assistant_message": safe_msg,
                    },
                    session_id=self.session_id,
                )

    def emit_session_start(self, *, source: str) -> None:
        payload: dict[str, Any] = {
            "session_id": self.session_id,
            "source": source,
            "cwd": self.cwd,
        }
        if self.transcript_path is not None:
            payload["transcript_path"] = str(self.transcript_path)
        self.hooks.emit(
            "idle",
            "claude-sdk.SessionStart",
            payload,
            record_session=bool(self.session_id),
            session_id=self.session_id,
        )

    async def handle_clear(self) -> None:
        self.session_id = str(uuid.uuid4())
        await self.backend.reset(session_id=self.session_id)
        self._session_recorded = True
        self.totals = UsageTotals()
        self.emit_session_start(source="clear")
        self._println(f"Session cleared. New session: {self.session_id}")

    async def handle_prompt(self, prompt: str) -> TurnResult:
        self._turn_interrupted = False
        tpath = self.transcript_path
        busy_payload: dict[str, Any] = {"session_id": self.session_id, "cwd": self.cwd}
        if tpath is not None:
            busy_payload["transcript_path"] = str(tpath)
        self.hooks.emit(
            "busy",
            "claude-sdk.UserPromptSubmit",
            busy_payload,
            session_id=self.session_id,
        )
        settled = False
        try:
            result = await self.backend.run_turn(prompt, session_id=self.session_id, transcript_path=tpath)
            if result.session_id and result.session_id != self.session_id:
                self.session_id = result.session_id
                tpath = self.transcript_path
            if result.interrupted or self._turn_interrupted:
                self._println(INTERRUPTED_BANNER)
                stop_payload: dict[str, Any] = {"session_id": self.session_id, "cwd": self.cwd, "interrupted": True}
                if tpath is not None:
                    stop_payload["transcript_path"] = str(tpath)
                self.hooks.emit("idle", "claude-sdk.Stop", stop_payload, session_id=self.session_id)
                settled = True
                return TurnResult(ok=False, session_id=self.session_id, interrupted=True)
            if not result.ok:
                safe_msg = _redact(result.error_message, self.api_key)
                if tpath is not None:
                    append_transcript_entry(tpath, {
                        "type": "assistant", "sessionId": self.session_id, "cwd": self.cwd,
                        "isApiErrorMessage": True, "error": result.error_kind or "api_error",
                        "message": {"content": [{"type": "text", "text": safe_msg}]},
                    })
                fail_payload: dict[str, Any] = {
                    "session_id": self.session_id, "cwd": self.cwd,
                    "error": result.error_kind or "api_error", "last_assistant_message": safe_msg,
                }
                if tpath is not None:
                    fail_payload["transcript_path"] = str(tpath)
                self.hooks.emit("busy", "claude-sdk.StopFailure", fail_payload, session_id=self.session_id)
                settled = True
                self._eprintln(f"claude-sdk error ({result.error_kind or 'api_error'}): {safe_msg}")
                return result

            if tpath is not None and not result.transcript_written:
                append_transcript_entry(tpath, {
                    "type": "user", "sessionId": self.session_id, "cwd": self.cwd,
                    "message": {"role": "user", "content": prompt},
                })
                append_transcript_entry(tpath, {
                    "type": "assistant", "sessionId": self.session_id, "cwd": self.cwd,
                    "message": {"role": "assistant", "model": self.model,
                                "content": [{"type": "text", "text": result.text}], "usage": result.usage},
                    "usage": result.usage, "totalCostUsd": result.cost_usd,
                })
            self.totals.add(result.usage, result.cost_usd, session_cost_usd=result.session_cost_usd)
            if result.text:
                self._println(result.text)
            self._println(self.totals.format_line())
            stop_payload = {
                "session_id": self.session_id,
                "cwd": self.cwd,
                "usage": result.usage,
                "total_cost_usd": result.cost_usd,
                "session_cost_usd": self.totals.total_cost_usd,
            }
            if tpath is not None:
                stop_payload["transcript_path"] = str(tpath)
            should_record = bool(self.session_id and not self._session_recorded)
            self.hooks.emit(
                "idle",
                "claude-sdk.Stop",
                stop_payload,
                record_session=should_record,
                session_id=self.session_id,
            )
            if should_record:
                self._session_recorded = True
            settled = True
            return result
        except asyncio.CancelledError:
            self._println(INTERRUPTED_BANNER)
            self.hooks.emit(
                "idle",
                "claude-sdk.Stop",
                {"session_id": self.session_id, "cwd": self.cwd, "interrupted": True},
                session_id=self.session_id,
            )
            settled = True
            return TurnResult(ok=False, session_id=self.session_id, interrupted=True)
        finally:
            if not settled:
                self.hooks.emit(
                    "busy",
                    "claude-sdk.StopFailure",
                    {
                        "session_id": self.session_id,
                        "cwd": self.cwd,
                        "error": "api_error",
                        "last_assistant_message": "turn aborted unexpectedly",
                    },
                    session_id=self.session_id,
                )

    def _println(self, text: str) -> None:
        self.out.write(text + "\n")
        self.out.flush()

    def _eprintln(self, text: str) -> None:
        self.err.write(text + "\n")
        self.err.flush()

    def print_banner(self) -> None:
        effort_part = f" effort={self.effort}" if self.effort else ""
        sess_part = self.session_id or "pending"
        self._println(
            f"claude-sdk {PANE_VERSION} | model={self.model}{effort_part} | auth=api_key | session={sess_part}"
        )

    def _on_sigint(self) -> None:
        task = self._active_turn_task
        if task is not None and not task.done():
            self._turn_interrupted = True
            asyncio.create_task(self._interrupt_active_turn(task))
        else:
            self.out.write("\n" + PROMPT_TEXT)
            self.out.flush()

    async def _interrupt_active_turn(self, task: asyncio.Task[Any]) -> None:
        try:
            await self.backend.interrupt()
        except Exception:
            pass
        await asyncio.sleep(0.2)
        if not task.done():
            task.cancel()

    async def run_repl(self, inp: Any = None) -> int:
        stream = inp or sys.stdin
        self.print_banner()
        self.emit_session_start(source="resume" if self.resumed else "startup")
        loop = asyncio.get_running_loop()
        sigint_registered = False
        try:
            loop.add_signal_handler(signal.SIGINT, self._on_sigint)
            sigint_registered = True
        except (NotImplementedError, RuntimeError, ValueError, OSError):
            pass
        try:
            while True:
                self.out.write(PROMPT_TEXT)
                self.out.flush()
                line = await loop.run_in_executor(None, stream.readline)
                if line == "":
                    break
                text = line.strip()
                if not text:
                    continue
                if text in {"/exit", "/quit"}:
                    break
                if text == "/clear":
                    await self.handle_clear()
                    continue
                if text == "/usage":
                    self._println(self.totals.format_line(label="session-usage"))
                    continue
                if text == "/status":
                    self._println(
                        f"session={self.session_id or 'pending'} model={self.model} "
                        f"effort={self.effort or 'default'} auth=api_key cwd={self.cwd}"
                    )
                    continue
                self._active_turn_task = asyncio.create_task(self.handle_prompt(text))
                try:
                    await self._active_turn_task
                finally:
                    self._active_turn_task = None
        finally:
            if sigint_registered:
                try:
                    loop.remove_signal_handler(signal.SIGINT)
                except (NotImplementedError, RuntimeError, ValueError, OSError):
                    pass
            await self.backend.close()
        return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="claude-sdk",
        description="Switchyard interactive pane runtime built on the Claude Agent SDK (API-key-only).",
    )
    parser.add_argument("--model", default=DEFAULT_MODEL, help="Claude model id (default: %(default)s)")
    parser.add_argument("--effort", default="", help="Reasoning effort level (low, medium, high, max)")
    parser.add_argument("--resume", default="", help="Resume a previous Claude Agent SDK session id")
    parser.add_argument(
        "--dangerously-skip-permissions",
        action="store_true",
        help="Run Agent SDK with permission_mode='bypassPermissions' for unattended role panes",
    )
    parser.add_argument("--cwd", default="", help="Working directory (default: current directory)")
    parser.add_argument("--one-shot", default="", help="Run a single prompt non-interactively and exit")
    parser.add_argument("--check-auth", action="store_true", help="Verify API-key auth without making a paid call")
    parser.add_argument("--version", action="store_true", help="Print claude-sdk version and exit")
    return parser


def main(argv: list[str] | None = None, *, environ: Mapping[str, str] | None = None) -> int:
    args, _unknown = build_parser().parse_known_args(argv)
    if args.version:
        print(f"claude-sdk {PANE_VERSION} (Switchyard Claude Agent SDK runtime; requires {PINNED_SDK_PACKAGE})")
        return 0
    env = os.environ if environ is None else environ
    if args.check_auth:
        ok, message = check_auth_ready(env)
        print(message, file=sys.stdout if ok else sys.stderr)
        return 0 if ok else 2
    try:
        api_key = require_api_key(env)
    except ValueError as exc:
        print(f"claude-sdk: {exc}", file=sys.stderr)
        return 2

    # Scrub consumer OAuth keys and the real API key from `os.environ` in live
    # execution so neither the SDK subprocess nor any model-run Bash command can
    # inherit them.
    if environ is None:
        strip_oauth_env(os.environ)
        if not str(os.environ.get(STUB_URL_ENV) or "").strip():
            os.environ.pop("ANTHROPIC_API_KEY", None)

    pane = ClaudeSdkPane(
        model=args.model,
        effort=args.effort,
        cwd=args.cwd or os.getcwd(),
        yolo=bool(args.dangerously_skip_permissions),
        resume=args.resume,
        environ=env,
        api_key=api_key,
    )
    if args.one_shot:
        pane.emit_session_start(source="resume" if pane.resumed else "startup")
        res = asyncio.run(pane.handle_prompt(args.one_shot))
        asyncio.run(pane.backend.close())
        return 0 if res.ok else 1
    return asyncio.run(pane.run_repl())


if __name__ == "__main__":
    raise SystemExit(main())
