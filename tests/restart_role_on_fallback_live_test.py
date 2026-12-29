#!/usr/bin/env python3
"""SYRD-1184: `restart-role` on a role that runs on a fallback of another runtime, on real panes and a real board.

On syrd (2026-12-25) main was idle on its fallback (`claude`), its own runtime being `claude-sdk`, and `switchyard
restart-role` answered "live pane command does not match configured CLI; rerun with --force to override". The command
builds its replacement from the launcher entry, which names the role's own program, and it has no `--force`.

The rig is `provider_fallback_live_start_test.py`'s: a private tmux server, stand-in CLIs that only wait, a real board
and listener, the launcher's own start. For claude-sdk to claude, claude to agy and agy to claude, the role is moved to
its fallback by the listener's own pass and handed its ticket, and then:

* `restart-role --dry-run` says it would restart it on the fallback, and `restart-role` does: a new pane on the
  fallback's program, model, effort and billing, resuming the fallback's conversation.
  The board still records the fallback, the listener leaves it so, and the role returns to its own provider as before.
* A role on its own provider restarts as before.
* A pane that runs neither program is refused, by the dry run too, the refusal names both, and nothing is ended. No
  message names `--force` to a command that has none; `pane reload`, which has it, still does.
* A pane that is gone is started on the fallback, with the effort the switch recorded.
* A role the launcher would not start again is refused, dry run too, and keeps its pane.
* After a reboot, `start` brings up the launcher entry's program, not the fallback: the listener then ends the board's
  record of the fallback, and the role stays on its own provider until that provider refuses a turn again. A
  `restart-role` before any `start` -- the pane gone, the board up -- starts the fallback instead.
"""

from __future__ import annotations

import contextlib
import dataclasses
import io
import json
import os
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest import mock

import fixture_processes
import provider_fallback_live_start_test as rig
from provider_fallback_live_start_test import ACCOUNT, Project, check, text

CONVERSATION = "5f0d7c1e-9b0a-4a57-8f57-2f0f3c1d9a11"
#: (the role's own runtime, its fallback, the fallback's model, its effort, the argument that resumes a conversation)
PAIRS = {
    "sdk-to-claude": ("claude-sdk", "claude", "claude-opus-5-6", "high", "--resume"),
    "claude-to-agy": ("claude", "agy", "gemini-4-neon-high", "", "--conversation"),
    "agy-to-claude": ("agy", "claude", "claude-opus-5-6", "high", "--resume"),
}


def restart(p: Project, *, dry_run: bool = False, while_holding: tuple[str, ...] = (),
            opener: Any = None) -> tuple[int, str]:
    """`switchyard restart-role pgu main`, from the role that may: (its exit code, all it says)."""
    from scripts import role_restart

    lines: list[str] = []
    heard = io.StringIO()
    with mock.patch.object(role_restart, "caller_authority", lambda *_a, **_k: ""), \
            mock.patch.object(p.launcher, "default_pane_state_dir_for_user", lambda *_a, **_k: p.tmp / "panes"), \
            contextlib.redirect_stderr(heard):
        code = role_restart.restart_role_command(p.config, config_path=p.config_path, role_name="main",
                                                 while_holding=while_holding, dry_run=dry_run, opener=opener or p.opener,
                                                 print_func=lines.append)
    return code, "\n".join([*lines, heard.getvalue()])


def pane(p: Project) -> tuple[int, list[str]]:
    """(the pane's process, the words of every command under it)."""
    pid = p.launcher.pane_pid_for_role(p.role) or 0
    return pid, [word for argv in p.launcher.process_tree_argvs(pid) for word in argv]


def after(words: list[str], flag: str) -> str:
    return words[words.index(flag) + 1] if flag in words and words.index(flag) + 1 < len(words) else ""


def settled(p: Project, cli: str) -> None:
    end = time.monotonic() + 60
    while p.running() != cli and time.monotonic() < end:
        time.sleep(0.1)


def to_fallback(p: Project) -> tuple[str, int]:
    """The role on its fallback, as the listener puts it there, with its ticket handed over: (ticket, hold)."""
    ticket = p.ticket()
    p.start_primary()
    from scripts import role_restart

    role_restart.reconnect_slots(p.config, config_path=p.config_path, role_name="main", runner=subprocess.run,
                                 print_func=print)
    hold = p.out_of_quota()
    check(p.fallback_pass() == 1 and p.answers[-1]["status"] == "switched", f"on its fallback: {p.answers}")
    settled(p, p.fallback)
    got = p.deliver()
    check(any(ticket in message for message in got), f"the fallback pane has its ticket: {got}")
    return ticket, hold


def end_hold(p: Project, ticket: str, hold: int) -> None:
    """The account answers, between tickets: the role goes back to its own provider, as before this ticket."""
    p.fixture.post_json(p.base, f"/api/tickets/{ticket}/actions/defer", {"reason": "between tickets"}, caller="director")
    ended = p.conn.execute("SELECT ticket_board.end_provider_holds_on_account(%s, clock_timestamp(), 'director', '', '{}')",
                           (ACCOUNT,)).fetchone()[0]
    ended = json.loads(text(ended)) if not isinstance(ended, list) else ended
    check(ended == [{"hold": hold, "role": "main"}], f"the account answered: {ended}")
    acted = p.fallback_pass()
    check(acted == 1 and p.answers[-1]["status"] == "restored" and p.running() == p.primary
          and p.fallback_state()["mode"] == "primary", f"back on its own provider: {p.answers[-1]} {p.fallback_state()}")


def remember(p: Project) -> None:
    """What the fallback pane leaves after its first turn: its hook's record, and the provider's own conversation."""
    from scripts import provider_resume, team_launcher as launcher

    path = launcher.role_session_dir(p.config, p.role) / launcher.session_file_name(p.role.target)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"target": p.role.target, "session_id": CONVERSATION, "source": "test",
                                "updated_at": time.time()}))
    path.chmod(0o600)
    if p.fallback == "claude":
        kept = provider_resume._claude_project_dir_for_workdir(str(p.workdir), home=p.home) / f"{CONVERSATION}.jsonl"
        kept.parent.mkdir(parents=True, exist_ok=True)
        kept.write_text(json.dumps({"cwd": str(p.workdir), "sessionId": CONVERSATION}) + "\n")
    else:
        kept = p.home / launcher.AGY_CREDENTIAL_DIR_NAME / "conversations" / f"{CONVERSATION}.db"
        kept.parent.mkdir(parents=True, exist_ok=True)
        kept.write_bytes(b"")
        listed = p.home / launcher.AGY_CREDENTIAL_DIR_NAME / "cache" / "conversation_metadata.json"
        listed.parent.mkdir(parents=True, exist_ok=True)
        listed.write_text(json.dumps({"conversations": {CONVERSATION: {
            "summary": {"WorkspaceURIs": [p.workdir.as_uri()]}}}}))


def recorded(p: Project) -> tuple[Any, ...]:
    state = p.fallback_state()
    return tuple(state.get(key) for key in ("mode", "active_runtime", "active_model", "fallback_index", "switched_at"))


def restarts_on_its_fallback(p: Project, model: str, effort: str, resume: str) -> None:
    from scripts import role_restart

    ticket, hold = to_fallback(p)
    remember(p)
    before, state = pane(p), recorded(p)
    check(state[:2] == ("fallback", p.fallback), f"the board records the fallback: {state}")

    code, said = restart(p, dry_run=True, while_holding=(ticket,))
    check(code == 0 and "would restart main" in said and f"restarts on it: {p.fallback} / {model}" in said
          and CONVERSATION in said, f"the dry run says it: {code} {said}")
    check(pane(p)[0] == before[0], f"and ends nothing: {pane(p)}")

    code, said = restart(p, while_holding=(ticket,))
    pid, words = pane(p)
    check(code == 0 and "restarted main" in said and "--force" not in said, f"restarted: {code} {said}")
    check(pid != before[0] and p.running() == p.fallback, f"a new pane on the fallback: {pid} {words}")
    check(after(words, "--model") == model, f"on the fallback's model: {words}")
    check(not effort or after(words, "--effort") == effort, f"and its effort: {words}")
    check(after(words, resume) == CONVERSATION, f"on the fallback's conversation: {words} {said}")
    if p.fallback == "claude":
        env = role_restart.environment_of(pid, Path("/proc")) or {}
        check("ANTHROPIC_API_KEY" not in env and "SWITCHYARD_ROLE_BILLING" not in env,
              f"billed to the plan, as the fallback is, with no API key: {sorted(env)}")
    check(recorded(p) == state, f"the board still shows the fallback: {recorded(p)} was {state}")
    check(p.fallback_pass() == 0 and pane(p)[0] == pid and recorded(p) == state,
          f"and the listener leaves it: {p.answers[-1]} {recorded(p)}")
    check(p.shown(), f"its display slot shows the replacement: {p.slot()}")
    check(not p.told_director(), f"nothing reported as failed: {p.told_director()}")
    end_hold(p, ticket, hold)


def on_its_own_provider(p: Project) -> None:
    ticket = p.ticket()
    # On its own program, with a model a complexity level gave it: the restart starts the configured one, as before.
    level = "claude-level-model"
    configured, p.role = p.role, dataclasses.replace(p.role, model=level)
    p.start_primary()
    p.role = configured
    check(after(pane(p)[1], "--model") == level, f"the pane runs a level's model: {pane(p)}")
    p.deliver()
    remember(p)
    before = pane(p)

    def silent(url: str, timeout: float = 5.0) -> Any:
        if url.endswith("/api/provider-fallbacks"):
            raise OSError("down")
        return p.opener(url, timeout)

    code, said = restart(p, while_holding=(ticket,), opener=silent)
    check(code == 1 and "did not say whether main runs on a fallback (down)" in said and pane(p)[0] == before[0],
          f"a board that does not say ends nothing: {code} {said}")
    for dry_run in (True, False):
        code, said = restart(p, dry_run=dry_run, while_holding=(ticket,))
        check(code == 0 and "on a fallback" not in said, f"as before, dry_run={dry_run}: {code} {said}")
    pid, words = pane(p)
    check(pid != before[0] and p.running() == p.primary and after(words, "--model") == p.models[p.primary]
          and p.fallback_state()["mode"] == "primary", f"restarted on its own: {words} {p.fallback_state()}")


def backgrounded(p: Project) -> None:
    """A backgrounded Claude Code pane shows no composer program of its own; this command is its recovery (SYRD-1024)."""
    from scripts import role_restart
    from scripts.ticket_board import claude_background_session as cbs

    p.ticket()
    p.start_primary()
    other_program(p, "codex")
    pid = pane(p)[0]
    facts = role_restart.board_facts(p.config, "main", opener=p.opener)
    for daemon, refused in ((False, True), (True, False)):
        with mock.patch.object(cbs, "is_live_daemon_or_helper_pid", lambda *_a, **_k: daemon):
            _runs, why = role_restart.replacement_for(
                p.config, p.role, facts, pane=(pid, 0), role_runner=subprocess.run, opener=p.opener,
                proc_root=Path("/proc"))
        check(bool(why) is refused, f"daemon={daemon}: {why!r}")


def other_program(p: Project, cli: str) -> None:
    """Another program in the role's pane, the board recording that pane as the role's with the runtime it had."""
    from scripts.ticket_board.peer_identity import read_process

    old = p.aconn.execute("SELECT runtime, generation FROM ticket_board.role_runtime_assignments WHERE role = 'main'").fetchone()
    runtime, generation = text(old[0]), old[1]
    done = p.tmux("respawn-pane", "-k", "-t", p.role.target, f"{p.bindir / cli}")
    check(done.returncode == 0, f"respawned: {done.stderr}")
    settled(p, cli)
    process = read_process(p.launcher.pane_pid_for_role(p.role) or 0)
    p.app.register_runtime_assignment(
        role="main", runtime=runtime, target=p.role.target, worktree=str(p.workdir), session_dir=str(p.tmp),
        process_pid=process.pid, process_start_time=process.start_time, process_uid=os.getuid(),
        expected_generation=generation)


def neither_program(p: Project) -> None:
    from scripts import role_pane_entry, team_launcher as launcher

    p.ticket()
    p.start_primary()
    other_program(p, "codex")
    before = pane(p)
    for dry_run in (True, False):
        code, said = restart(p, dry_run=dry_run, while_holding=("PGU-1",))
        check(code == 1 and f"main's pane does not run its own CLI ({p.primary}), and the board records no fallback"
              in said and "--force" not in said and "would restart" not in said, f"refused, dry_run={dry_run}: {said}")
        check(pane(p)[0] == before[0], f"nothing ended: {pane(p)}")

    # The launcher's own refusal names `--force` only to a caller that has one.
    def reload(function: Any, **more: Any) -> str:
        heard = io.StringIO()
        with contextlib.redirect_stderr(heard):
            code = function(p.role, mode="reload", session_dir=launcher.role_session_dir(p.config, p.role),
                            pane_state_dir=p.tmp / "panes", runner=subprocess.run, **more)
        check(code == 1 and pane(p)[0] == before[0], f"refused: {code} {heard.getvalue()}")
        return heard.getvalue()

    with mock.patch.object(role_pane_entry, "desktop_reload_is_safe", lambda *_a: True):
        said = reload(role_pane_entry.ensure_visible_role_session_for_viewer)
        check("does not match configured CLI" in said and "--force" not in said, f"a caller with no --force: {said}")
        for function, more in ((role_pane_entry.ensure_visible_role_session_for_viewer, {"force_reload": False}),
                               (role_pane_entry.run_role_pane, {}), (role_pane_entry.run_detached_role, {})):
            said = reload(function, **more)
            check("rerun with --force to override" in said, f"`pane reload` has one: {function.__name__} {said}")


def neither_on_a_fallback(p: Project) -> None:
    ticket, _hold = to_fallback(p)
    other_program(p, "codex")
    before = pane(p)
    for dry_run in (True, False):
        code, said = restart(p, dry_run=dry_run, while_holding=(ticket,))
        check(code == 1 and f"main's pane runs neither its own CLI ({p.primary}) nor the fallback the board records "
              f"({p.fallback})" in said and "--force" not in said, f"both named, dry_run={dry_run}: {said}")
        check(pane(p)[0] == before[0], f"nothing ended: {pane(p)}")

    # The role's own program in the pane, though the registration still names the fallback's runtime: not refused.
    other_program(p, p.primary)
    code, said = restart(p, dry_run=True, while_holding=(ticket,))
    check(code == 0 and "would restart main" in said, f"either of the two will do: {code} {said}")


def pane_gone(p: Project, model: str, effort: str) -> None:
    ticket, _hold = to_fallback(p)
    remember(p)
    state = recorded(p)
    # The effort is the one the switch recorded, however the workflow declares the fallbacks now: a ranked list has
    # none to read back, and its object form keeps the entries a level deeper.
    for declaration in ("definition->'fallbacks'", """'"ranked"'::jsonb""",
                        "jsonb_build_object('mode', 'ranked', 'entries', definition->'fallbacks')"):
        p.aconn.execute(f"UPDATE ticket_board.workflow_roles SET definition = jsonb_set(definition, '{{fallbacks}}', "
                        f"{declaration}) WHERE name = 'main'")
        check(p.fallback_state()["active_effort"] == effort, f"the board gives the effort: {p.fallback_state()}")
        p.tmux("kill-session", "-t", "=pgu-main")
        code, said = restart(p, while_holding=(ticket,))
        _pid, words = pane(p)
        check(code == 0 and "started main" in said and p.running() == p.fallback, f"started on the fallback: {said}")
        check(after(words, "--model") == model and after(words, "--effort") == effort,
              f"with its model and the effort it was switched with, {declaration}: {words}")
        check(recorded(p)[:2] == state[:2] and recorded(p)[3] == state[3], f"still recorded: {recorded(p)} {state}")


def nothing_recorded(p: Project) -> None:
    """The ticket was handed over and no conversation is recorded: the launcher would not start the role again."""
    ticket, _hold = to_fallback(p)
    before, state = pane(p), recorded(p)
    for dry_run in (True, False):
        code, said = restart(p, dry_run=dry_run, while_holding=(ticket,))
        check(code == 1 and f"{ticket} is main's active ticket, and no session is recorded for it" in said
              and "nothing was changed" in said, f"refused with the launcher's reason, dry_run={dry_run}: {code} {said}")
        check(pane(p) == before and recorded(p) == state, f"the pane is still there: {pane(p)} was {before}")


def nothing_recorded_on_its_own(p: Project) -> None:
    """The same for a fresh-per-ticket role on its own program."""
    p.config = dataclasses.replace(p.config, roles=[dataclasses.replace(r, fresh_session_per_ticket=True)
                                                    for r in p.config.roles])
    p.role = next(r for r in p.config.roles if r.role == "main")
    ticket = p.ticket()
    p.start_primary()
    p.deliver()
    before = pane(p)
    for dry_run in (True, False):
        code, said = restart(p, dry_run=dry_run, while_holding=(ticket,))
        check(code == 1 and "no session is recorded for it" in said, f"refused, dry_run={dry_run}: {code} {said}")
        check(pane(p) == before, f"the pane is still there: {pane(p)} was {before}")


def after_a_reboot(p: Project) -> None:
    to_fallback(p)
    p.tmux("kill-server")
    # What `switchyard start` runs for each role: the launcher entry's own program. There is no session to compare.
    p.start_primary()
    # Before the listener has looked: the board still records the fallback, and the pane registered its own program.
    p.store.write(p.role.target, "idle", source="claude.Stop")
    state = recorded(p)
    code, said = restart(p, dry_run=True, while_holding=("PGU-1",))
    check(state[0] == "fallback" and code == 0 and "would restart main" in said and "fallback" not in said,
          f"a record the pane has left behind moves nothing: {state} {code} {said}")
    # A claude-sdk pane runs a `claude` below it, so the processes alone would take it for the fallback too.
    with mock.patch.object(p.launcher, "live_command_matches_role", lambda *_a, **_k: True):
        code, said = restart(p, dry_run=True, while_holding=("PGU-1",))
    check(code == 0 and "would restart main" in said and "fallback" not in said, f"nor where both would match: {said}")
    acted = p.fallback_pass()
    ended = p.aconn.execute("SELECT end_reason FROM ticket_board.role_provider_fallbacks ORDER BY id DESC LIMIT 1").fetchone()
    check(ended and text(ended[0]) == "external_runtime_change", f"the listener ends the fallback's record: {ended}")
    # The role's quota hold ended when it was switched, so nothing moves it again until its provider refuses a turn.
    check(acted == 0 and p.fallback_pass() == 0 and p.running() == p.primary and p.fallback_state()["mode"] == "primary",
          f"and it stays on its own provider: {p.running()} {p.fallback_state()}")


CASES = [(pair, "restarts_on_its_fallback") for pair in PAIRS] + [
    ("sdk-to-claude", "on_its_own_provider"), ("claude-to-agy", "neither_program"),
    ("claude-to-agy", "neither_on_a_fallback"), ("sdk-to-claude", "neither_on_a_fallback"),
    ("agy-to-claude", "pane_gone"), ("sdk-to-claude", "nothing_recorded"), ("claude-to-agy", "nothing_recorded"),
    ("claude-to-agy", "nothing_recorded_on_its_own"), ("sdk-to-claude", "after_a_reboot"), ("claude-to-agy", "backgrounded"),
]


def run_case(name: str) -> None:
    from scripts import role_self_restart, team_launcher as launcher
    from scripts.ticket_board import api_credits
    from temporary_cluster import temporary_cluster

    os.environ["SYRD1126_PATH"] = os.environ["PATH"]
    os.environ["SHELL"] = "/bin/sh"  # a login shell such as fish hides the pane's own command line
    os.environ.pop(api_credits.KEY_FILE_ENV, None)
    pair, scenario = name.split(":")
    primary, fallback, model, effort, resume = PAIRS[pair]
    with temporary_cluster(prefix="s1184", shutdown="immediate") as cluster, \
            tempfile.TemporaryDirectory(prefix="s1184.") as raw:
        tmp = Path(raw)
        with mock.patch.object(role_self_restart, "lock_path", lambda _c, r: tmp / "locks" / f"{r.role}.lock"), \
                mock.patch.object(launcher, "_owner_home_for_auth", lambda *_a, **_k: tmp / "home"), \
                mock.patch.object(launcher, "AGY_CONVERSATION_ROOT", tmp / "home" / launcher.AGY_CREDENTIAL_DIR_NAME):
            p = Project(tmp, cluster, fallback, primary=primary, effort=effort,
                        models={"claude-sdk": "claude-opus-5-5", fallback: model})
            try:
                key = api_credits.default_key_path(p.home)  # a claude-sdk pane reads one before it starts
                key.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                key.write_text("sk-ant-not-a-key\n")
                key.chmod(0o600)
                extra = {"restarts_on_its_fallback": (model, effort, resume), "pane_gone": (model, effort)}
                globals()[scenario](p, *extra.get(scenario, ()))
            finally:
                p.close()
    print(f"{name}: {rig.CHECKS} checks ok")


def main() -> int:
    if sys.argv[1:]:
        for name in sys.argv[1:]:
            run_case(name)
        return 0
    # The cases share nothing -- each has its own process, board, tmux server and home -- so they run side by side.
    names = [f"{pair}:{scenario}" for pair, scenario in CASES]
    with ThreadPoolExecutor(max_workers=4) as pool:
        done = list(pool.map(lambda name: (name, subprocess.run(
            [sys.executable, __file__, name], capture_output=True, text=True, stdin=subprocess.DEVNULL)), names))
    failed = [name for name, run in done if run.returncode != 0]
    for name, run in done:
        print(run.stdout.strip().splitlines()[-1] if run.returncode == 0
              else f"{name}: FAILED\n{run.stdout[-1500:]}{run.stderr[-3000:]}")
    print(f"restart_role_on_fallback_live_test: {'ok' if not failed else 'FAILED'}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main() if sys.argv[1:] else fixture_processes.owned_main(main))  # SYRD-1270: nothing it starts outlives it
