"""Shell guard, Bash env scrubbing, and pane idle-hook emission for `claude-sdk` panes."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable, Mapping

CLAUDE_SDK_PANE_ENV = "SWITCHYARD_CLAUDE_SDK_PANE"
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


def _resolve_tool(name: str, environ: Mapping[str, str]) -> str | None:
    found = shutil.which(name, path=environ.get("PATH"))
    if found:
        return found
    sibling = Path(__file__).resolve().parents[1] / name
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
