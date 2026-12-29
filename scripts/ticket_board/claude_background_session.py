"""Detect and recover a Claude Code role session moved to the background (SYRD-1024).

Measured offline on Claude Code 2.1.346 (tests/fixtures/syrd1024_claude_agent_view_screens.json):
pressing Left arrow on an empty prompt (or `/background`) spawns an on-demand
transient daemon (`claude daemon run --origin transient --spawned-by {...}`)
plus its detached helper sessions (`claude bg-pty-host --bg-pty-host ...`,
`claude bg-spare --bg-spare ...`) under the pane and replaces the normal
composer with Agent View (`❯ describe a task for a new session` over the
`enter to return · space to reply · ctrl+x to remove` footer). No busy hook
fires, so:

* the pane's hook still reads `idle` while the role is not at its prompt;
* the detached `claude daemon run` child used to be leased as ticket work and
  held every ticket notice behind it;
* interrupting that lease killed the daemon and stranded the role in Agent View.

Prevention at launch is `CLAUDE_CODE_DISABLE_AGENT_VIEW=1` in
`scripts/role_command.py` (verified live on 2.1.346: removes `· ← for agents`
and makes Left arrow a no-op with zero daemon processes). This module handles
roles that are already in that state (or launched without it):

1. Recognise Claude Code's background-session daemon and its detached helpers
   in raw `/proc` argv (`is_daemon_argv`, `is_daemon_helper_argv`) and in
   `execution_lease.sanitize_command` output (`is_daemon_command`, mirrored by
   SQL `ticket_board.is_runtime_daemon_command`).
2. Recognise Agent View / stranded backgrounded screens strictly from their
   fixed UI chrome (and never when the normal Claude composer is still drawn),
   so ordinary transcript prose, indented assistant paragraphs, and tool output
   quoting these messages never trigger.
3. Keep notices out of Agent View under `REASON = "claude_session_backgrounded"`
   (never ticket background work, never leased). Auto-recovery via
   `scripts/claude_session_recover.py` runs ONLY on a live `claude daemon run`
   child when the pane hook is `idle`, the normal composer is absent, and no
   non-daemon child work runs; screen-only detections (no live daemon) alert
   the Director once without killing the pane.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

from . import background_child, demand_start, execution_lease as lease, pane_composer, zai_plan
from .tmux_target import exact_tmux_target

#: Activity-gate defer reason when a Claude role's session is backgrounded (never ticket background work).
REASON = "claude_session_backgrounded"
RECOVERY_BACKOFF_ENV = "TICKET_BOARD_CLAUDE_BG_RECOVERY_BACKOFF_SECONDS"
DEFAULT_RECOVERY_BACKOFF_SECONDS = 300.0
RECOVER_SCRIPT = Path(__file__).resolve().parents[1] / "claude_session_recover.py"

_JS_RUNTIMES = frozenset({"node", "nodejs", "bun"})
_DAEMON_CMD_RE = re.compile(
    r"(?:^|\s|/)(?:(?:node|nodejs|bun)\s+\S*/)?claude\s+("
    r"daemon\s+run(?:\s|$)"
    r"|daemon\s+.*--origin(?:\s|=|$)"
    r"|.*--origin(?:\s|=|$).*--spawned-by(?:\s|=|$)"
    r"|.*--spawned-by(?:\s|=|$).*--origin(?:\s|=|$)"
    r"|.*--json-path(?:\s|=|$).*--origin(?:\s|=|$)"
    r"|.*--origin(?:\s|=|$).*--json-path(?:\s|=|$)"
    r"|\[redacted\]\s+\[redacted\]\s+--origin(?:\s|=|$)"
    r")",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class BackgroundedSession:
    """One Claude role pane whose session was moved to the background."""

    role: str
    target: str
    pane_pid: int
    pane_start_time: int
    daemon_pids: tuple[int, ...] = ()
    other_detached: tuple[int, ...] = ()
    reason: str = "daemon_child"
    hook_state: str = "idle"
    has_normal_composer: bool = False

    @property
    def episode(self) -> str:
        return f"{self.pane_pid}:{self.pane_start_time}"


def _claude_rest(argv: Sequence[str]) -> list[str] | None:
    parts = [str(part) for part in argv if str(part)]
    if not parts:
        return None
    index = 0
    if os.path.basename(parts[0]).lower() in _JS_RUNTIMES and len(parts) >= 2:
        index = 1
    if os.path.basename(parts[index]).lower() != "claude":
        return None
    return parts[index + 1:]


def is_daemon_argv(argv: Sequence[str]) -> bool:
    """Whether raw `/proc/<pid>/cmdline` argv is Claude Code's own background-session daemon."""
    rest = _claude_rest(argv)
    if not rest or len(rest) < 2 or rest[0] != "daemon":
        return False
    if rest[1] == "run":
        return True
    return any(arg == "--origin" or arg.startswith("--origin=") for arg in rest[1:])


def is_daemon_helper_argv(argv: Sequence[str]) -> bool:
    """Whether raw `/proc/<pid>/cmdline` argv is a transient daemon's own detached helper (`bg-pty-host`/`bg-spare`)."""
    rest = _claude_rest(argv)
    if not rest:
        return False
    if rest[0] in ("bg-pty-host", "bg-spare"):
        return any(arg in ("--bg-pty-host", "--bg-spare") for arg in rest[1:])
    return rest[0] in ("--bg-pty-host", "--bg-spare")


def is_daemon_or_helper_argv(argv: Sequence[str]) -> bool:
    """Whether `argv` is Claude Code's background-session daemon or one of its `bg-pty-host`/`bg-spare` helpers."""
    return is_daemon_argv(argv) or is_daemon_helper_argv(argv)


def is_daemon_command(command: str) -> bool:
    """Whether a raw or `sanitize_command`-redacted lease command is Claude Code's own daemon."""
    return bool(_DAEMON_CMD_RE.search(str(command or "")))


def _is_exited(proc_root: Path, pid: int) -> bool:
    try:
        stat = (proc_root / str(pid) / "stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return True
    return stat[stat.rfind(")") + 2:stat.rfind(")") + 3] in ("Z", "X")


def is_live_daemon_pid(pid: int, *, proc_root: Path = Path("/proc")) -> bool:
    """Whether `pid` is a live (non-zombie) Claude Code daemon process."""
    if pid <= 1 or _is_exited(proc_root, pid):
        return False
    return is_daemon_argv(background_child._argv(proc_root, pid))


def is_live_daemon_or_helper_pid(pid: int, *, proc_root: Path = Path("/proc")) -> bool:
    """Whether `pid` is a live (non-zombie) Claude Code daemon or `bg-pty-host`/`bg-spare` helper."""
    if pid <= 1 or _is_exited(proc_root, pid):
        return False
    return is_daemon_or_helper_argv(background_child._argv(proc_root, pid))


def _ancestor_in(pid: int, targets: set[int], parent_of: dict[int, int]) -> bool:
    cur, seen = parent_of.get(pid, 0), set()
    while cur > 1 and cur not in seen:
        if cur in targets:
            return True
        seen.add(cur)
        cur = parent_of.get(cur, 0)
    return False


def partition_detached(
    sample: Any,
    *,
    table: Sequence[Any] = (),
    proc_root: Path = Path("/proc"),
) -> tuple[tuple[int, ...], tuple[int, ...]]:
    """Split live detached sessions in `sample` into `(daemon_roots, other_roots)`.

    Claude Code 2.1.346's transient daemon spawns detached `bg-pty-host` and
    `bg-spare` child sessions under itself. Those are folded into `daemon_roots`
    (by `ppid` ancestry in `table` and by `is_daemon_helper_argv`) so they are
    neither leased as ticket work nor mistaken for non-daemon child work.
    """
    if not getattr(sample, "observed", False) or not getattr(sample, "detached", ()):
        return (), ()
    session_of = dict(getattr(sample, "sessions", ()) or ())
    started = dict(getattr(sample, "starts", ()) or ())
    parent_of = {int(row[0]): int(row[1]) for row in table if len(row) >= 2}
    groups: dict[int, list[int]] = {}
    for pid in sorted(set(sample.detached)):
        if _is_exited(proc_root, pid):
            continue
        sid = session_of.get(pid, pid)
        groups.setdefault(sid, []).append(pid)
    roots: list[tuple[int, list[int]]] = []
    daemon_member_pids: set[int] = set()
    for sid, members in sorted(groups.items()):
        known = [pid for pid in members if started.get(pid, 0.0) > 0]
        root = sid if sid in members else min(known or members, key=lambda pid: (started.get(pid, 0.0), pid))
        roots.append((root, members))
        if any(is_daemon_or_helper_argv(background_child._argv(proc_root, pid)) for pid in members):
            daemon_member_pids.update(members)
    daemon_roots: list[int] = []
    other_roots: list[int] = []
    for root, members in roots:
        if any(pid in daemon_member_pids for pid in members) or (
            daemon_member_pids and any(_ancestor_in(pid, daemon_member_pids, parent_of) for pid in members)
        ):
            daemon_roots.append(root)
        else:
            other_roots.append(root)
    return tuple(daemon_roots), tuple(other_roots)


def _is_agent_view_footer(line: str) -> bool:
    low = line.lower()
    return "enter to return" in low and ("space to reply" in low or "ctrl+x to remove" in low)


def _ruled_composer_bounds(rows: list[str]) -> tuple[int, int] | None:
    rules = [idx for idx, line in enumerate(rows) if line.count("─") >= 40 and not pane_composer.box_border(line)]
    if len(rules) < 2:
        return None
    top, bottom = rules[-2], rules[-1]
    if bottom - top > 12:
        return None
    return top, bottom


def has_normal_claude_composer(lines: Sequence[str]) -> bool:
    """Whether the bottom of the screen shows an ordinary Claude Code composer (not Agent View).

    Measured on Claude Code 2.1.346: an interactive session always draws a ruled
    `❯` composer above its normal footer (`bypass permissions on` / `? for shortcuts`),
    whereas Agent View replaces the composer placeholder with
    `❯ describe a task for a new session` and draws the Agent View footer
    (`enter to return · space to reply · ctrl+x to remove`).
    """
    rows = [str(line).replace("\xa0", " ").rstrip() for line in lines]
    non_empty = [line for line in rows if line.strip()]
    if not non_empty:
        return False
    tail = non_empty[-3:]
    if any(_is_agent_view_footer(line) for line in tail):
        return False
    bounds = _ruled_composer_bounds(rows)
    if bounds is not None:
        top, bottom = bounds
        inner = [rows[idx].strip() for idx in range(top + 1, bottom) if rows[idx].strip()]
        if any(line.lower() == "❯ describe a task for a new session" for line in inner):
            return False
        if any(line.startswith(("❯", ">")) for line in inner):
            return True
    # Compact/unruled fallback: `❯` prompt directly above standard Claude footer
    last_low = tail[-1].lower()
    if ("? for shortcuts" in last_low or "bypass permissions on" in last_low) and any(
        line.lstrip().startswith("❯") and line.strip().lower() != "❯ describe a task for a new session"
        for line in non_empty[-4:-1]
    ):
        return True
    return False


def screen_shows_backgrounded(lines: Sequence[str]) -> bool:
    """Whether captured pane lines show Claude Code's Agent View / stranded backgrounded screen.

    Anchored strictly to real Claude Code 2.1.346 UI chrome and column layout:
    * Matches Agent View's fixed bottom chrome (`enter to return` + `space to reply`
      or `ctrl+x to remove` footer, or the ruled `❯ describe a task for a new session`
      composer paired with Agent View's top banner/sections).
    * Immediately returns False whenever `has_normal_claude_composer(lines)` is True,
      so ordinary assistant prose, indented paragraphs, wrapped sentences and tool
      output quoting these strings can NEVER match.
    * When no normal composer is present, matches only column-0 stranded banners
      (never indented transcript lines) or exact Agent View top/starting banners.
    """
    rows = [str(line).replace("\xa0", " ").rstrip() for line in lines]
    non_empty = [line for line in rows if line.strip()]
    if not non_empty:
        return False
    tail = non_empty[-3:]
    # 1) Real Claude Code 2.1.346 Agent View fixed bottom footer (captured live)
    if any(_is_agent_view_footer(line) for line in tail):
        return True
    # 2) Agent View ruled composer placeholder paired with Agent View header/banner
    bounds = _ruled_composer_bounds(rows)
    if bounds is not None:
        top, bottom = bounds
        inner = [rows[idx].strip().lower() for idx in range(top + 1, bottom) if rows[idx].strip()]
        if "❯ describe a task for a new session" in inner:
            above = [line.lower() for line in rows[:top] if line.strip()]
            if any(
                "your session moved to the background · enter to open" in line
                or line.startswith("  needs input")
                or "new sessions:" in line
                for line in above
            ):
                return True
    # 3) If the normal Claude composer is drawn at the bottom, anything above it is transcript text!
    if has_normal_claude_composer(rows):
        return False
    # 4) No normal composer: check unindented (column-0) or exact Agent View stranded screens
    norm = [line.replace("\u2019", "'").replace("\u2018", "'") for line in non_empty]
    low = [line.lower() for line in norm]
    # Exact live 2.1.346 top banner (2-space indent + key-hint separator) or starting screen
    if any(
        line.startswith("  your session moved to the background · enter to open · esc to return")
        or line == "  session is starting · ctrl+z to detach"
        for line in low
    ):
        return True
    # Column-0 banners (NO leading-indentation stripping: indented assistant prose/tool output never starts at col 0)
    if any(line.startswith("your session moved to the background. resume it with: claude --resume") for line in low):
        return True
    has_col0_moved = any(line.startswith("your session moved to the background") for line in low)
    has_col0_cant_start = any(line.startswith(("session can't start", "couldn't attach")) for line in low)
    return has_col0_moved and has_col0_cant_start


def _is_claude_target(gate: Any, target: str, state: Any = None) -> bool:
    expected = gate._expected_runtime_for_target(target) if hasattr(gate, "_expected_runtime_for_target") else ""
    if expected:
        return expected in zai_plan.CLAUDE_CODE_RUNTIMES
    source = getattr(state, "source", "") if state is not None else ""
    return bool(source) and (gate._runtime_for_source(source) if hasattr(gate, "_runtime_for_source") else "") in zai_plan.CLAUDE_CODE_RUNTIMES


def gate_trace(gate: Any, target: str, state: Any) -> Any:
    """ActivityTrace(True, REASON) when a Claude pane's captured screen shows Agent View / backgrounded UI; else None.

    Uses only the capture already taken by `_target_cursor_state` (zero extra
    tmux or /proc calls). When the pane shows its normal Claude composer (e.g.
    after Left -> Enter, where `claude daemon run` stays alive behind a working
    prompt), returns None so notices deliver normally (SYRD-1024 F2).
    """
    if not _is_claude_target(gate, target, state):
        return None
    lines = gate.__dict__.get("_claude_screen_lines", {}).get(target)
    if not lines or not screen_shows_backgrounded(lines):
        return None
    from . import notify_listener as nl

    return nl.ActivityTrace(True, REASON)


def filter_child_sample(gate: Any, target: str, sample: Any) -> tuple[Any, Any]:
    """Handle Claude daemon + helper children inside `child_work_trace`.

    * If no live Claude daemon / helper is in `sample`: returns `(None, sample)`
      without reading the process table again.
    * If the pane is NOT at a normal composer (e.g. Agent View): returns
      `(ActivityTrace(True, REASON), sample)` so notices stay out of Agent View.
    * If the pane IS at a normal composer (after Left -> Enter, where the
      transient daemon stays alive behind a working prompt): strips only the
      daemon and `bg-pty-host`/`bg-spare` PIDs from `sample` so notices deliver
      normally while any real non-daemon child work still holds on `pane_child_work`.
    """
    if not _is_claude_target(gate, target) or not getattr(sample, "detached", ()):
        return None, sample
    proc_root = Path(gate.proc_root)
    daemon_roots, _ = partition_detached(sample, proc_root=proc_root)
    if not daemon_roots:
        return None, sample
    from . import notify_listener as nl

    lines = gate.__dict__.get("_claude_screen_lines", {}).get(target)
    if not (lines and has_normal_claude_composer(lines)):
        return nl.ActivityTrace(True, REASON), sample
    table = list(gate.process_table_reader()) if callable(getattr(gate, "process_table_reader", None)) else []
    daemon_roots, _ = partition_detached(sample, table=table, proc_root=proc_root)
    session_of = dict(getattr(sample, "sessions", ()) or ())
    parent_of = {int(row[0]): int(row[1]) for row in table if len(row) >= 2}
    daemon_sids = {session_of.get(pid, pid) for pid in daemon_roots}
    daemon_pids = {
        pid for pid in sample.pids
        if pid in daemon_roots
        or session_of.get(pid) in daemon_sids
        or is_daemon_or_helper_argv(background_child._argv(proc_root, pid))
        or _ancestor_in(pid, set(daemon_roots), parent_of)
    }
    if not daemon_pids:
        return None, sample
    kept_pids = sample.pids - daemon_pids
    kept_cpu = tuple((pid, cpu) for pid, cpu in sample.cpu_by_pid if pid not in daemon_pids)
    filtered = nl.ChildWorkSample(
        observed=sample.observed,
        pids=kept_pids,
        cpu_ticks=sum(cpu for _, cpu in kept_cpu),
        detached=sample.detached - daemon_pids,
        starts=tuple((pid, ts) for pid, ts in sample.starts if pid not in daemon_pids),
        cpu_by_pid=kept_cpu,
        sessions=tuple((pid, sid) for pid, sid in sample.sessions if pid not in daemon_pids),
    )
    return None, filtered


def _capture_lines(gate: Any, target: str) -> list[str]:
    runner = getattr(gate, "capture_pane_runner", None)
    if not callable(runner):
        return []
    try:
        proc = runner(
            ["tmux", "capture-pane", "-p", "-t", exact_tmux_target(target)],
            check=True, text=True, capture_output=True, timeout=2.0,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    return str(getattr(proc, "stdout", "") or "").splitlines()


def detect(
    gate: Any,
    role: str,
    target: str,
    *,
    runtime: str,
    table: Sequence[Any],
    proc_root: Path,
    capture_screen: bool = True,
) -> BackgroundedSession | None:
    """Detect whether Claude role `role` has moved its session into the background."""
    if str(runtime or "").strip().lower() not in zai_plan.CLAUDE_CODE_RUNTIMES:
        return None
    pane_pid = gate._pane_pid(target)
    if pane_pid is None:
        return None
    pane_start = lease.start_ticks(pane_pid, proc_root)
    identities = getattr(gate, "role_identities", None) or {}
    identity = identities.get(role)
    if identity is not None and (pane_pid, pane_start) != (identity.pid, identity.start_time):
        return None
    state = gate.state_store.read(target) if hasattr(gate, "state_store") else None
    hook_state = str(getattr(state, "state", "") or "unknown")
    from . import notify_listener as nl

    sample = nl.descendant_work_sample(pane_pid, list(table))
    daemon_roots, other_roots = partition_detached(sample, table=table, proc_root=proc_root)
    lines = _capture_lines(gate, target) if capture_screen else []
    normal_composer = has_normal_claude_composer(lines) if lines else False
    if daemon_roots:
        return BackgroundedSession(
            role, target, pane_pid, pane_start, daemon_roots, other_roots, "daemon_child",
            hook_state=hook_state, has_normal_composer=normal_composer,
        )
    if capture_screen and screen_shows_backgrounded(lines):
        return BackgroundedSession(
            role, target, pane_pid, pane_start, (), other_roots, "backgrounded_screen",
            hook_state=hook_state, has_normal_composer=normal_composer,
        )
    return None


def _backoff_seconds(environ: Any) -> float:
    raw = str((environ or os.environ).get(RECOVERY_BACKOFF_ENV) or "").strip()
    try:
        value = float(raw) if raw else DEFAULT_RECOVERY_BACKOFF_SECONDS
    except ValueError:
        return DEFAULT_RECOVERY_BACKOFF_SECONDS
    return value if value >= 0 else DEFAULT_RECOVERY_BACKOFF_SECONDS


def _note_present(listener: Any, conn: Any) -> bool:
    present = getattr(listener, "_claude_bg_note_present", None)
    if present is None:
        row = conn.execute(
            "SELECT to_regprocedure('ticket_board.note_backgrounded_role_session(text, text, text, text)') IS NOT NULL"
        ).fetchone()
        val = (next(iter(row.values())) if isinstance(row, dict) else row[0]) if row else False
        present = listener._claude_bg_note_present = val is True or val in ("t", b"t", 1)
    return present


def _alert_director(listener: Any, conn: Any, role: str, episode: str, message: str, *, ticket_id: str = "") -> bool:
    if not _note_present(listener, conn):
        return False
    row = conn.execute(
        "SELECT ticket_board.note_backgrounded_role_session(%s, %s, %s, %s)",
        (role, episode, ticket_id or None, message),
    ).fetchone()
    val = (next(iter(row.values())) if isinstance(row, dict) else row[0]) if row else False
    return bool(val is True or val in ("t", b"t", 1))


def _runtime_for_role(listener: Any, gate: Any, role: str) -> str:
    runtimes = getattr(gate, "role_runtimes", None) or {}
    if role in runtimes:
        return str(runtimes[role] or "").strip().lower()
    for entry in ((getattr(listener, "workflow", None) or {}).get("roles") or []):
        if isinstance(entry, dict) and entry.get("name") == role:
            return str(entry.get("runtime") or "").strip().lower()
    return ""


def _report_recovery(listener: Any, conn: Any, child: Any) -> None:
    child.wait()
    out = err = ""
    for handle, name in zip(getattr(child, "outputs", None) or (), ("out", "err")):
        handle.seek(0)
        if name == "out":
            out = handle.read()
        else:
            err = handle.read()
        handle.close()
    role = getattr(child, "role", "")
    episode = getattr(child, "episode", "")
    project = str(getattr(listener, "project", "") or "")
    lines = [line for line in str(out or "").strip().splitlines() if line.strip()]
    answer: dict[str, Any] = {}
    if lines:
        import json

        try:
            parsed = json.loads(lines[-1])
            if isinstance(parsed, dict):
                answer = parsed
        except ValueError:
            pass
    status = str(answer.get("status") or "")
    detail = str(answer.get("detail") or err or "").strip()[-400:]
    if status == "recovered":
        listener.logger.info("Claude background session recovery: restarted %s (%s)", role, detail or "ok")
        _alert_director(
            listener, conn, role, f"recovered:{episode}",
            f"{role}'s Claude Code session had moved into the background (Agent View / claude daemon run) and was "
            f"automatically recovered by restarting its pane on the launcher's recorded session id ({detail or 'ok'}; "
            f"any turns taken inside a daemon fork after returning from Agent View are not carried into that recorded id).",
        )
    elif status == "already_healthy":
        listener.logger.info("Claude background session recovery: %s already healthy (%s)", role, detail)
    else:
        listener.logger.warning("Claude background session recovery for %s did not recover (rc=%s): %s",
                                role, child.returncode, detail)
        cmd = f"switchyard restart-role {project} {role}" if project else f"switchyard restart-role <project> {role}"
        _alert_director(
            listener, conn, role, f"failed:{episode}",
            f"{role}'s Claude Code session moved into the background (not at its prompt), and automatic recovery "
            f"did not complete ({detail or f'exit {child.returncode}'}). Do NOT interrupt its daemon lease; recover "
            f"with `{cmd}`.",
        )


def run(
    listener: Any,
    conn: Any,
    *,
    environ: Any = None,
    spawn: Callable[..., Any] | None = None,
    clock: Callable[[], float] | None = None,
) -> int:
    """One listener pass: detect backgrounded Claude role sessions and recover or alert. Returns actions taken."""
    gate = getattr(listener.activity_gate, "__self__", None)
    if gate is None or not hasattr(gate, "process_table_reader") or not getattr(gate, "role_targets", None):
        return 0
    environ = os.environ if environ is None else environ
    spawn = subprocess.Popen if spawn is None else spawn
    clock = time.monotonic if clock is None else clock
    actions = 0
    try:
        child = getattr(listener, "_claude_bg_recover_child", None)
        if child is not None:
            if child.poll() is None:
                return 0  # one recovery child in flight at a time
            _report_recovery(listener, conn, child)
            listener._claude_bg_recover_child = None
        # Pass-scoped process table (SYRD-1263): once-per-pass background-session detection; any process
        # starting or ending mid-pass is seen on the next pass. `filter_child_sample` keeps a fresh read.
        table_fn = getattr(gate, "pass_process_table", gate.process_table_reader)
        table = list(table_fn())
        proc_root = Path(gate.proc_root)
        backoff = _backoff_seconds(environ)
        last_attempt: dict[str, float] = listener.__dict__.setdefault("_claude_bg_recovery_at", {})
        has_authority = str(environ.get("TICKET_BOARD_PROCESS_AUTHORITY") or "").strip() == "1"
        project = str(getattr(listener, "project", "") or "")
        for role, target in sorted(gate.role_targets.items()):
            if role == "director":
                continue
            runtime = _runtime_for_role(listener, gate, role)
            if runtime not in zai_plan.CLAUDE_CODE_RUNTIMES:
                continue
            detected = detect(gate, role, target, runtime=runtime, table=table, proc_root=proc_root)
            if detected is None:
                continue
            cmd = f"switchyard restart-role {project} {role}" if project else f"switchyard restart-role <project> {role}"
            # Never auto-recover a pane whose hook says busy/blocked or whose normal composer is still visible.
            if detected.hook_state != "idle" or detected.has_normal_composer:
                continue
            # Screen-only detection (no live `claude daemon run` child): alert the Director once; never auto-kill.
            if detected.reason != "daemon_child":
                if _alert_director(
                    listener, conn, role, f"screen_only:{detected.episode}",
                    f"{role}'s pane is showing Claude Code's background-session / Agent View screen without a live "
                    f"`claude daemon run` child, so it is not at its prompt. Automatic restart only runs for a live "
                    f"daemon child; recover with `{cmd}`, which resumes the launcher's recorded session id (any turns "
                    f"taken inside a daemon fork after returning from Agent View remain in the fork).",
                ):
                    actions += 1
                continue
            if detected.other_detached:
                pids = ", ".join(map(str, detected.other_detached))
                if _alert_director(
                    listener, conn, role, f"blocked:{detected.episode}",
                    f"{role}'s Claude Code session moved to the background ({detected.reason}), so it is not at its "
                    f"prompt, but non-daemon child work (pid {pids}) is still running under its pane so automatic "
                    f"recovery waited. Do NOT run interrupt-lease on the Claude daemon; once that work ends, recover "
                    f"with `{cmd}`.",
                ):
                    actions += 1
                continue
            if not has_authority:
                if _alert_director(
                    listener, conn, role, f"no_authority:{detected.episode}",
                    f"{role}'s Claude Code session moved to the background ({detected.reason}), so its pane reads idle "
                    f"while it is not at its prompt. Do NOT run interrupt-lease on its daemon; recover with `{cmd}`, "
                    f"which resumes the launcher's recorded session id (any turns taken inside a daemon fork after "
                    f"returning from Agent View remain in the fork).",
                ):
                    actions += 1
                continue
            if clock() - last_attempt.get(role, float("-inf")) < backoff:
                continue
            try:
                config_path = demand_start._config_path(project, environ)
                out, err = tempfile.TemporaryFile("w+"), tempfile.TemporaryFile("w+")
                proc = spawn(
                    [sys.executable, str(RECOVER_SCRIPT), "recover", project, "--config", str(config_path),
                     "--role", role],
                    stdin=subprocess.DEVNULL, stdout=out, stderr=err, text=True, start_new_session=True,
                )
                proc.outputs = (out, err)
                proc.role = role
                proc.episode = detected.episode
                listener._claude_bg_recover_child = proc
                last_attempt[role] = clock()
                listener.logger.info("Claude background session detected on %s (%s); starting recovery",
                                     role, detected.reason)
                actions += 1
                break  # one recovery child at a time
            except Exception as exc:  # logged, never fatal
                listener.logger.warning("Claude background session recovery for %s could not start: %s", role, exc)
                last_attempt[role] = clock()
                if _alert_director(
                    listener, conn, role, f"spawn_failed:{detected.episode}",
                    f"{role}'s Claude Code session moved to the background ({detected.reason}), and automatic recovery "
                    f"could not start ({exc}). Do NOT interrupt its daemon lease; recover with `{cmd}`.",
                ):
                    actions += 1
    except Exception as exc:  # never fatal to the listener pass
        listener.logger.warning("Claude background session pass failed: %s", exc)
    return actions
