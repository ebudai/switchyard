"""The listener's half of GET /api/diagnostics: it tells the board how it is and what it sees of each pane (SYRD-904).

The board service runs as the shared `boardsvc` account and must never read the tenant owner's files (SYRD-872), so
it cannot see a pane, a process or the listener itself. The listener runs as the owner and can. Every
`INTERVAL` seconds, and at once on a new database connection, it publishes through
`ticket_board.note_listener_health`:

* itself: its pid, when its process started, when this connection began, and its build (resolved once, at start);
* for each active role the board declares with a runtime:
  - whether the role's tmux pane exists, at the target the role registered or else the one it declares;
  - whether the registered process is still the one that registered (pid and start time);
  - the `--model` that process was started with. Absent means the runtime's default, and the value is null.

Nothing else is sent, and the board keeps only booleans and a plain model name for roles it declares. A publish
that fails is logged and the pass goes on: diagnostics never hold up a delivery.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import codex_effort
from .build_identity import board_build_id
from .peer_identity import SessionIdentity, read_process, session_is_live

#: Seconds between publishes. The board reads a row older than a minute as a listener that is not running.
INTERVAL = 10.0
PROCESS_STARTED_AT = datetime.fromtimestamp(time.time(), tz=timezone.utc)
#: The listener's build, resolved once as it starts, so no pass runs git.
BUILD_ID = board_build_id()

ROLES_SQL = """
SELECT r.name, r.definition->>'target' AS declared_target, a.actual_target, a.process_pid, a.process_start_time
FROM ticket_board.workflow_roles r
LEFT JOIN ticket_board.role_runtime_assignments a ON a.role = r.name
WHERE jsonb_typeof(r.definition->'active') = 'boolean' AND (r.definition->>'active')::boolean
  AND coalesce(r.definition->>'runtime', '') <> ''
ORDER BY r.name
"""


def model_of(pid: int, *, proc: Path = Path("/proc")) -> str | None:
    """The `--model` (or `-m`) value in the process's own command line: what it was started with. None when it has
    none -- it runs its runtime's default -- or the command line cannot be read."""
    try:
        argv = (proc / str(pid) / "cmdline").read_bytes().split(b"\0")
    except OSError:
        return None
    words = [word.decode("utf-8", "replace") for word in argv if word]
    for index, word in enumerate(words):
        if word.startswith("--model="):
            return word.split("=", 1)[1].removesuffix("[1m]") or None
        if word in ("--model", "-m") and index + 1 < len(words):
            return words[index + 1].removesuffix("[1m]")  # Claude Code's mark for a 1M context, not the model's name
    return None


def effort_of(pid: int, *, proc: Path = Path("/proc")) -> str | None:
    """The effort / reasoning-effort value in the process's own command line, or None when unset."""
    try:
        argv = (proc / str(pid) / "cmdline").read_bytes().split(b"\0")
    except OSError:
        return None
    words = [word.decode("utf-8", "replace") for word in argv if word]
    for index, word in enumerate(words):
        if word.startswith(("--effort=", "--reasoning-effort=")):
            return word.split("=", 1)[1] or None
        if word in ("--effort", "--reasoning-effort") and index + 1 < len(words):
            return words[index + 1] or None
        if word.startswith("model_reasoning_effort="):
            return word.split("=", 1)[1].strip("\"'") or None
        if word in ("-c", "--config") and index + 1 < len(words):
            nxt = words[index + 1]
            if nxt.startswith("model_reasoning_effort="):
                return nxt.split("=", 1)[1].strip("\"'") or None
    return codex_effort.effort_in(words)  # SYRD-1147: a Codex given its effort through a profile of Switchyard's


def hermes_effort_of(pid: int, *, proc: Path = Path("/proc")) -> str | None:
    """Read a Hermes process's `agent.reasoning_effort` from its `HERMES_HOME/config.yaml` (SYRD-546/1036)."""
    try:
        raw_env = (proc / str(pid) / "environ").read_bytes().split(b"\0")
    except OSError:
        return None
    hermes_home = ""
    for item in raw_env:
        if item.startswith(b"HERMES_HOME="):
            hermes_home = item.split(b"=", 1)[1].decode("utf-8", "replace").strip()
            break
    if not hermes_home:
        return None
    cfg_path = Path(hermes_home) / "config.yaml"
    try:
        text = cfg_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    try:
        import yaml
    except ImportError:
        yaml = None
    if yaml is not None:
        try:
            doc = yaml.safe_load(text)
            if isinstance(doc, dict) and isinstance(doc.get("agent"), dict):
                val = doc["agent"].get("reasoning_effort")
                return str(val).strip() or None if val is not None else None
        except Exception:
            pass
    in_agent = False
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if not line[0].isspace():
            in_agent = stripped == "agent:"
        elif in_agent and stripped.startswith("reasoning_effort:"):
            return stripped.split(":", 1)[1].strip().strip("\"'") or None
    return None


def panes(listener: Any, conn: Any) -> dict[str, dict[str, Any]]:
    """What the listener sees of each active, runtime-backed role the board declares."""
    seen: dict[str, dict[str, Any]] = {}
    result = conn.execute(ROLES_SQL)
    for row in (result.fetchall() if result is not None and hasattr(result, "fetchall") else []):
        get = row.get if isinstance(row, dict) else dict(zip(("name", "declared_target", "actual_target", "process_pid",
                                                              "process_start_time"), row)).get
        name = listener._decode_text(get("name"))
        target = listener._decode_text(get("actual_target") or get("declared_target") or "")
        pid, started = get("process_pid"), get("process_start_time")
        live = session_is_live(SessionIdentity(int(pid), int(started))) if pid and started is not None else None
        try:
            up = listener.target_exists(target) if target else None
        except Exception:  # a check that cannot be made says "unknown", never "down"
            up = None
        seen[name] = {"pane_up": up, "process_live": live, "model": model_of(int(pid)) if live else None,
                      "effort": effort_of(int(pid)) if live else None}
    return seen


def run(listener: Any, conn: Any, *, now: float | None = None) -> bool:
    """Publish when due; True when a publish was written."""
    now = time.monotonic() if now is None else now
    state = listener.__dict__.setdefault("_listener_health", {})
    backend = getattr(getattr(conn, "info", None), "backend_pid", None)
    if state.get("backend") != backend or "connected_at" not in state:
        state.update(backend=backend, connected_at=datetime.now(timezone.utc), published=None)
    if state["published"] is not None and now - state["published"] < INTERVAL:
        return False
    state["published"] = now
    try:
        started = _process_started_at()
        conn.execute("SELECT ticket_board.note_listener_health(%s, %s, %s, %s, %s::jsonb)",
                     (os.getpid(), started, state["connected_at"], BUILD_ID,
                      json.dumps(panes(listener, conn), sort_keys=True)))
        return True
    except Exception as exc:  # diagnostics never hold up a delivery
        listener.logger.warning("listener health not published: %s", exc)
        return False


def _process_started_at() -> datetime:
    """This process's own start, from its own /proc entry; the module's load time if that cannot be read."""
    try:
        identity = read_process(os.getpid())
        boot = next(float(line.split()[1]) for line in Path("/proc/stat").read_text().splitlines()
                    if line.startswith("btime "))
        return datetime.fromtimestamp(boot + identity.start_time / os.sysconf("SC_CLK_TCK"), tz=timezone.utc)
    except (OSError, StopIteration, ValueError, AttributeError):
        return PROCESS_STARTED_AT
