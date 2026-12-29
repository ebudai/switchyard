#!/usr/bin/env python3
"""SYRD-1203: `switchyard start` on a running project leaves a role on its fallback alone, on real panes.

`start` asked whether each role's pane runs the program its launcher entry names. A role on a fallback of another
runtime does not, so it was counted as stopped: its worktree was refreshed under its live agent (a clean branch with
no commits of its own was left for a detached HEAD at the new main) and the start waited for a session it had not
started. It now asks by `restart-role`'s rule: the fallback the board records, or the role's own program.

The rig is `provider_fallback_live_start_test.py`'s: a private tmux server, stand-in CLIs that only wait, a real board
and listener. To it: a real checkout with a commit store and role worktrees, and a second role that is stopped. The
command is `launch_project` in `start` mode, the launcher's own.

* A role on a fallback of another runtime, its own ticket branch checked out and main moved on: the same pane, branch and
  files, the board still on the fallback, and no provider-state restart. The stopped role is prepared and started.
* A role on its own program is left as before; a pane running neither program is counted stopped as before.
* SYRD-1215. With a board that does not answer, or that answers the registrations and fails the fallback record, a pane
  over older provider state is left alone even when it runs its role's own program: a fallback of that program (another
  model; a claude-sdk one with a `claude` below it) looks the same. With a board that answers, a role on its own setting
  is still restarted over older provider state.
* SYRD-1208. A board that refuses the connection cannot say what a pane on another program is: that pane and its
  worktree are left alone and named, no provider-state restart ends it, and `restart-role` refuses. A stopped role is
  still prepared and started. A dead pane is not a live one. A board that accepts and never answers costs one time limit
  for eight roles, not eight.
"""

from __future__ import annotations

import dataclasses
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import types
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest import mock

import provider_fallback_live_start_test as rig
from provider_fallback_live_start_test import ROOT, Project, check
from restart_role_on_fallback_live_test import pane, restart, to_fallback
import fixture_processes  # noqa: E402

BRANCH = "roles/main/work"


def git(where: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(where), *args], capture_output=True, text=True)
    check(done.returncode == 0, f"git {args}: {done.stderr}")
    return done.stdout.strip()


def commit(repo: Path, body: str) -> None:
    (repo / "tracked.txt").write_text(body)
    git(repo, "add", "tracked.txt")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", body.strip())
    git(repo, "push", "-q", "origin", "main")


class Started(Project):
    """The rig's project with a checkout, a commit store, a worktree per role, and a second role nothing runs."""

    def __init__(self, tmp: Path, cluster: Any, fallback: str, **kwargs: Any) -> None:
        super().__init__(tmp, cluster, fallback, **kwargs)
        origin, self.repo = tmp / "origin.git", tmp / "repo"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
        subprocess.run(["git", "clone", "-q", str(origin), str(self.repo)], check=True, capture_output=True)
        git(self.repo, "checkout", "-qB", "main")
        commit(self.repo, "first\n")
        self.workdir = tmp / "worktrees" / "main"
        layout = tmp / "layout.json"
        layout.write_text(json.dumps({"Orientation": "Horizontal", "Widgets": [
            {"Command": "", "SessionRestoreId": 0, "WorkingDirectory": ""}]}))
        document = json.loads(self.config_path.read_text())
        document.update(layout=str(layout), repository=str(self.repo), worktree_base=str(tmp / "worktrees"),
                        control_repository=str(tmp / ".local/state/switchyard/projects/pgu/control.git"))
        entry = document["roles"][0]
        entry["workdir"] = str(self.workdir)
        if fallback == self.primary:  # a fallback of the same program: the role's own setting is another model
            entry["model"] = rig.MODELS[fallback]
            self.quota_limit = "gemini"  # agy's two allowances: its Claude models stay open
        if fallback == "claude-sdk":  # as the real one: a `claude` of its own below it
            self.program("claude-sdk", f"#!{sys.executable}\nimport subprocess, sys\n"
                         f"sys.exit(subprocess.call([{str(self.bindir / 'claude')!r}]))\n")
        document["roles"].append({**{k: v for k, v in entry.items() if k != "slot"}, "role": "app", "target": "pgu-app:0.0", "tmux_session": "pgu-app",
                                  "workdir": str(tmp / "worktrees" / "app"), "detached": True, "ephemeral": False,
                                  "cli": ["claude"], "live_commands": ["claude"], "model": rig.MODELS["claude"]})
        self.config_path.write_text(json.dumps(document))
        self.reload_config()
        made = self.launcher.ensure_project_worktrees(self.config, refresh=True, runner=subprocess.run)
        check(not made.failed_roles and self.workdir.is_dir(), f"the worktrees: {made}")
        self.trust(True)

    def reload_config(self) -> None:
        self.config = self.launcher.load_project_config("pgu", self.config_path)
        self.role = next(r for r in self.config.roles if r.role == "main")

    def app_pane(self) -> tuple[int, str]:
        role = next(r for r in self.config.roles if r.role == "app")
        pid = self.launcher.pane_pid_for_role(role) or 0
        return pid, " ".join(" ".join(argv) for argv in self.launcher.process_tree_argvs(pid))

    def start(self) -> tuple[int, str]:
        """`switchyard start pgu`: (its exit code, all it says)."""
        lines: list[str] = []
        code = self.launcher.launch_project(
            self.config, config_path=self.config_path, mode="start", script_path=ROOT / "scripts" / "team-launcher",
            pane_state_dir=self.tmp / "panes", layout_output=self.tmp / "layout.json", owner_home=self.home,
            layout_mode="viewer",
            no_launcher_self_deploy=True, allow_stale_launcher=True, report_session_records=True,
            session_record_timeout=2.0, session_record_poll=0.2, print_func=lines.append)
        return code, "\n".join(lines)


def tree(p: Started) -> tuple[Any, ...]:
    """The role's pane and worktree."""
    head = subprocess.run(["git", "-C", str(p.workdir), "symbolic-ref", "-q", "--short", "HEAD"],
                          capture_output=True, text=True).stdout.strip()
    return pane(p)[0], head, git(p.workdir, "rev-parse", "HEAD"), (p.workdir / "tracked.txt").read_text()


def look(p: Started) -> tuple[Any, ...]:
    """The role's pane, worktree and the board's record of it."""
    state = p.fallback_state()
    return (*tree(p), state["mode"], state["active_runtime"])


def refuse_connections(p: Started) -> None:
    """The board is gone: every request to it is refused."""
    p.server.shutdown()
    p.server.server_close()
    p.server.shutdown = p.server.server_close = lambda: None


def a_ticket_branch_and_a_newer_main(p: Started) -> None:
    """As a role has just after taking a ticket: its own branch, clean, no commit yet; and main has moved since."""
    git(p.workdir, "checkout", "-qb", BRANCH)
    commit(p.repo, "second\n")


def left_alone(p: Started) -> None:
    to_fallback(p)
    a_ticket_branch_and_a_newer_main(p)
    before = look(p)
    check(before[1] == BRANCH and before[3] == "first\n" and before[4:] == ("fallback", p.fallback), f"set up: {before}")
    code, said = p.start()
    after = look(p)
    check(after == before, f"same pane, same worktree, still on its fallback: {after} was {before}\n{said}")
    check("attached to running pane for main" in said, f"counted as running: {said}")
    check(code == 0, f"the start succeeds: {code}\n{said}")
    # The stopped role is prepared (its worktree moved to the new main) and started.
    app = p.app_pane()
    check(app[0] > 0 and "claude" in app[1], f"the stopped role is started: {app}\n{said}")
    check((p.tmp / "worktrees" / "app" / "tracked.txt").read_text() == "second\n", "on a refreshed worktree")


def own_program_unchanged(p: Started) -> None:
    """A role on its own program, with a recorded provider state: left alone as before."""
    p.start_primary()
    a_ticket_branch_and_a_newer_main(p)
    launcher = p.launcher
    launcher.record_provider_state_generation(
        p.config, p.role, launcher.provider_state_generation("claude", owner_home=p.home))
    before = (pane(p)[0], git(p.workdir, "symbolic-ref", "--short", "HEAD"))
    code, said = p.start()
    after = (pane(p)[0], git(p.workdir, "symbolic-ref", "--short", "HEAD"))
    check(code == 0 and after == before and "attached to running pane for main" in said, f"{code} {after} {before}\n{said}")


def neither(p: Started) -> None:
    """A pane running neither program: counted as stopped, as before this ticket."""
    to_fallback(p)
    a_ticket_branch_and_a_newer_main(p)
    p.tmux("kill-session", "-t", "=pgu-main")
    p.program("other", f"#!{sys.executable}\nimport time\ntime.sleep(600)\n")
    p.tmux("new-session", "-d", "-s", "pgu-main", "-c", str(p.workdir), str(p.bindir / "other"))
    before = pane(p)
    code, said = p.start()
    head = subprocess.run(["git", "-C", str(p.workdir), "symbolic-ref", "-q", "--short", "HEAD"],
                          capture_output=True, text=True).stdout.strip()
    check(head == "" and (p.workdir / "tracked.txt").read_text() == "second\n" and pane(p) == before
          and "attached to running pane for main" not in said, f"as today: {head!r} {pane(p)} {before}\n{said}")


def running(p: Started) -> list[Any]:
    """The roles `start` counts as running."""
    try:
        return p.launcher._running_project_roles(p.config, runner=subprocess.run)
    except OSError as exc:
        check(False, f"the start stops here: {exc}")


def both_match(p: Started) -> None:
    """A claude-sdk pane runs a `claude` below it, so a pane can match the fallback and the launcher entry alike: the
    board's record decides, as for `restart-role`, and a role on a fallback is never restarted from its entry."""
    to_fallback(p)
    with mock.patch.object(p.launcher, "live_command_matches_role", lambda *_a, **_k: True):
        found = running(p)[0]
    check(found.role == "main" and found not in p.config.roles and found.cli == [p.fallback], f"its fallback: {found}")


def record_left_behind(p: Started) -> None:
    """After a reboot the pane runs, and registered, its own program before the listener ends the fallback's record."""
    to_fallback(p)
    p.tmux("kill-server")
    p.start_primary()
    with mock.patch.object(p.launcher, "live_command_matches_role", lambda *_a, **_k: True):
        found = running(p)
    check(p.fallback_state()["mode"] == "fallback" and found[0] == p.role, f"its own program: {found[0]}")


def board_silent(p: Started) -> None:
    """The board does not answer: a pane on its own program is counted running by its launcher entry, as before."""
    p.start_primary()
    refuse_connections(p)
    unheard: dict[str, bool] = {}
    found = p.launcher._running_project_roles(p.config, runner=subprocess.run, unheard=unheard)
    check(found == [p.role] and unheard == {"main": True}, f"its own program: {found} {unheard}")


def board_refused(p: Started) -> None:
    """SYRD-1208: the role is on a fallback and the board refuses connections. Nothing says what the pane runs, so it
    is left as it is, even with an older provider state recorded, and `start` says so. The stopped role is started."""
    to_fallback(p)
    a_ticket_branch_and_a_newer_main(p)
    launcher = p.launcher
    launcher.record_provider_state_generation(p.config, p.role, "older")
    before = tree(p)
    refuse_connections(p)
    code, said = p.start()
    check(tree(p) == before, f"same pane, same worktree: {tree(p)} was {before}\n{said}")
    check(code == 0, f"the start succeeds: {code}\n{said}")
    named = [line for line in said.splitlines() if "did not say what main runs" in line]
    check(len(named) == 1 and "left as they are" in named[0] and "switchyard restart-role pgu main" in named[0]
          and f"own program ({p.primary})" in named[0], f"named, with what to do: {said}")
    check("did not say what app runs" not in said, f"only the pane that is up: {said}")
    check(launcher.recorded_provider_state_generation(p.config, p.role) == "older",
          "nothing was started against the current provider state, so the next launch looks again")
    app = p.app_pane()
    check(app[0] > 0 and "claude" in app[1], f"the stopped role is started: {app}\n{said}")
    check((p.tmp / "worktrees" / "app" / "tracked.txt").read_text() == "second\n", "on a refreshed worktree")
    code, refused = restart(p)
    check(code != 0 and "did not answer" in refused and tree(p) == before, f"restart-role refuses: {code} {refused}")


def dead_pane(p: Started) -> None:
    """A dead pane is not a live one: with a silent board it is counted stopped, as before."""
    p.start_primary()
    p.tmux("kill-session", "-t", "=pgu-main")
    p.tmux("new-session", "-d", "-s", "pgu-main", "-c", str(p.workdir), "sleep 1")
    p.tmux("set-option", "-t", "pgu-main", "remain-on-exit", "on")
    end = time.monotonic() + 60
    while p.tmux("display-message", "-p", "-t", "=pgu-main:0.0", "#{pane_dead}").stdout.strip() != "1":
        check(time.monotonic() < end, "the pane died")
        time.sleep(0.1)
    refuse_connections(p)
    unheard: dict[str, bool] = {}
    found = p.launcher._running_project_roles(p.config, runner=subprocess.run, unheard=unheard)
    check(found == [] and unheard == {}, f"not running: {found} {unheard}")


def board_hangs(p: Started) -> None:
    """A board that accepts and never answers, eight roles with live panes on another program: one request, one time
    limit (5 s), and every pane is named."""
    from scripts import role_restart

    listening = socket.create_server(("127.0.0.1", 0), backlog=32)
    held: list[socket.socket] = []

    def hold() -> None:
        while True:
            try:
                held.append(listening.accept()[0])
            except OSError:
                return

    threading.Thread(target=hold, daemon=True).start()
    names = [f"r{number}" for number in range(8)]
    roles = [dataclasses.replace(p.role, role=name, tmux_session=f"pgu-{name}", target=f"pgu-{name}:0.0")
             for name in names]
    for role in roles:
        p.tmux("new-session", "-d", "-s", role.tmux_session, "sleep 600")
    config = dataclasses.replace(p.config, roles=roles, board_url=f"http://127.0.0.1:{listening.getsockname()[1]}")
    unheard: dict[str, bool] = {}
    began = time.monotonic()
    try:
        found = p.launcher._running_project_roles(config, runner=subprocess.run, unheard=unheard)
        took = time.monotonic() - began
    finally:
        listening.close()
    check(len(held) == 1, f"the board is asked once for all roles: {len(held)} requests")
    check(took < 2 * role_restart.BOARD_TIMEOUT_SECONDS, f"one time limit, not eight: {took:.1f}s")
    check([role.role for role in found] == names and unheard == dict.fromkeys(names, False), f"all left alone: {unheard}")


def left_on_stale_state(p: Started, silence: Any) -> None:
    """SYRD-1215: the role is on a fallback, an older provider state is recorded and the board does not say. The pane
    is left as it is, even one that runs the role's own program, and `start` names the role."""
    to_fallback(p)
    a_ticket_branch_and_a_newer_main(p)
    launcher = p.launcher
    launcher.record_provider_state_generation(p.config, p.role, "older")
    before = tree(p)
    silence(p)
    code, said = p.start()
    check(tree(p) == before, f"same pane, same worktree: {tree(p)} was {before}\n{said}")
    check(code == 0, f"the start succeeds: {code}\n{said}")
    named = [line for line in said.splitlines() if "did not say what main runs" in line]
    check(len(named) == 1 and "left as they are" in named[0] and "switchyard restart-role pgu main" in named[0],
          f"named, with what to do: {said}")
    # The reason is the true one: a fallback of the role's own program (the claude-sdk one has a `claude` below it)
    # is over older state; a pane on another program is not one this command can identify.
    why = (f"it is running against older {p.primary} state" if p.fallback in (p.primary, "claude-sdk")
           else f"its pane does not run main's own program ({p.primary})")
    check(why in named[0], f"why: {why!r} in {named[0]}")
    check("did not say what app runs" not in said, f"only the pane that is up: {said}")
    check(launcher.recorded_provider_state_generation(p.config, p.role) == "older",
          "nothing was started against the current provider state, so the next launch looks again")
    app = p.app_pane()
    check(app[0] > 0 and "claude" in app[1], f"the stopped role is started: {app}\n{said}")


def silent_current(p: Started) -> None:
    """A board that does not answer and a provider state that is current: nothing was withheld, so nothing is named."""
    p.start_primary()
    a_ticket_branch_and_a_newer_main(p)
    launcher = p.launcher
    current = launcher.provider_state_generation(p.primary, owner_home=p.home)
    launcher.record_provider_state_generation(p.config, p.role, current)
    before = tree(p)
    refuse_connections(p)
    code, said = p.start()
    check(code == 0 and tree(p) == before and "attached to running pane for main" in said,
          f"left as it is: {code} {tree(p)} was {before}\n{said}")
    check("did not say what main runs" not in said, f"not named: {said}")
    check(launcher.recorded_provider_state_generation(p.config, p.role) == current, "its record stays current")


def silent_two_roles(p: Started) -> None:
    """Every live role over older provider state is left alone and named, not only the first."""
    p.start_primary()
    code, said = p.start()  # starts app
    check(code == 0 and p.app_pane()[0] > 0, f"set up: {code}\n{said}")
    launcher = p.launcher
    for role in p.config.roles:
        launcher.record_provider_state_generation(p.config, role, "older")
    before = pane(p)[0], p.app_pane()[0]
    refuse_connections(p)
    code, said = p.start()
    check(code == 0 and (pane(p)[0], p.app_pane()[0]) == before,
          f"both panes kept: {pane(p)[0]} {p.app_pane()[0]} were {before}\n{said}")
    for role in p.config.roles:
        check(f"did not say what {role.role} runs" in said, f"{role.role} is named: {said}")
        check(launcher.recorded_provider_state_generation(p.config, role) == "older", f"{role.role}: record kept")


def silent_own_pane(p: Started) -> None:
    """The caller's own pane, on a fallback of its own program, is left alone too: the successor armed for it before
    the board was asked is cancelled, not released to end it. Which pane this process runs in, and the successor
    process, are stand-ins."""
    from scripts import role_self_restart

    to_fallback(p)
    a_ticket_branch_and_a_newer_main(p)
    launcher = p.launcher
    launcher.record_provider_state_generation(p.config, p.role, "older")
    before = tree(p)
    refuse_connections(p)
    told: list[bytes] = []

    class Pipe(io.BytesIO):
        def close(self) -> None:
            told.append(self.getvalue())
            super().close()

    def arm(config: Any, role: Any, **_kwargs: Any) -> str:
        role_self_restart._ARMED[(config.project, role.role)] = role_self_restart.Successor(
            role.role, "t1", types.SimpleNamespace(stdin=Pipe()), p.tmp / "log", p.tmp / "record")
        return ""

    with mock.patch.object(role_self_restart, "own_pane_role",
                           lambda _c, roles, **_k: next((r for r in roles if r.role == "main"), None)), \
            mock.patch.object(role_self_restart, "caller_pane_root", lambda *_a, **_k: (1, 1)), \
            mock.patch.object(role_self_restart, "arm_successor", arm):
        code, said = p.start()
    check(told == [b"cancel t1\n"], f"the armed successor is cancelled: {told}\n{said}")
    check(code == 0 and tree(p) == before, f"same pane, same worktree: {code} {tree(p)} was {before}\n{said}")
    check("did not say what main runs" in said and "handed to successor" not in said, f"named: {said}")
    check(launcher.recorded_provider_state_generation(p.config, p.role) == "older", "its record is kept")


def fail_the_fallback_record(p: Started) -> None:
    """A board that answers the registrations and fails the fallback record."""
    upstream = p.base

    class Half(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path != "/api/runtime-assignments":
                self.send_error(500)
                return
            with urllib.request.urlopen(upstream + self.path, timeout=10) as answer:
                body = answer.read()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Half)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    p.config = dataclasses.replace(p.config, board_url=f"http://127.0.0.1:{server.server_port}")


def cut_the_fallback_record(p: Started) -> None:
    """A board that answers the registrations and cuts the fallback record short (IncompleteRead)."""
    upstream = p.base

    class Cut(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/api/runtime-assignments":
                with urllib.request.urlopen(upstream + self.path, timeout=10) as answer:
                    body = answer.read()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(200)
            self.send_header("Content-Length", "200")
            self.end_headers()
            self.wfile.write(b'{"roles": [')
            self.close_connection = True

        def log_message(self, *_args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Cut)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    p.config = dataclasses.replace(p.config, board_url=f"http://127.0.0.1:{server.server_port}")


def silent_stale(p: Started) -> None:
    left_on_stale_state(p, refuse_connections)


def half_answer(p: Started) -> None:
    left_on_stale_state(p, fail_the_fallback_record)


def cut_answer(p: Started) -> None:
    left_on_stale_state(p, cut_the_fallback_record)


def stale_restarted(p: Started) -> None:
    """With a board that answers, a role on its own setting is still restarted over an older provider state."""
    p.start_primary()
    a_ticket_branch_and_a_newer_main(p)
    p.launcher.record_provider_state_generation(p.config, p.role, "older")
    before = pane(p)[0]
    code, said = p.start()
    check(code == 0 and pane(p)[0] not in (0, before), f"a new pane: {code} {pane(p)[0]} was {before}\n{said}")
    check("restarting main: their runtimes started against older provider state" in said, f"said so: {said}")
    check("did not say" not in said, f"the board said: {said}")


CASES = [("claude-to-agy", "left_alone"), ("claude-sdk-to-claude", "left_alone"), ("agy-to-claude", "left_alone"),
         ("claude-to-agy", "own_program_unchanged"), ("claude-to-agy", "neither"), ("claude-to-agy", "board_silent"),
         ("claude-sdk-to-claude", "both_match"), ("claude-sdk-to-claude", "record_left_behind"),
         ("claude-to-agy", "board_refused"), ("agy-to-claude", "board_refused"), ("claude-sdk-to-claude", "board_refused"),
         ("claude-to-agy", "dead_pane"), ("claude-to-agy", "board_hangs"),
         ("agy-to-agy", "silent_stale"), ("claude-to-claude-sdk", "silent_stale"),
         ("agy-to-agy", "half_answer"), ("claude-to-agy", "half_answer"),
         ("agy-to-agy", "cut_answer"), ("claude-to-agy", "cut_answer"),
         ("claude-to-agy", "stale_restarted"), ("claude-to-agy", "silent_current"),
         ("claude-to-agy", "silent_two_roles"), ("agy-to-agy", "silent_own_pane")]


def run_case(name: str) -> None:
    from scripts import role_self_restart, team_launcher as launcher
    from scripts.ticket_board import api_credits
    from temporary_cluster import temporary_cluster

    os.environ["SYRD1126_PATH"] = os.environ["PATH"]
    os.environ["SHELL"] = "/bin/sh"  # a login shell such as fish hides the pane's own command line
    os.environ.pop(api_credits.KEY_FILE_ENV, None)
    pair, scenario = name.split(":")
    primary, _, fallback = pair.partition("-to-")
    models = {"claude-sdk": "claude-opus-5-5", fallback: rig.MODELS.get(fallback, "claude-opus-5-5")}
    if fallback == primary:
        models[fallback] = "claude-opus-5-5-high"
    with temporary_cluster(prefix="s1203", shutdown="immediate") as cluster, \
            tempfile.TemporaryDirectory(prefix="s1203.") as raw:
        tmp = Path(raw)
        with mock.patch.object(role_self_restart, "lock_path", lambda _c, r: tmp / "locks" / f"{r.role}.lock"), \
                mock.patch.object(launcher, "_owner_home_for_auth", lambda *_a, **_k: tmp / "home"), \
                mock.patch.object(launcher, "_control_repository_owner_home", lambda _config: tmp), \
                mock.patch.object(launcher, "AGY_CONVERSATION_ROOT", tmp / "home" / launcher.AGY_CREDENTIAL_DIR_NAME):
            p = Started(tmp, cluster, fallback, primary=primary, effort="high" if fallback != "agy" else "",
                        models=models)
            try:
                key = api_credits.default_key_path(p.home)  # a claude-sdk pane reads one before it starts
                key.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                key.write_text("sk-ant-not-a-key\n")
                key.chmod(0o600)
                globals()[scenario](p)
            finally:
                p.close()
    print(f"{name}: {rig.CHECKS} checks ok")


def main() -> int:
    if sys.argv[1:]:
        for name in sys.argv[1:]:
            run_case(name)
        return 0
    names = [f"{pair}:{scenario}" for pair, scenario in CASES]
    with ThreadPoolExecutor(max_workers=3) as pool:
        done = list(pool.map(lambda name: (name, subprocess.run(
            [sys.executable, __file__, name], capture_output=True, text=True, stdin=subprocess.DEVNULL)), names))
    failed = [name for name, run in done if run.returncode != 0]
    for name, run in done:
        print(run.stdout.strip().splitlines()[-1] if run.returncode == 0
              else f"{name}: FAILED\n{run.stdout[-1500:]}{run.stderr[-3000:]}")
    print(f"start_on_fallback_live_test: {'ok' if not failed else 'FAILED'}")
    return 1 if failed else 0


if __name__ == "__main__":
    # A case named on the command line is inside the parent's run; only the whole suite starts one (SYRD-1270).
    raise SystemExit(main() if sys.argv[1:] else fixture_processes.owned_main(main))
