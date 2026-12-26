"""Whether a role's pane is at work, for `switchyard restart-role` (SYRD-1128): why it may not be ended now, or ''.

The activity gate answers for a notice, and holding one costs nothing, so it says busy whenever it cannot tell. A
restart that is refused that way has to be done by hand: on 2026-12-24 four idle backup panes were refused as "working",
and the Director quit each CLI in its pane. Two states were behind it, both measured on agy 1.6.1
(tests/fixtures/syrd1128_agy_interrupt.json):

* **An interrupted turn.** Esc runs no hook, so the record says busy for ever. For Claude and Codex the gate looks at the
  screen once that record is old, and since SYRD-1183 for agy.
* **No record.** agy runs no hook until its first turn, so a pane the launcher did not seed has no record at all.

In both the pane may be ended only on proof that it is idle, each part of it seen now: the screen is still, an empty
prompt is on it with the footer its CLI draws there, no sign of a turn beside it, and no question is open. A record less
than two minutes old is a live turn, whatever the screen shows.

**A turn the screen shows refuses a restart whatever the record says.** What a screen says of a turn is read by
`scripts/ticket_board/turn_screen.py`, which the gate asks too (SYRD-1183).

**A command still running from the pane refuses a restart whatever the record says**, for the restart would end it. A
turn that ended, or was interrupted, leaves its background commands running, and the gate's word is about the turn.
What counts was measured per CLI: Claude Code and Codex start each tool command in a session of its own; agy starts it as
its own child, in the pane's session, with one pipe for its output and its errors. The CLIs' own helpers are not commands:
Claude's background-session daemon, Codex's app-server and its code-mode host, and the MCP servers agy is configured with,
which it gives three pipes of their own.

A refusal says what was seen. One that rests on an old record, with nothing seen now, says that and the record's age.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

#: A command must be there on two looks this far apart: one that ends in between is not still running.
LOOK_AGAIN_SECONDS = 0.6
BY_HAND = "If it is idle, quit its CLI in the pane and run this command again"
MOVING = "is working: its screen is changing; restart it when it is idle"
TURN = 'is working: its screen shows a turn ("esc to interrupt"); restart it when it is idle'
DRAFT = "has text in its prompt that was not sent; send or clear it, then restart the role"
UNREADABLE = "its screen could not be read"


def _ago(seconds: float) -> str:
    minutes = int(max(seconds, 0.0)) // 60
    if minutes < 2:
        return f"{int(max(seconds, 0.0))} s ago"
    return f"{minutes} min ago" if minutes < 120 else f"{minutes // 60} h {minutes % 60} min ago"


def _question(kind: str) -> str:
    from scripts.ticket_board import provider_prompt

    what, remedy = provider_prompt.KINDS[kind]
    return f"is stopped at a question: its screen shows {what}: {remedy}"


def _look(gate: Any, target: str) -> tuple[list[str], int, int] | None:
    """The pane's screen and its cursor; None when they cannot be read."""
    from scripts.ticket_board.tmux_target import exact_tmux_target

    try:
        at = gate.cursor_position_runner(
            ["tmux", "display-message", "-p", "-t", exact_tmux_target(target), "#{cursor_x} #{cursor_y}"],
            check=True, text=True, capture_output=True, timeout=2.0).stdout.split()
        lines = gate.capture_pane_runner(["tmux", "capture-pane", "-p", "-t", exact_tmux_target(target)],
                                         check=True, text=True, capture_output=True, timeout=2.0).stdout.splitlines()
        return lines, int(at[0]), int(at[1])
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return None


def _screen(gate: Any, target: str) -> tuple[str, str]:
    """('', '') when the pane is still and shows an empty, idle prompt; else (what was seen in it now, '') or, when
    nothing seen settles it, ('', what the screen fails to show)."""
    from scripts.ticket_board import pane_composer, provider_prompt, turn_screen

    moving = gate._working_timer_idle_probe_trace(target)
    if moving.busy and moving.reason == "pane_content_changed":
        return MOVING, ""
    seen = _look(gate, target)
    if seen is None:
        return "", UNREADABLE
    lines, x, y = seen
    question = provider_prompt.open_prompt(lines)
    if question is not None:
        return _question(question.kind), ""
    if turn_screen.shows_turn(lines, y):
        return TURN, ""
    if pane_composer.composing(lines, x, y):
        return DRAFT, ""
    if moving.busy or y >= len(lines) or not turn_screen.idle_prompt(lines, y):
        return "", "its screen does not show an idle prompt"
    return "", ""


def _helper(pid: int, proc_root: Path) -> bool:
    """Claude Code's background-session daemon or Codex's app-server, which each CLI keeps in a session of its own."""
    from scripts.ticket_board import background_child, claude_background_session as cbs

    argv = background_child._argv(proc_root, pid)
    return cbs.is_daemon_or_helper_argv(argv) or (
        bool(argv) and os.path.basename(argv[0]) == "codex" and "app-server" in argv[1:])


def _agy_server(pid: int, proc_root: Path) -> bool:
    """Whether agy's child `pid` is an MCP server it is configured with: stdin, stdout and stderr on three pipes. A
    command's stdout and stderr are one pipe, or what its own redirection made them; unreadable is no server."""
    try:
        ends = [os.readlink(proc_root / str(pid) / "fd" / str(fd)) for fd in range(3)]
    except OSError:
        return False
    return all(end.startswith("pipe:") for end in ends) and len(set(ends)) == 3


def running_commands(pane_pid: int, proc_root: Path) -> dict[int, int]:
    """The commands running under the pane that its CLI started, as pid -> start time: each one's own top process."""
    from scripts import role_restart

    table, tree = role_restart._table(proc_root), role_restart.pane_tree(pane_pid, proc_root)
    session = role_restart._session(pane_pid, proc_root)
    found = {}
    for pid, start in tree.items():
        parent = table[pid][0] if pid in table else 0
        if pid == pane_pid or role_restart._session(parent, proc_root) != session:
            continue  # the pane's own root, or part of a command already counted by its top process
        if role_restart._session(pid, proc_root) != session:
            command = not _helper(pid, proc_root)
        else:
            command = role_restart._argv0(parent, proc_root) == "agy" and not _agy_server(pid, proc_root)
        if command:
            found[pid] = start
    return found


def _commands(gate: Any, target: str) -> str:
    from scripts import role_restart

    pane_pid, root = gate._pane_pid(target), Path(gate.proc_root)
    if pane_pid is None:
        return ""  # the pane has ended: nothing runs from it
    first = running_commands(pane_pid, root)
    if not first:
        return ""
    gate.sleeper(LOOK_AGAIN_SECONDS)
    still = [pid for pid, start in running_commands(pane_pid, root).items() if first.get(pid) == start]
    named = ", ".join(f"{pid} {role_restart._name(pid, root)}".strip() for pid in sorted(still))
    return (f"has a command still running from its pane, which its restart would end (pid {named}); restart it when that "
            "has ended, or stop it first") if still else ""


def _refused(gate: Any, state: Any, trace: Any) -> str:
    """The gate's own busy verdict, said as what it rests on."""
    from scripts.ticket_board import provider_prompt, turn_screen

    kind = trace.reason.removeprefix(provider_prompt.PROVIDER_PROMPT_PREFIX)
    if kind != trace.reason and kind in provider_prompt.KINDS:
        return _question(kind)
    if trace.reason in ("hook_busy", "hook_blocked"):
        return _recorded(gate, state, "")
    if trace.reason in ("cursor_state_unavailable", "working_timer_unobservable"):
        return _recorded(gate, state, UNREADABLE)
    if trace.reason == turn_screen.REASON:
        return TURN
    if trace.reason == "human_composing":
        return DRAFT
    if trace.reason.endswith("pane_content_changed"):
        return MOVING
    return f"is working ({trace.reason}); restart it when it is idle"


def _word_age(gate: Any, state: Any) -> float:
    """How long ago a hook last spoke about the pane: its record, or a tool call of the turn since."""
    from scripts.ticket_board import stall_episode

    now = gate.wall_time()
    return now - stall_episode.hook_word_at(gate, state, now)


def _recorded(gate: Any, state: Any, screen: str) -> str:
    """A refusal that rests on the pane's record: a turn while it is recent, and once it is old only that record."""
    age = _word_age(gate, state)
    said = f"its last hook ({state.source}) said {state.state} {_ago(age)}"
    if age < gate.stale_codex_busy_hook_seconds:
        return f"is working: {said}; restart it when it is idle"
    return (f"may be working, but that rests on an old record, not on work seen now: {said}, and nothing since"
            f"{f'; {screen}' if screen else ''}. {BY_HAND}")


def why_busy(gate: Any, target: str) -> str:
    """'' when nothing in the pane is at work, else why it may not be restarted, to follow the role's name."""
    from scripts.ticket_board import claude_background_session as cbs, turn_screen

    busy = gate.is_busy(target)
    trace, state = gate.last_trace(target), gate.state_store.read(target)
    if busy:
        if trace.reason == cbs.REASON:
            return ""  # SYRD-1024: a backgrounded Claude session is not working, and a restart is its recovery
        interrupted = (trace.reason == "hook_busy" and state is not None and state.source.startswith("gemini.")
                       and _word_age(gate, state) >= gate.stale_codex_busy_hook_seconds)
        if trace.reason != "no_hook_state" and not interrupted:
            return _refused(gate, state, trace)
        seen, lacking = _screen(gate, target)
        if seen:
            return seen
        if lacking:
            return _recorded(gate, state, lacking) if state is not None else (
                f"has no recorded state, and {lacking}, so nothing says whether it works. {BY_HAND}")
        if gate.state_store.read(target) != state:
            return "is working: a hook spoke while this looked at its pane; restart it when it is idle"
    elif gate._pane_pid(target) is not None:  # a pane that has ended shows nothing, and nothing runs in it
        shown = _look(gate, target)
        if shown is None:
            return f"may be working: {UNREADABLE}. {BY_HAND}"
        if turn_screen.shows_turn(shown[0], shown[2]):
            return TURN
    return _commands(gate, target)
