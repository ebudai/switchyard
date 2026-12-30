#!/usr/bin/env python3
"""SYRD-1126: a provider switch, with the launcher's own start check, on real panes and a real board.

On syrd (2026-12-24) every switch off Claude was reported as failed -- "replacement start exited 1 ... no replacement
session is running" -- while all four replacements were alive. Each role's launcher entry names its program
(`live_commands: ["claude"]`), as every generator writes it; the switch changed the program and not that name, so the
start check looked for `claude` in a pane running `agy`. The steps after it never ran: no window slot, no idle state,
no notices for three hours, and no record of the switch, so nothing would have switched the roles back.

The earlier suites injected the start (`ensure=`), which is why they were green. Here only the providers are stand-ins
(programs called claude, agy and codex that wait), and the board's registration is made by the test for whatever
process tmux says runs the pane. Real: the tmux server (private, its socket named on every call), the launcher's start
and its check, the display slot, the board, the listener's fallback pass and its delivery.

* claude -> agy and claude -> codex: switched, on the right program and model, the slot shows the role's live pane, the
  ticket's hand-over is delivered on the idle state the start itself wrote, and the board records the fallback. Then
  the account answers, and the role returns to Claude: started, shown and recorded the same way.
* A replacement that is alive but fails its start check, or never registers: ended, and the Director is told so.
* A replacement that is gone: the Director is told none is running.
* One that cannot be ended: the Director is told it is still running.
* On a Hermes fallback, the project is set to commercial (SYRD-1142): `set-commercial` names the role, whose pane goes on
  without the exclusion of providers that collect data, with the `restart-role` that replaces it (SYRD-1184): the role
  stays on its fallback, and its new pane has the exclusion.
* A CLI never told to trust the role's worktree would stop at a question nobody sees: refused, the old pane untouched.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

import fixture_processes  # noqa: E402
from tmux_bus_isolation import isolate_tmux_bus  # noqa: E402

isolate_tmux_bus()

CHECKS = 0
MODELS = {"claude": "claude-opus-5-6", "agy": "gemini-4-neon-high", "codex": "gpt-5.6-sol", "hermes": "anthropic/claude-sonnet-5-6"}
ACCOUNT = "a" * 32


def check(condition: object, detail: object) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


def text(value: Any) -> str:
    return value.decode() if isinstance(value, (bytes, memoryview)) else str(value)


class Project:
    """One tenant: a private tmux server, stand-in providers, a board, and a listener."""

    quota_limit = "seven_day"  # the allowance `out_of_quota` reports spent

    def __init__(self, tmp: Path, cluster: Any, fallback: str, *, primary: str = "claude",
                 models: dict[str, str] | None = None, effort: str = "") -> None:
        import psycopg
        import ticket_board_write_api_test as fixture
        from assigned_implementation_queue_test import build_board, workflow
        from scripts import team_launcher as launcher
        from scripts.ticket_board import notify_listener as nl, pane_activity_gate as gate_mod

        self.tmp, self.fallback, self.launcher, self.nl, self.fixture = tmp, fallback, launcher, nl, fixture
        self.primary, self.models = primary, {**MODELS, **(models or {})}
        self.socket = tmp / "tmux" / f"tmux-{os.getuid()}" / "default"
        self.socket.parent.mkdir(mode=0o700, parents=True)
        os.environ.pop("TMUX", None)
        os.environ["TMUX_TMPDIR"] = str(tmp / "tmux")
        self.home = tmp / "home"
        self.workdir = tmp / "main"
        for path in (self.home, self.workdir, tmp / "bin", tmp / "panes"):
            path.mkdir()
        for name, sub in (("HOME", ""), ("XDG_STATE_HOME", ".local/state"), ("XDG_CONFIG_HOME", ".config")):
            os.environ[name] = str(self.home / sub)
        self.bindir = tmp / "bin"
        self.real_tmux = shutil.which("tmux", path=os.environ["SYRD1126_PATH"])
        assert self.real_tmux, "no tmux binary on PATH"
        self.program("tmux", f'#!/bin/sh\nexec {shlex.quote(self.real_tmux)} -S {shlex.quote(str(self.socket))} "$@"\n')
        for cli in self.models:
            self.provider(cli)
        os.environ["PATH"] = f"{self.bindir}:{os.environ['SYRD1126_PATH']}"
        self.trust(True)

        dbname = f"b{fallback}"
        self.admin = build_board(fixture, cluster, ROOT, dbname)
        listener_url = fixture.conninfo(cluster.socket_dir, cluster.port, dbname, "ticket_board_listener")
        self.app = fixture.TicketBoardApp(
            cluster.root / "frames", cluster.root / "assets", project="pgu", ticket_prefix="PGU",
            database_url=fixture.conninfo(cluster.socket_dir, cluster.port, dbname, fixture.SERVICE_ROLE))
        self.server = fixture.TicketBoardServer(("127.0.0.1", 0), self.app, director_notifier=fixture.QuietNotifier())
        fixture.TEST_WRITE_TOKEN = self.server.write_token
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        document = workflow(ROOT)
        for role in document["roles"]:
            if role["name"] == "main":
                entry = {"runtime": fallback, "model": self.models[fallback], **({"effort": effort} if effort else {})}
                role.update(runtime=primary, ephemeral=True, fallbacks=[entry])
        self.app.apply_workflow(document, expected_revision=0, dry_run=False, caller_role="director")
        self.conn = psycopg.connect(listener_url, autocommit=True)
        self.aconn = psycopg.connect(self.admin, autocommit=True)

        # The launcher's entry as every generator writes one: the program, and its name for the start check.
        self.config_path = tmp / "pgu.json"
        self.config_path.write_text(json.dumps({
            "project": "pgu", "board_url": self.base, "session_dir": str(tmp / "sessions"), "layout": "columns",
            "desktop_access": {"mode": "headless"}, "presentation": {},
            "roles": [{"role": "main", "slot": 0, "target": "pgu-main:0.0", "tmux_session": "pgu-main",
                       "workdir": str(self.workdir), "cli": [primary], "live_commands": [primary],
                       "model": self.models[primary], "ephemeral": True, "env": {"PATH": os.environ["PATH"]}}]}))
        self.config = launcher.load_project_config("pgu", self.config_path)
        self.role = next(r for r in self.config.roles if r.role == "main")
        check(self.role.live_commands == [primary], f"the entry names its program, as real ones do: {self.role}")

        self.store = nl.PaneHookStateStore(tmp / "panes")
        gate = gate_mod.PaneActivityGate(state_store=self.store)
        gate.role_targets = {"main": self.role.target}
        self.sent: list[tuple[str, str]] = []
        self.listener = nl.TicketBoardNotifyListener(
            conninfo=listener_url, project="pgu", sender=self.send, activity_gate=gate.is_working,
            target_exists=lambda target: self.tmux("has-session", "-t", "=" + target.split(":")[0]).returncode == 0,
            poll_seconds=0, submission_confirm_seconds=0.2, submission_poll_seconds=0.05)
        self.listener.delivery_submitter = lambda _target: None
        self.answers: list[dict[str, Any]] = []
        self.listener.fallback_switcher = self.switcher
        self.kill_works, self.held_ticket = True, ""

    # -- the host ------------------------------------------------------------------------------------------------
    def program(self, name: str, body: str) -> None:
        path = self.bindir / name
        path.write_text(body)
        path.chmod(0o755)

    def provider(self, cli: str) -> None:
        """A program of that name that waits; /proc shows its name and arguments, as the real one's."""
        self.program(cli, f"#!{sys.executable}\nimport sys, time\nif '--version' in sys.argv: print('1.0'); sys.exit(0)\n"
                          "time.sleep(600)\n")

    def trust(self, trusted: bool) -> None:
        folder = str(self.workdir)
        for path, body in (
            (".claude.json", json.dumps({"projects": {folder: {"hasTrustDialogAccepted": trusted}}})),
            (".gemini/antigravity-cli/settings.json", json.dumps({"trustedWorkspaces": [folder] if trusted else []})),
            (".codex/config.toml", f'[projects."{folder}"]\ntrust_level = "trusted"\n' if trusted else ""),
        ):
            (self.home / path).parent.mkdir(parents=True, exist_ok=True)
            (self.home / path).write_text(body)

    def tmux(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([self.real_tmux, "-S", str(self.socket), *args], capture_output=True, text=True)

    def end_session(self, name: str) -> None:
        """Kill a session and return once a new one can be started (SYRD-1271).

        Where it was the server's last, the server ends too, and a `new-session` sent before it has gone is refused
        with "server exited unexpectedly". So ask until tmux no longer says that.
        """
        self.tmux("kill-session", "-t", f"={name}")
        end = time.monotonic() + 30
        while "server exited unexpectedly" in (asked := self.tmux("list-sessions")).stderr:
            check(time.monotonic() < end, f"the server that held {name} has gone: {asked.stderr}")
            time.sleep(0.1)

    def new_session(self, name: str, *args: str) -> None:
        """A detached session that really started."""
        done = self.tmux("new-session", "-d", "-s", name, *args)
        check(done.returncode == 0, f"{name} starts: {done.stderr}")

    def runner(self, args: Any, *rest: Any, **kwargs: Any) -> Any:
        if not self.kill_works and "kill-session" in args:
            return subprocess.CompletedProcess(args, 1, "", "")
        return subprocess.run(args, *rest, **kwargs)

    def alive(self) -> bool:
        return self.tmux("has-session", "-t", "=pgu-main").returncode == 0

    def running(self) -> str:
        """Which provider the role's pane runs, from the kernel; "" when it runs none or is gone."""
        # A commercial project's Hermes runs behind `hermes_data_policy.py`, so its own name stands further along.
        names = {Path(arg).name for argv in self.launcher.process_tree_argvs(self.launcher.pane_pid_for_role(self.role) or 0)
                 for arg in (argv if any(word.endswith("hermes_data_policy.py") for word in argv[:3]) else argv[:2])}
        return next((cli for cli in self.models if cli in names), "")

    # -- the board -----------------------------------------------------------------------------------------------
    def register(self) -> None:
        """What the pane's own registrar does before its provider starts: bind the pane's process to the role."""
        from scripts.ticket_board.peer_identity import read_process

        pane = read_process(self.launcher.pane_pid_for_role(self.role) or 0)
        runtime = self.running()
        now = self.aconn.execute("SELECT generation, process_pid FROM ticket_board.role_runtime_assignments "
                                 "WHERE role = 'main'").fetchone()
        if pane is None or not runtime or (now and now[1] == pane.pid):
            return
        self.app.register_runtime_assignment(
            role="main", runtime=runtime, target=self.role.target, worktree=str(self.workdir), session_dir=str(self.tmp),
            process_pid=pane.pid, process_start_time=pane.start_time, process_uid=os.getuid(),
            expected_generation=now[0] if now else 0)

    def opener(self, url: str, timeout: float = 5.0) -> Any:
        if url.endswith("/api/runtime-assignments"):
            self.register()
        return urllib.request.urlopen(url, timeout=timeout)

    def get(self, path: str) -> Any:
        with urllib.request.urlopen(self.base + path, timeout=10) as response:
            return json.loads(response.read())

    def fallback_state(self) -> dict[str, Any]:
        return next(r for r in self.get("/api/provider-fallbacks")["roles"] if r["role"] == "main")

    def ticket(self) -> str:
        made = self.fixture.post_json(self.base, "/api/tickets/actions/create_ticket",
                                      {"title": "Work", "body": "b", "assignee": "director"}, caller="director", expect=201)
        ticket = (made.get("ticket") or made)["id"]
        self.fixture.post_json(self.base, f"/api/tickets/{ticket}/actions/route", {"assignee": "main"}, caller="director")
        return ticket

    def out_of_quota(self) -> int:
        """Claude refuses the role's turn for its weekly limit: the pane at its prompt, and the listener's evidence."""
        self.store.write(self.role.target, "idle", source="claude.StopFailure")
        row = self.aconn.execute("SELECT generation, process_pid, process_start_time FROM "
                                 "ticket_board.role_runtime_assignments WHERE role = 'main'").fetchone()
        now = datetime.now(timezone.utc)
        noted = self.conn.execute("SELECT ticket_board.note_provider_quota('main', %s::jsonb)", (json.dumps({
            "runtime": self.primary, "generation": row[0], "pid": row[1], "start_time": row[2], "session": "s-1",
            "target": self.role.target, "source": "claude.StopFailure", "observed_at": now.isoformat(),
            "turn": f"stopfailure:{now.timestamp()}", "message": "You've hit your weekly limit", "limit": self.quota_limit,
            "account": ACCOUNT, "reset_at": (now + timedelta(days=3)).isoformat()}),)).fetchone()[0]
        noted = json.loads(text(noted)) if not isinstance(noted, dict) else noted
        check(noted.get("began"), f"the hold began: {noted}")
        return noted["hold"]

    def told_director(self) -> list[str]:
        return [text(r[0]) for r in self.aconn.execute(
            "SELECT message FROM ticket_board.ticket_notification_queue WHERE target_role = 'director' "
            "AND payload->>'kind' = 'provider_fallback_failure' ORDER BY id").fetchall()]

    # -- the listener --------------------------------------------------------------------------------------------
    def send(self, target: str, message: str) -> dict:
        self.sent.append((target, message))
        self.store.write(target, "busy", source="claude.UserPromptSubmit")
        self.store.write(target, "idle", source="claude.Stop")
        return {}

    def switcher(self, meta: dict[str, Any]) -> dict[str, Any]:
        """The helper the listener spawns, run here with its own arguments and the real launcher's start."""
        from scripts import provider_fallback_switch as helper

        switch = {"runtime": meta["fallback_runtime"], "model": meta["fallback_model"], "effort": meta["fallback_effort"],
                  "billing": meta["fallback_billing"]} if meta["action"] == "switch" else {}
        self.answers.append(helper.switch_role(
            self.config, config_path=self.config_path, role_name=meta["role"], action=meta["action"],
            pane_state_dir=self.tmp / "panes", opener=self.opener, runner=self.runner, **switch))
        return self.answers[-1]

    def fallback_pass(self) -> int:
        from scripts.ticket_board import provider_fallback

        self.listener.refresh_workflow(self.conn)
        return provider_fallback.run(self.listener, self.conn, environ={"TICKET_BOARD_FALLBACK_SWITCH_BACKOFF_SECONDS": "0"})

    def deliver(self) -> list[str]:
        """The listener's passes until the role has a notice, and one more: a started pane first settles for a while."""
        self.sent.clear()
        end, extra = time.monotonic() + 60, 1
        while time.monotonic() < end and extra >= 0:
            self.aconn.execute("UPDATE ticket_board.ticket_notification_queue SET next_attempt_at = clock_timestamp() "
                               "WHERE target_role = 'main'")
            self.listener.process_due_notifications(self.conn, max_notifications=20)
            extra -= any(target == self.role.target for target, _message in self.sent)
            time.sleep(0.5)
        return [message for target, message in self.sent if target == self.role.target]

    def start_primary(self) -> None:
        """The role's own pane (Claude, unless the case names another), started and registered as on any day."""
        rc = self.launcher.ensure_visible_role_session_for_viewer(
            self.role, mode="attach-or-start", session_dir=self.launcher.role_session_dir(self.config, self.role),
            pane_state_dir=self.tmp / "panes", bin_user="", runner=subprocess.run)
        end = time.monotonic() + 60
        while rc == 0 and self.running() != self.primary and time.monotonic() < end:
            time.sleep(0.1)  # a loaded host: the pane is there before its program is
        self.register()
        check(rc == 0 and self.running() == self.primary, f"the primary runs: rc={rc} running={self.running()!r}")

    def slot(self) -> dict[str, Any]:
        from scripts import presentation_controller

        report = presentation_controller.presentation_report(self.config, config_path=self.config_path)
        return next(s for s in report["slots"] if int(s["slot"]) == 0)

    def shown(self) -> bool:
        slot = self.slot()
        return (slot.get("actual_role"), slot.get("client_state"), (slot.get("worker") or {}).get("state")) == \
            ("main", "connected", "live")

    def close(self) -> None:
        self.tmux("kill-server")
        self.conn.close()
        self.aconn.close()
        self.server.shutdown()
        self.server.server_close()


def switch_and_return(p: Project) -> None:
    ticket = p.ticket()
    p.start_primary()
    from scripts import role_restart

    role_restart.reconnect_slots(p.config, config_path=p.config_path, role_name="main", runner=subprocess.run, print_func=print)
    check(p.shown(), f"the display slot shows the role before the outage: {p.slot()}")
    hold = p.out_of_quota()

    acted = p.fallback_pass()
    check(acted == 1 and p.answers[-1]["status"] == "switched" and p.running() == p.fallback,
          f"claude -> {p.fallback} succeeds on the program it was started with: {p.answers} running={p.running()!r}")
    pid = p.launcher.pane_pid_for_role(p.role)
    argv = [word for argv in p.launcher.process_tree_argvs(pid) for word in argv]
    check(MODELS[p.fallback] in argv and p.answers[-1]["new_pid"] == pid, f"on the fallback's model: {argv}")
    from scripts import provider_fallback_switch as helper

    names = helper.override_role_config(p.role, runtime=p.fallback, model=MODELS[p.fallback]).live_commands
    check(names == [p.fallback], f"the start check looks for that program alone, never the primary's: {names}")
    check(p.shown(), f"its display slot shows the replacement: {p.slot()}")
    state = p.fallback_state()
    check((state["mode"], state["fallback_index"]) == ("fallback", 1) and state["active_runtime"] == p.fallback and not p.told_director(),
          f"recorded as a fallback, nothing reported as failed: {state} {p.told_director()}")
    pane = p.store.read(p.role.target)
    check(pane is not None and pane.state == "idle" and pane.source.startswith("team_launcher"),
          f"the start itself left the idle state the listener needs: {pane}")
    got = p.deliver()
    # The role had not been given it yet, so this is its start, in a fresh conversation (SYRD-1167).
    check(len(got) == 2 and got[0] == "/clear" and ticket in got[1], f"the ticket's hand-over reaches the fallback pane, once: {got}")

    # The primary's hold ends when its account answers; the role returns at its next fresh session.
    p.fixture.post_json(p.base, f"/api/tickets/{ticket}/actions/defer", {"reason": "between tickets"}, caller="director")
    check(p.fallback_pass() == 0 and p.running() == p.fallback, "it stays on the fallback while the hold stands")
    ended = p.conn.execute("SELECT ticket_board.end_provider_holds_on_account(%s, clock_timestamp(), 'director', '', '{}')",
                           (ACCOUNT,)).fetchone()[0]
    ended = json.loads(text(ended)) if not isinstance(ended, list) else ended
    check(ended == [{"hold": hold, "role": "main"}], f"the account answered: {ended}")
    p.trust(False)  # a return is to a CLI that ran here: never refused over the question a new one would ask
    acted = p.fallback_pass()
    check(acted == 1 and p.answers[-1]["status"] == "restored" and p.running() == "claude",
          f"back on Claude: {p.answers[-1]} running={p.running()!r}")
    check(p.shown() and p.fallback_state()["mode"] == "primary", f"shown and recorded: {p.slot()} {p.fallback_state()}")


def attempt(p: Project, *, recognised: bool = True, registers: bool = True, kill_works: bool = True) -> tuple[dict[str, Any], str]:
    """One switch that must not succeed, and the one thing the Director is told of it."""
    from scripts import role_restart

    p.held_ticket = p.ticket()
    p.start_primary()
    p.out_of_quota()
    real_start, real_match = p.launcher.ensure_visible_role_session_for_viewer, p.launcher.live_command_matches_role

    def start(*args: Any, **kwargs: Any) -> int:
        rc = real_start(*args, **kwargs)
        p.kill_works = kill_works  # the old pane's end worked; only the replacement's may not
        return rc

    with mock.patch.object(p.launcher, "ensure_visible_role_session_for_viewer", start), \
            mock.patch.object(p.launcher, "live_command_matches_role", real_match if recognised else lambda *_a, **_k: False), \
            mock.patch.object(p, "register", p.register if registers else lambda: None), \
            mock.patch.object(role_restart, "REGISTER_TIMEOUT_SECONDS", 90.0 if registers else 3.0):
        acted = p.fallback_pass()
    p.kill_works = True
    said = p.told_director()
    check(acted == 0 and len(said) == 1, f"one report to the Director: acted={acted} {said} {p.answers[-1]}")
    return p.answers[-1], said[0]


def ended_unrecognised(p: Project) -> None:
    """Alive, and its start check says no -- as on syrd, whatever the reason next time."""
    answer, said = attempt(p, recognised=False)
    check(answer["status"] == "failed" and "exited 1" in answer["detail"] and answer.get("replacement") == "ended"
          and not p.alive(), f"a replacement that fails its check is not left running unrecorded: {answer} alive={p.alive()}")
    check("was ended: nothing is running for main" in said and "no replacement session is running" not in said,
          f"and the Director is told it was ended: {said}")
    check(f"restart-role pgu main --while-holding {p.held_ticket}" in said, f"with the way back: {said}")


def ended_unregistered(p: Project) -> None:
    answer, said = attempt(p, registers=False)
    check("did not register" in answer["detail"] and answer.get("replacement") == "ended" and not p.alive()
          and "was ended" in said, f"one the board never registered is ended too: {answer} alive={p.alive()} {said}")


def left_running(p: Project) -> None:
    answer, said = attempt(p, recognised=False, kill_works=False)
    check(answer.get("replacement") == "running" and p.alive() and "STILL RUNNING for main" in said,
          f"one that could not be ended is said to be running: {answer} {said}")


def gone(p: Project) -> None:
    p.program(p.fallback, "#!/bin/sh\nexit 3\n")
    answer, said = attempt(p, registers=False)
    check(answer["status"] == "failed" and answer.get("replacement") == "none" and not p.alive()
          and "no replacement session is running for main" in said, f"only a session that is gone is said to be: {answer} {said}")


def untrusted(p: Project) -> None:
    """The CLI's own folder question, which nobody would see: refused before the old pane is touched."""
    p.trust(False)
    answer, said = attempt(p)
    check(answer["status"] == "refused" and "trust" in answer["detail"] and str(p.workdir) in answer["detail"]
          and p.running() == "claude", f"an untrusted worktree keeps the old pane: {answer} running={p.running()!r}")
    check("left untouched" in said and "trust" in said, f"and the Director is told what to answer: {said}")


def set_to_commercial(p: Project) -> None:
    import contextlib
    import io

    from scripts import project_commercial, provider_fallback_switch, role_command, role_restart
    from scripts.ticket_board import model_policy, training_policy

    registry = p.tmp / "registry"
    registry.mkdir()

    def commercial(value: bool) -> None:
        (registry / "pgu.json").write_text(json.dumps({"commercial": {"value": value, "accounts": []}}))

    def pane() -> tuple[int, str]:
        pid = p.launcher.pane_pid_for_role(p.role)
        return pid, " ".join(" ".join(argv) for argv in p.launcher.process_tree_argvs(pid or 0))

    with mock.patch.object(model_policy, "REGISTRY_DIR", registry), mock.patch.object(training_policy, "accounts", lambda *_a, **_k: ()), \
            mock.patch.object(model_policy, "TRUSTED_OWNER_UIDS", frozenset({os.getuid()})):
        commercial(False)
        p.role.env["TICKET_BOARD_PROJECT"] = "pgu"
        ticket = p.ticket()
        p.start_primary()
        p.out_of_quota()
        check(p.fallback_pass() == 1 and p.running() == "hermes", f"on its fallback: {p.answers[-1]}")
        before = pane()
        check("hermes_data_policy" not in before[1], f"without the exclusion: {before}")
        commercial(True)
        said = "\n".join(project_commercial.hermes_restarts("pgu", p.config, model_policy.read_policy("pgu"), get=lambda _c, path: p.get(path)))
        check("sudo switchyard restart-role pgu main" in said and "refuses" not in said and "refused until" not in said,
              f"named: {said}")

        lines: list[str] = []
        # A pane this young counts as still starting; whether it is busy is `restart_role_idle_pane_live_test`'s.
        with mock.patch.object(role_restart, "caller_authority", lambda *_a, **_k: ""), \
                mock.patch.object(role_restart, "_role_is_busy", lambda *_a, **_k: ""), \
                mock.patch.object(p.launcher, "default_pane_state_dir_for_user", lambda *_a, **_k: p.tmp / "panes"):
            code = role_restart.restart_role_command(p.config, config_path=p.config_path, role_name="main",
                                                     while_holding=(ticket,), opener=p.opener, print_func=lines.append)
        after = pane()
        check(code == 0 and after[0] != before[0] and p.running() == "hermes", f"restart-role replaces it: {lines} {after}")
        check("hermes_data_policy" in after[1] and p.fallback_state()["mode"] == "fallback",
              f"on its fallback still, with the exclusion: {after} {p.fallback_state()}")


CASES = (("agy", switch_and_return), ("hermes", set_to_commercial), ("codex", switch_and_return), ("agy", ended_unrecognised), ("agy", ended_unregistered),
         ("agy", left_running), ("codex", gone), ("agy", untrusted), ("codex", untrusted))


def run_case(name: str) -> None:
    from scripts import role_self_restart, team_launcher as launcher
    from temporary_cluster import temporary_cluster

    os.environ["SYRD1126_PATH"] = os.environ["PATH"]
    fallback, scenario = next((f, case) for f, case in CASES if f"{f}:{case.__name__}" == name)
    with temporary_cluster(prefix="s1126", shutdown="immediate") as cluster, \
            tempfile.TemporaryDirectory(prefix="s1126.") as raw:
        tmp = Path(raw)
        with mock.patch.object(role_self_restart, "lock_path", lambda _c, r: tmp / "locks" / f"{r.role}.lock"), \
                mock.patch.object(launcher, "_owner_home_for_auth", lambda *_a, **_k: tmp / "home"):
            p = Project(tmp, cluster, fallback)
            try:
                scenario(p)
            finally:
                p.close()
    print(f"{name}: {CHECKS} checks ok")


def main() -> int:
    if sys.argv[1:]:
        for name in sys.argv[1:]:
            run_case(name)
        return 0
    # The cases share nothing -- each has its own process, board, tmux server and home -- so they run side by side.
    with ThreadPoolExecutor(max_workers=4) as pool:
        done = list(pool.map(lambda name: (name, subprocess.run([sys.executable, __file__, name], capture_output=True, text=True,
                                                                stdin=subprocess.DEVNULL)),
                             [f"{fallback}:{case.__name__}" for fallback, case in CASES]))
    failed = [(name, run) for name, run in done if run.returncode != 0]
    for name, run in done:
        print(run.stdout.strip().splitlines()[-1] if run.returncode == 0 else f"{name}: FAILED\n{run.stdout[-1500:]}{run.stderr[-3000:]}")
    print(f"provider_fallback_live_start_test: {'ok' if not failed else 'FAILED'}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main() if sys.argv[1:] else fixture_processes.owned_main(main))  # SYRD-1270: nothing it starts outlives it
