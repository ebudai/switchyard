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
import logging
import os
import re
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
INTERRUPT_SECONDS = 5.0  # for Claude Code to take an interrupt; the SDK itself waits a minute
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
_QUIT_LINES, _COMMAND_LINES = ("/exit", "/quit"), ("/clear", "/usage", "/status")  # none of them starts a turn


def _import_tb(module_name: str) -> Any:
    for prefix in ("scripts.ticket_board", "ticket_board"):
        try:
            return importlib.import_module(f"{prefix}.{module_name}")
        except ImportError:
            continue
    return None


_turns, _prompt_input = _import_tb("claude_sdk_turns"), _import_tb("claude_sdk_input")
_view, _display, _stop = _import_tb("claude_sdk_view"), _import_tb("claude_sdk_display"), _import_tb("claude_sdk_stop")
_hooks = _import_tb("claude_sdk_hooks")
INTERRUPTED_BANNER = _stop.INTERRUPTED_BANNER
UsageTotals, _usage_tokens, _model_usage_tokens = _display.UsageTotals, _display.usage_tokens, _display.model_usage_tokens
_last_cost_state, _transcript_cost_state = _display.last_cost_state, _display.transcript_cost_state
_SHELL_COMMAND_TOOLS, _BASH_UNSET_PREFIX = _hooks._SHELL_COMMAND_TOOLS, _hooks._BASH_UNSET_PREFIX
scrub_bash_tool_input, _resolve_tool = _hooks.scrub_bash_tool_input, _hooks._resolve_tool
run_shell_guard, PaneHookEmitter = _hooks.run_shell_guard, _hooks.PaneHookEmitter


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
    env["CLAUDE_CODE_PROMPT_CACHE_TTL"] = env.get("CLAUDE_CODE_PROMPT_CACHE_TTL") or "1h"  # a key alone gets 5 minutes (SYRD-1117)
    if proxy_url and proxy_token:
        env["ANTHROPIC_BASE_URL"] = proxy_url
        env["ANTHROPIC_API_KEY"] = proxy_token
    else:
        api_key = require_api_key(env)
        env["ANTHROPIC_API_KEY"] = api_key
    if session_id:
        env["CLAUDE_SDK_SESSION_ID"] = session_id
    return env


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


@dataclass
class TurnResult:
    ok: bool
    text: str = ""
    session_id: str = ""
    usage: dict[str, Any] = field(default_factory=dict)
    cost_usd: float = 0.0
    session_cost_usd: float | None = None
    requests: int = 0
    tokens: int | None = None
    session_tokens: int | None = None
    error_kind: str = ""
    error_message: str = ""
    transcript_written: bool = False
    interrupted: bool = False
    unshown: str | None = None  # of `text`, what did not reach the screen as it was written; None: none of it did
    error_line: str = ""  # what the pane says of a failed turn, where `error_message` is a reply already on the screen
    unsent: bool = False  # it failed before Claude Code had the prompt

    @property
    def pending(self) -> str:
        return self.text if self.unshown is None else self.unshown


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
            requests=1,
            transcript_written=False,
        )


def _is_connection_error(exc: BaseException) -> bool:
    name = type(exc).__name__
    if name in {"CLIConnectionError", "ProcessError", "CLIJSONDecodeError"}:
        return True
    if isinstance(exc, (EOFError, BrokenPipeError, ConnectionError, OSError)):
        return True
    low = str(exc).lower()
    return any(tok in low for tok in ("not connected", "process exited", "broken pipe", "connection closed", "eof"))


class _SdkLogHandler(logging.Handler):
    """Route `claude_agent_sdk` warning/error logs through the pane's display instead of raw stderr."""

    def __init__(self, emit_fn: Callable[[str], None]) -> None:
        super().__init__(level=logging.WARNING)
        self._emit_fn = emit_fn

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self._emit_fn(self.format(record))
        except Exception:
            self.handleError(record)


class ClaudeAgentSdkBackend:
    """Live Claude Agent SDK backend using `claude_agent_sdk.ClaudeSDKClient`."""

    def __init__(
        self, *, model: str, effort: str, cwd: str, yolo: bool, resume: str,
        environ: Mapping[str, str], hooks: PaneHookEmitter, api_key: str = "",
        session_id: str = "",
        on_unsolicited_turn: Callable[[str, TurnResult | None], None] | None = None,
        on_message: Callable[[Any], None] | None = None,
        on_text: Callable[[str, bool, bool], None] | None = None,
        on_stderr: Callable[[str], None] = lambda line: print(line, file=sys.stderr),
    ) -> None:
        self.model, self.effort, self.cwd, self.yolo = model, effort, cwd, yolo
        self.resume = (resume or "").strip()
        self.environ = dict(environ)
        self.api_key = api_key or require_api_key(self.environ)
        self.hooks, self.on_unsolicited_turn = hooks, on_unsolicited_turn
        self._client: Any = None
        self.connecting = False  # a prompt waits for a new Claude Code, which has not been given it yet
        self._reader_task: asyncio.Task[Any] | None = None
        self._prompt: Any = None  # claude_sdk_turns.Prompt: sent, and its turn not ended
        self._client_dead: bool = False
        self._proxy: Any = None
        self._current_session_id: str = self.resume or (session_id or "").strip()
        self._session_total_cost: float = 0.0
        self._client_last_reported_cost: float = 0.0
        self._session_tokens: int = 0
        self._client_last_reported_tokens: int = 0
        self.on_message = on_message  # every message, and None when the connection is gone
        self.on_text = on_text  # each message the role writes, as soon as it is complete
        self.on_stderr = on_stderr  # each line Claude Code or the SDK writes by itself
        self._sdk_log_handler: _SdkLogHandler | None = None
        self._prev_sdk_log_propagate: bool = True
        self._install_sdk_log_handler()

    def _emit_stderr(self, text: str) -> None:
        safe = self._redact_msg(text)
        try:
            self.on_stderr(safe)
        except Exception:
            try:
                print(safe, file=sys.stderr)
            except Exception:
                pass

    def _install_sdk_log_handler(self) -> None:
        sdk_logger = logging.getLogger("claude_agent_sdk")
        if not any(isinstance(h, _SdkLogHandler) for h in sdk_logger.handlers):
            self._prev_sdk_log_propagate = sdk_logger.propagate
        handler = _SdkLogHandler(self._emit_stderr)
        sdk_logger.addHandler(handler)
        sdk_logger.propagate = False
        self._sdk_log_handler = handler

    def _remove_sdk_log_handler(self) -> None:
        if self._sdk_log_handler is None:
            return
        sdk_logger = logging.getLogger("claude_agent_sdk")
        sdk_logger.removeHandler(self._sdk_log_handler)
        self._sdk_log_handler = None
        if not any(isinstance(h, _SdkLogHandler) for h in sdk_logger.handlers):
            sdk_logger.propagate = self._prev_sdk_log_propagate

    def _heard(self, message: Any) -> None:
        """For the pane's display only: nothing it does may end the reader."""
        if self.on_message is None:
            return
        try:
            self.on_message(message)
        except Exception as exc:
            self._emit_stderr(f"claude-sdk: cannot show what runs ({exc})")

    def _show(self, text: str, background: bool, follows: bool) -> bool:
        """A role's message on the screen at once; False when it was not put there, so the turn's end prints it."""
        if self.on_text is None:
            return False
        try:
            self.on_text(self._redact_msg(text), background, follows)
        except Exception as exc:
            self._emit_stderr(f"claude-sdk: cannot show what was written ({exc})")
            return False
        return True

    def _record_sdk_tokens(self, message: Any) -> tuple[int, int]:
        """`(turn_tokens, session_tokens)` from `model_usage`, the connection's running total as its cost is: a new
        connection to the same session, after Claude Code died, counts again from what its transcript kept."""
        total = _model_usage_tokens(getattr(message, "model_usage", None))
        if total is None:
            total = self._client_last_reported_tokens + _usage_tokens(getattr(message, "usage", None))
        turn = max(0, total - self._client_last_reported_tokens)
        self._client_last_reported_tokens = total
        self._session_tokens += turn
        return turn, self._session_tokens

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
            loop = asyncio.get_running_loop()  # the proxy's threads do not draw on the terminal themselves
            self._proxy = proxy_mod.LoopbackAuthProxy(
                real_api_key=self.api_key,
                upstream_base_url=upstream,
                redactor=_redact,
                on_fault=lambda line: loop.call_soon_threadsafe(self._emit_stderr, f"claude-sdk: {line}"),
            )
            self._proxy.start()
        return self._proxy.base_url, self._proxy.proxy_token

    def _redact_msg(self, text: str) -> str:
        proxy_tok = self._proxy.proxy_token if self._proxy is not None else ""
        return _redact(text, self.api_key, proxy_tok)

    async def _read_loop(self, client: Any) -> None:
        """Drain `client.receive_messages()` and tell each turn's end to whoever is waiting for it.

        A message that begins no turn, while none runs, changes nothing (SYRD-1110). A turn that began always ends
        here: by its result, an error, the end of the stream, or this reader being stopped.
        """
        turn: Any = None
        ending: BaseException | None = None
        try:
            async for message in client.receive_messages():
                self._heard(message)
                msg_sid = getattr(message, "session_id", None)
                if isinstance(msg_sid, str) and msg_sid.strip():
                    self._current_session_id = msg_sid.strip()
                if _turns.is_result(message):
                    ended, turn = turn, None
                    prompt = self._prompt
                    if prompt is not None and prompt.answered_by(message):
                        self._prompt = None
                        if ended is not None and ended.announced:
                            self._end_background(None)
                        ended = ended or _turns.OpenTurn()
                        prompt.settle(self._turn_result(ended.texts, message, ended.unshown))
                    elif ended is not None and (ended.announced or not _turns.was_aborted(message)):
                        self._end_background(self._turn_result(ended.texts, message, ended.unshown))
                    else:  # nobody is told of this turn, and it was paid for all the same
                        self._bill(message)
                    if self._prompt is not None:
                        self._prompt.turn_ended.set()
                    continue
                begins = _turns.starts_turn(message)
                if turn is None:
                    if not begins:
                        continue
                    turn = _turns.OpenTurn()
                # Its owner is known from its result; with no prompt outstanding it can only be Claude Code's own.
                if begins and self._prompt is None and not turn.announced:
                    turn.announced = True
                    if self.on_unsolicited_turn is not None:
                        self.on_unsolicited_turn("start", None)
                turn.hear(message, self._show)  # after the start, so the turn's line is below what it writes
        except asyncio.CancelledError:
            if turn is not None and turn.announced:
                self._end_background(TurnResult(ok=False, interrupted=True))
            raise
        except Exception as exc:
            ending = exc
        self._client_dead = True
        self._heard(None)
        sid = self._current_session_id
        cut_off = turn.texts if turn is not None else []
        left = self._redact_msg("\n".join(turn.unshown)) if turn is not None else ""
        prompt, self._prompt = self._prompt, None
        if turn is not None and turn.announced:
            self._end_background(
                TurnResult(ok=True, text="\n".join(cut_off), unshown=left, session_id=sid) if ending is None else
                TurnResult(ok=False, session_id=sid, error_kind="api_error", error_message=self._redact_msg(str(ending)))
            )
            cut_off = []
        if prompt is not None:
            done = TurnResult(ok=True, text="\n".join(cut_off), unshown=left, session_id=sid)
            prompt.settle(ending or (done if cut_off else
                                     EOFError("claude-sdk subprocess exited before completing turn")))

    def _end_background(self, result: TurnResult | None) -> None:
        if self.on_unsolicited_turn is not None:
            self.on_unsolicited_turn("end", result)

    def _bill(self, message: Any) -> tuple[float, float]:
        """A result message's `(turn_cost, session_total)`, written down where it outlives this pane (SYRD-1100).

        Here and nowhere else: whatever becomes of the turn, its result says what it cost, and the client that takes over
        after an interrupt starts from a total that already includes it."""
        raw = getattr(message, "total_cost_usd", None)
        if not raw:  # no figure: a zero here would have the next result bill the whole total again
            return 0.0, self._session_total_cost
        turn_cost, sess_cost = self._record_sdk_cost(raw)
        evidence = _import_tb("complexity_evidence")
        evidence.record_turn_cost(self.environ.get("TICKET_BOARD_PANE_SESSION_DIR", ""),
                                  getattr(message, "session_id", None) or self._current_session_id, turn_cost)
        return turn_cost, sess_cost

    def _turn_result(self, texts: list[str], message: Any, unshown: list[str] | None = None) -> TurnResult:
        """The outcome a result message gives its turn. Costs are read here, in the order results arrive: each is
        the connection's running total."""
        text, sid, usage = "\n".join(texts), self._current_session_id, getattr(message, "usage", None)
        left = None if unshown is None else self._redact_msg("\n".join(unshown))
        turn_cost, sess_cost = self._bill(message)  # an interrupted or failed turn was paid for too
        if getattr(message, "is_error", False):
            said = str(getattr(message, "result", "") or "")
            safe_msg = self._redact_msg(said or text)
            repeats = not said and unshown is not None and unshown != texts
            return TurnResult(
                ok=False, session_id=sid, interrupted=_turns.was_aborted(message), error_message=safe_msg,
                error_line=(left or "Claude Code gave no reason") if repeats else "",
                error_kind="billing_error" if _is_credits_exhausted(safe_msg) else "api_error",
                cost_usd=turn_cost, session_cost_usd=sess_cost,
            )
        turn_tokens, sess_tokens = self._record_sdk_tokens(message)
        return TurnResult(ok=True, text=text, unshown=left, session_id=sid,
                          usage=dict(usage) if isinstance(usage, dict) else {},
                          cost_usd=turn_cost, session_cost_usd=sess_cost, interrupted=_turns.was_aborted(message),
                          requests=self._proxy.take_requests() if self._proxy is not None else 0,
                          tokens=turn_tokens, session_tokens=sess_tokens)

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
            # An API key is used on purpose: no warning that claude.ai connectors are off because of it (SYRD-1134).
            "settings": json.dumps({"disableClaudeAiConnectors": True}),
            # Left on the terminal, what it writes by itself would land on the prompt.
            "stderr": self._emit_stderr,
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
        past = _model_usage_tokens(_last_cost_state(tpath).get("modelUsage")) if "resume" in opt_kwargs else None
        self._client_last_reported_tokens = past or 0
        self._session_tokens = max(self._session_tokens, past or 0)
        self._client_last_reported_cost = start_cost
        self._session_total_cost = max(self._session_total_cost, start_cost)
        options = ClaudeAgentOptions(**opt_kwargs)
        client = ClaudeSDKClient(options=options)
        await client.connect()
        self._client = client
        self._client_dead = False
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
            self._heard(None)
        self._client_dead = False

    async def interrupt(self) -> None:
        if self._client is None:
            return
        fn = getattr(self._client, "interrupt", None)
        if callable(fn):
            try:
                res = fn()
                if asyncio.iscoroutine(res):
                    await asyncio.wait_for(res, INTERRUPT_SECONDS)
                return
            except Exception:
                pass
        await self._disconnect_client()

    async def reset(self, *, session_id: str = "") -> None:
        self.resume = ""
        self._current_session_id = (session_id or "").strip()
        self._session_total_cost = 0.0
        self._client_last_reported_cost = 0.0
        self._session_tokens = 0
        self._client_last_reported_tokens = 0
        if self._proxy is not None:
            self._proxy.take_requests()  # the cleared session's
        await self._disconnect_client()

    async def close(self) -> None:
        self._remove_sdk_log_handler()
        await self._disconnect_client()
        if self._proxy is not None:
            self._proxy.close()
            self._proxy = None

    def _settled(self, result: TurnResult, transcript_path: Path | None) -> TurnResult:
        """A prompt's finished turn: the session to resume from now on, and whether Claude Code wrote its transcript."""
        if result.ok and result.session_id:
            self.resume = result.session_id
        tpath = transcript_path
        if result.session_id and (tpath is None or tpath.stem != result.session_id):
            home_override = self.environ.get("HOME")
            tpath = transcript_path_for(self.cwd, result.session_id, home=Path(home_override) if home_override else None)
        result.transcript_written = bool(tpath and tpath.is_file())
        return result

    async def run_turn(self, prompt: str, *, session_id: str, transcript_path: Path | None) -> TurnResult:
        sent = None
        try:
            self.connecting = True
            try:
                client = await self._ensure_client(session_id)
            finally:
                self.connecting = False  # no await from here until the prompt is `_prompt`
            sent = self._prompt = _turns.Prompt(prompt, asyncio.get_running_loop().create_future())
            try:
                await client.query(sent.messages())
                sent.written.set()
                outcome = await sent.outcome
            finally:
                self._prompt = None
            if isinstance(outcome, BaseException):
                raise outcome
            return self._settled(outcome, transcript_path)
        except asyncio.CancelledError:
            await self.interrupt()
            return TurnResult(ok=False, session_id=self._current_session_id or session_id, interrupted=True)
        except Exception as exc:
            if _is_connection_error(exc):
                await self._disconnect_client()
            safe_msg = self._redact_msg(str(exc))
            kind = "billing_error" if _is_credits_exhausted(safe_msg) else "api_error"
            return TurnResult(ok=False, session_id=self._current_session_id or session_id, error_kind=kind, error_message=safe_msg,
                              unsent=sent is None or not sent.written.is_set())


class ClaudeSdkPane(_display.PaneDisplay):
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
        self._next_line = ""  # a line taken, and held until a stop is over
        self._end_owed: tuple[str, str, dict[str, Any]] | None = None  # a turn's end, not told while a prompt waits
        self._turn_interrupted: bool = False
        self._prompt_open = False  # a prompt's turn says busy and idle itself
        self._background_open, self._background_generation = False, 0  # how many such turns have begun
        self._stop = _stop.TurnStop(self)
        self._lines: Any = None  # claude_sdk_input.PromptInput
        self._at_prompt = False
        self.activity = _view.Activity()
        self._ticker: asyncio.Task[Any] | None = None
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
                on_message=self._heard, on_text=self._wrote, on_stderr=self._eprintln,
            )

    def _redacted(self, text: str) -> str:
        return _redact(text, self.api_key)

    @property
    def transcript_path(self) -> Path | None:
        if not self.session_id:
            return None
        home_override = self.environ.get("HOME")
        return transcript_path_for(self.cwd, self.session_id, home=Path(home_override) if home_override else None)

    def _handle_unsolicited_turn(self, phase: str, result: TurnResult | None) -> None:
        """A turn Claude Code started itself, such as a background command that finished, began or ended.

        While a prompt's turn is open its outcome is what the board is told: this one is only printed.
        """
        if phase == "start":
            self._background_open, self._background_generation = True, self._background_generation + 1
            self._stop.changed()
            if not self._prompt_open and not self._stop.running:
                self._emit_background_start()
            self._turn_starts()
            return
        self._background_open = False
        self._stop.changed()
        if result is None:  # it took in the open prompt, whose turn it became
            return
        later = self._prompt_open or self._stop.running  # the board is told when that is over
        if not later:
            self._turn_over()
        if result.session_id and result.session_id != self.session_id:
            self.session_id = result.session_id
        payload: dict[str, Any] = {"session_id": self.session_id, "cwd": self.cwd}
        state, source, record = "idle", "claude-sdk.Stop", False
        if self._stop.running and (result.interrupted or not result.ok):
            return
        if result.interrupted:
            self._println("\n" + INTERRUPTED_BANNER)
            payload["interrupted"] = True
        elif result.ok:
            if result.pending:
                self._println("")
                self._say(result.pending, "[background] ")
            self._print_usage(result)
            payload.update(background_completion=True, usage=result.usage, total_cost_usd=result.cost_usd,
                           session_cost_usd=self.totals.total_cost_usd)
            record = bool(self.session_id and not self._session_recorded)
        else:
            safe_msg = _redact(result.error_message, self.api_key)
            why = result.error_line or safe_msg
            self._eprintln(f"\nclaude-sdk background error ({result.error_kind or 'api_error'}): {why}")
            state, source = "busy", "claude-sdk.StopFailure"
            payload.update(error=result.error_kind or "api_error", last_assistant_message=safe_msg)
        if self._at_prompt:
            self._lines.show(PROMPT_TEXT)  # before idle: the board may type as soon as it reads that
        if not later:
            self._turn_end(state, source, payload, record=record)
            self._session_recorded = self._session_recorded or record

    def _prompt_waits(self) -> bool:
        """Whether a line the pane holds will start a turn by itself: one waiting, or one a stop holds back."""
        if self._lines is None:
            return False
        held = [self._next_line] if self._next_line else []
        for line in [*held, *self._lines.waiting()]:
            if line in _QUIT_LINES:
                break
            if line not in _COMMAND_LINES:
                return True
        return False

    def _turn_end(self, state: str, source: str, payload: dict[str, Any], *, record: bool = False) -> None:
        """Tell the board a turn or session start is over. While a prompt waits that runs by itself, the pane is
        still busy (SYRD-1318): a restart would end the prompt with the pane, and a stop pause would call it settled.
        `run_repl` tells what was held back, should that prompt be dropped after all."""
        self._end_owed = None
        if self._prompt_waits():
            self._end_owed = (state, source, payload)
            if state == "idle":
                state = "busy"
                if source != "claude-sdk.SessionStart":  # the board reads the new session from that source
                    source = _turns.WAITING_SOURCE
            else:  # a failure: the hook writes idle for it unless told otherwise
                payload = {**payload, "prompt_waits": True}
        self.hooks.emit(state, source, payload, record_session=record, session_id=self.session_id)

    def _emit_background_start(self) -> None:
        self.hooks.emit(
            "busy", _turns.SELF_STARTED_SOURCE,
            {"session_id": self.session_id, "cwd": self.cwd, "background_completion": True,
             "transcript_path": str(self.transcript_path or "")},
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
        self._turn_end("idle", "claude-sdk.SessionStart", payload, record=bool(self.session_id))

    async def handle_clear(self) -> None:
        self.session_id = str(uuid.uuid4())
        await self.backend.reset(session_id=self.session_id)
        self._session_recorded = True
        self.totals = UsageTotals()
        self.emit_session_start(source="clear")
        self._println(f"Session cleared. New session: {self.session_id}")

    async def handle_prompt(self, prompt: str, *, kept: bool = False) -> TurnResult:
        self._turn_interrupted, self._prompt_open = False, True
        tpath = self.transcript_path
        busy_payload: dict[str, Any] = {"session_id": self.session_id, "cwd": self.cwd}
        if tpath is not None:
            busy_payload["transcript_path"] = str(tpath)
        self.hooks.emit(
            "busy",
            _turns.KEPT_SOURCE if kept else "claude-sdk.UserPromptSubmit",
            busy_payload,
            session_id=self.session_id,
        )
        self._turn_starts()
        settled = False
        try:
            result = await self.backend.run_turn(prompt, session_id=self.session_id, transcript_path=tpath)
            if result.session_id and result.session_id != self.session_id:
                self.session_id = result.session_id
                tpath = self.transcript_path
            dropped = result.unsent and self._stop.running  # a Ctrl-C, and Claude Code never had it
            interrupted = result.interrupted or self._turn_interrupted or dropped
            if interrupted:
                await self._stop.drain()
            self._turn_over()
            if interrupted:
                if dropped:
                    self._println(f"claude-sdk: the line was not sent: {self._redacted(result.error_message)}")
                self._println(INTERRUPTED_BANNER)
                stop_payload: dict[str, Any] = {"session_id": self.session_id, "cwd": self.cwd, "interrupted": True}
                if tpath is not None:
                    stop_payload["transcript_path"] = str(tpath)
                self._turn_end("idle", "claude-sdk.Stop", stop_payload)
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
                self._eprintln(f"claude-sdk error ({result.error_kind or 'api_error'}): {result.error_line or safe_msg}")
                self._turn_end("busy", "claude-sdk.StopFailure", fail_payload)
                settled = True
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
            if result.pending:
                self._say(result.pending)
            self._print_usage(result)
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
            self._turn_end("idle", "claude-sdk.Stop", stop_payload, record=should_record)
            if should_record:
                self._session_recorded = True
            settled = True
            return result
        except asyncio.CancelledError:
            self._turn_over()
            self._println(INTERRUPTED_BANNER)
            self._turn_end("idle", "claude-sdk.Stop",
                           {"session_id": self.session_id, "cwd": self.cwd, "interrupted": True})
            settled = True
            return TurnResult(ok=False, session_id=self.session_id, interrupted=True)
        finally:
            self._prompt_open = False
            self._turn_over()
            if not settled:
                self._turn_end("busy", "claude-sdk.StopFailure", {
                    "session_id": self.session_id,
                    "cwd": self.cwd,
                    "error": "api_error",
                    "last_assistant_message": "turn aborted unexpectedly",
                })
            if self._background_open:  # it began as this one ended
                self._emit_background_start()

    def print_banner(self) -> None:
        effort_part = f" effort={self.effort}" if self.effort else ""
        sess_part = self.session_id or "pending"
        self._println(
            f"claude-sdk {PANE_VERSION} | model={self.model}{effort_part} | auth=api_key | session={sess_part}"
        )

    def _on_sigint(self) -> None:
        dropped = self._lines.discard(waiting=self._stop.running)
        task = self._active_turn_task
        if self._stop.running:
            self._stop.again()
            self._lines.redraw()
        elif task is not None and not task.done():
            self._turn_interrupted = True
            self._lines.redraw()
            self._stop.end_prompt(task)
        elif self._background_open:
            self._lines.redraw()
            self._stop.begin()
        elif self._lines.interrupt_pending():
            self._lines.redraw()
        else:
            self._rows(self._plain(dropped + "^C", PROMPT_TEXT, "  "))
            self._lines.show(PROMPT_TEXT)

    def _on_resize(self) -> None:
        self._show_activity()
        self._lines.redraw()

    async def _send_interrupt(self) -> None:
        try:
            await self.backend.interrupt()
        except Exception:
            pass

    async def run_repl(self, inp: Any = None) -> int:
        self._lines = lines = _prompt_input.PromptInput(inp or sys.stdin, self.out)
        lines.on_line = self._queued
        lines.on_interrupt = self._on_sigint
        self.print_banner()
        self.emit_session_start(source="resume" if self.resumed else "startup")
        loop = asyncio.get_running_loop()
        sigint_registered = False
        try:
            loop.add_signal_handler(signal.SIGINT, self._on_sigint)
            sigint_registered = True
            loop.add_signal_handler(signal.SIGWINCH, self._on_resize)
        except (NotImplementedError, RuntimeError, ValueError, OSError):
            pass
        try:
            lines.open()
            while True:
                lines.show(PROMPT_TEXT)
                self._at_prompt = True
                if self._end_owed is not None and not self._prompt_waits():
                    self._turn_end(*self._end_owed)
                line = await lines.readline()
                self._at_prompt = False
                if line == "":
                    break
                text = line.strip()
                if not text:
                    continue
                if lines.live:  # the prompt's row is drawn again below it
                    self._rows([*self._echo(text, PROMPT_TEXT), ""])
                if text in {"/exit", "/quit"}:
                    break
                self._next_line = text
                try:
                    if not await self._stop.over():
                        continue
                finally:
                    self._next_line = ""
                if text == "/clear":
                    await self.handle_clear()
                    continue
                if text == "/usage":
                    self._println(f"usage: session {self.totals.session_words()}")
                    continue
                if text == "/status":
                    self._println(
                        f"session={self.session_id or 'pending'} model={self.model} "
                        f"effort={self.effort or 'default'} auth=api_key cwd={self.cwd}"
                    )
                    continue
                # A line a Ctrl-C has already taken is not one a stop pause need end again: a second Ctrl-C drops what waits.
                kept = lines.kept and not lines.interrupted
                self._active_turn_task = asyncio.create_task(self.handle_prompt(text, kept=kept))
                if lines.interrupted:
                    self._stop.end_prompt(self._active_turn_task)
                try:
                    await self._active_turn_task
                finally:
                    self._active_turn_task = None
        finally:
            self._at_prompt = False
            self._stop.cancel()
            if self._ticker is not None:
                self._ticker.cancel()
            self._ticker = None
            lines.close()
            if sigint_registered:
                try:
                    loop.remove_signal_handler(signal.SIGWINCH)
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
