#!/usr/bin/env python3
"""SYRD-1131: a session recovery restarts what the role runs now, not the program its launcher entry names.

Both unattended recoveries built the replacement from the role's launcher entry. A role on an `agy` fallback that was
stuck at agy's menu would have come back as Claude, on the account that had just run out, while the board still
recorded the fallback; a role whose background session was recovered on a `claude` fallback would have come back on
its own model, or not at all.

`agy_menu` is real but for the providers: a private tmux server, stand-ins called claude and agy, a board, the
listener's fallback pass, the launcher's start, and the menu recovery as the listener's helper runs it. The other
cases drive `running_role` and the background recovery over a made `/proc`. Never calls a real provider.
"""

from __future__ import annotations

import dataclasses
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

import provider_fallback_live_start_test as rig  # noqa: E402  (isolates the tmux bus)
import fixture_processes  # noqa: E402

check = rig.check
AGY_MODEL, CLAUDE_MODEL = rig.MODELS["agy"], rig.MODELS["claude"]
LEVEL_MODEL = "gemini-4-neon-low"
MENU = ("  Quota limit reached", "", "> Upgrade your plan", "  Switch model", "",
        "Keyboard: up/down Navigate  enter Select  esc Close")


def argv_of(p: rig.Project) -> list[str]:
    return [word for argv in p.launcher.process_tree_argvs(p.launcher.pane_pid_for_role(p.role)) for word in argv]


def agy_menu(p: rig.Project) -> None:
    from provider_store_fixture import agy_conversation
    from scripts import agy_menu_recover, provider_fallback_switch, provider_resume, role_restart
    from scripts.ticket_board import listener_health, provider_prompt

    # An agy that stands at its quota menu once it has been given its work.
    out_of_quota = p.tmp / "agy-out-of-quota"
    p.program("agy", f"#!{sys.executable}\nimport pathlib, sys, time\nif '--version' in sys.argv: print('1.0'); sys.exit(0)\n"
                     f"while not pathlib.Path({str(out_of_quota)!r}).exists(): time.sleep(0.1)\n"
                     f"print({chr(10).join(MENU)!r}, flush=True)\ntime.sleep(600)\n")
    ticket = p.ticket()
    p.start_primary()
    role_restart.reconnect_slots(p.config, config_path=p.config_path, role_name="main", runner=subprocess.run,
                                 print_func=print)
    p.out_of_quota()
    check(p.fallback_pass() == 1 and p.running() == "agy", f"on the agy fallback: {p.answers} {p.running()!r}")
    recorded = p.fallback_state()
    got = p.deliver()
    check(len(got) == 2 and ticket in got[1], f"the fallback pane is handed the ticket: {got}")
    out_of_quota.touch()

    # Its conversation, as agy keeps one and the session record names it; and the turn that ran into the menu has ended.
    directory = p.launcher.role_session_dir(p.config, p.role)
    directory.mkdir(parents=True, exist_ok=True)
    agy_conversation(provider_resume.agy_conversation_root_for_session_dir(directory), "conv-1131", str(p.workdir))
    (directory / p.launcher.session_file_name(p.role.target)).write_text(json.dumps(
        {"target": p.role.target, "session_id": "conv-1131", "updated_at": time.time()}))
    p.store.write(p.role.target, "idle", source="gemini.Stop")

    def await_menu() -> None:
        """What the listener does: a recovery starts only once it has seen the menu on the pane. Before that the
        pane is one whose screen is moving, which is refused as working."""
        end = time.monotonic() + 60
        while True:
            seen = provider_prompt.open_prompt(p.tmux("capture-pane", "-p", "-t", p.role.target).stdout.splitlines())
            if seen is not None and seen.kind == "agy_quota_limit":
                return
            check(time.monotonic() < end, f"the menu appears on the pane: {seen}")
            time.sleep(0.1)

    def recover(opener=p.opener) -> dict:
        return agy_menu_recover.recover_agy_menu(
            p.config, config_path=p.config_path, role_name="main", opener=opener, runner=p.runner,
            pane_state_dir=p.tmp / "panes", process_table_reader=lambda: [])

    old = p.launcher.pane_pid_for_role(p.role)
    await_menu()

    answer = recover()
    check(answer["status"] == "restarted" and answer["old_pid"] == old and answer["new_pid"] != old,
          f"recovered from the menu: {answer}")
    check(p.running() == "agy", f"it comes back on agy, never the role's own program: {p.running()!r} {argv_of(p)}")
    argv = argv_of(p)
    check(AGY_MODEL in argv and CLAUDE_MODEL not in argv, f"on the fallback's model: {argv}")
    check("--conversation" in argv and argv[argv.index("--conversation") + 1] == "conv-1131"
          and answer["resumed_conversation"] == "conv-1131", f"with its conversation resumed: {argv} {answer}")
    state = p.fallback_state()
    check(all(state[key] == recorded[key] for key in ("mode", "fallback_index", "active_runtime", "active_model",
                                                       "switched_at"))
          and state["mode"] == "fallback" and state["active_runtime"] == "agy",
          f"still recorded as on the same fallback: {recorded} -> {state}")
    row = p.get("/api/runtime-assignments")["assignments"]["main"]
    check((row["runtime"], row["process_pid"]) == ("agy", answer["new_pid"]), f"registered as agy: {row}")
    check(p.shown(), f"its display slot shows the replacement: {p.slot()}")

    # Neither a board that does not say what the role runs, nor a conversation it cannot name, ends the pane.
    p.store.write(p.role.target, "idle", source="gemini.Stop")
    old = p.launcher.pane_pid_for_role(p.role)

    def silent(url: str, timeout: float = 5.0):
        if url.endswith("/api/provider-fallbacks"):
            raise OSError("no answer")
        return p.opener(url, timeout)

    answer = recover(silent)
    check(answer["status"] == "refused" and "did not say what main runs now" in answer["detail"]
          and p.launcher.pane_pid_for_role(p.role) == old,
          f"a board that does not say what the role runs leaves the pane alone: {answer}")

    # A conversation the board cannot name: the start would be refused, so the pane is not ended for it.
    from scripts import role_context_recovery

    unnamed = {"action": "refuse", "ticket": ticket, "reason": "its conversation was never confirmed"}
    await_menu()
    with mock.patch.object(role_context_recovery, "board_get", lambda _url: unnamed):
        answer = recover()
    check(answer["status"] == "refused" and "never confirmed" in answer["detail"]
          and p.launcher.pane_pid_for_role(p.role) == old and p.running() == "agy",
          f"a start the launcher would refuse ends nothing: {answer}")

    # A level then puts the fallback pane on another model than the fallback's recorded one, and the menu comes up
    # again: what the pane runs is kept, read from its own command line.
    p.store.write(p.role.target, "idle", source="gemini.Stop")
    level = provider_fallback_switch.switch_role(
        p.config, config_path=p.config_path, role_name="main", action="apply-model", runtime="agy", model=LEVEL_MODEL,
        resume_session_id="conv-1131", pane_state_dir=p.tmp / "panes", opener=p.opener, runner=p.runner,
        process_table_reader=lambda: [])
    old = p.launcher.pane_pid_for_role(p.role)
    check(level["status"] == "applied" and listener_health.model_of(old) == LEVEL_MODEL,
          f"the level's model, on the pane's own process (a shell above it would hide it): {level} {argv_of(p)}")
    p.store.write(p.role.target, "idle", source="gemini.Stop")
    await_menu()
    answer = recover()
    argv = argv_of(p)
    check(answer["status"] == "restarted" and answer["old_pid"] == old and p.running() == "agy"
          and LEVEL_MODEL in argv and AGY_MODEL not in argv, f"recovered on the level's model: {answer} {argv}")
    check(p.fallback_state()["active_model"] == AGY_MODEL, f"the fallback's record unchanged: {p.fallback_state()}")

    # The account answers, and the role returns to Claude as it would have.
    ended = p.conn.execute("SELECT ticket_board.end_provider_holds_on_account(%s, clock_timestamp(), 'director', '', '{}')",
                           (rig.ACCOUNT,)).fetchone()[0]
    check(ended, f"the account answered: {ended}")
    p.fixture.post_json(p.base, f"/api/tickets/{ticket}/actions/defer", {"reason": "between tickets"}, caller="director")
    check(p.fallback_pass() == 1 and p.answers[-1]["status"] == "restored" and p.running() == "claude",
          f"back on Claude: {p.answers[-1]} {p.running()!r}")
    check(p.fallback_state()["mode"] == "primary", f"and recorded so: {p.fallback_state()}")

    # On its own program again, there is no agy menu to recover: nothing is started over the Claude pane.
    old = p.launcher.pane_pid_for_role(p.role)
    p.store.write(p.role.target, "idle", source="claude.Stop")
    answer = recover()
    check(answer["status"] == "refused" and "records main on claude, not agy" in answer["detail"]
          and p.launcher.pane_pid_for_role(p.role) == old, f"a role that runs claude is not restarted as agy: {answer}")


def board(record: dict):
    """A board that says `record` of the role it is asked about, and nothing else."""
    def opener(url: str, timeout: float = 5.0):
        check(url == "http://board/api/provider-fallbacks", f"only the fallback record is asked for: {url}")
        return io.BytesIO(json.dumps({"roles": [{"role": "other", "mode": "fallback", "active_runtime": "codex",
                                                 "active_model": "not-this-role"}, record]}).encode())
    return opener


def running_role_cases() -> None:
    """What `running_role` builds, for each thing a board can say of a role."""
    from scripts import provider_fallback_switch as helper, team_launcher as launcher
    from scripts.ticket_board import api_credits

    with tempfile.TemporaryDirectory(prefix="s1131-role.") as raw:
        proc = Path(raw)

        def pane(pid: int, *argv: str) -> tuple[int, int]:
            (proc / str(pid)).mkdir()
            (proc / str(pid) / "cmdline").write_bytes(b"\0".join(word.encode() for word in argv) + b"\0")
            return pid, 77

        config = SimpleNamespace(board_url="http://board/")
        own = launcher.RoleConfig(
            role="main", slot=0, target="p-main:0.0", tmux_session="p-main", workdir=proc, cli=["/opt/bin/claude"],
            live_commands=["claude"], model="claude-opus-5-6", effort="low", resume_mode="flag",
            resume_flag="--resume", resume_subcommand="", model_arg="--model", extra_args=[], env={"KEEP": "1"},
            unset_env=(), detached=True, yolo=True, fresh_session_per_ticket=False)

        def ran(record: dict, running: tuple[int, int] | None, runtime: str, role=own):
            registration = {"runtime": runtime, "process_pid": running[0], "process_start_time": running[1]} \
                if running else {}
            return helper.running_role(config, role, registration=registration, pane=running, proc_root=proc,
                                       opener=board({"role": "main", **record}))

        primary = {"mode": "primary", "active_runtime": "claude", "active_model": "claude-opus-5-6"}
        as_entered = pane(1, "claude", "--model", "claude-opus-5-6[1m]", "--effort", "low")
        check(ran(primary, as_entered, "claude") is own, "a role on its own setting is started as its entry says")
        check(ran(primary, None, "claude") is own, "and so is one with no pane to read")
        check(ran({}, as_entered, "claude") is own, "and one the board's records do not name")
        long_context = dataclasses.replace(own, model="claude-opus-5-6[1m]")
        check(ran(primary, as_entered, "claude", long_context) is long_context, "Claude Code's 1M mark is no other model")

        level = ran(primary, pane(2, "claude", "--model", "claude-sonnet-5-6", "--effort", "low"), "claude")
        check((level.cli, level.model, level.effort) == (["claude"], "claude-sonnet-5-6", "low"),
              f"a level's model is kept: {level.cli} {level.model} {level.effort}")
        harder = ran(primary, pane(3, "claude", "--effort", "high"), "claude")
        check((harder.model, harder.effort) == ("claude-opus-5-6", "high"),
              f"and a level's effort, on the entry's model: {harder.model} {harder.effort}")
        unsaid = ran(primary, pane(7, "claude", "--model", "claude-sonnet-5-6"), "claude")
        check(unsaid.effort == "low", f"a pane that names no effort runs the entry's: {unsaid.effort}")

        # A fallback on the role's own program and model is still the fallback's setting, not the entry's.
        twin = ran({"mode": "fallback", "active_runtime": "claude", "active_model": "claude-opus-5-6",
                    "active_billing": "plan"}, as_entered, "claude")
        check(twin is not own and twin.fresh_session_per_ticket, "a fallback is built as the switch builds it")

        fallback = {"mode": "fallback", "active_runtime": "claude", "active_model": "claude-haiku-5-5",
                    "active_billing": "plan"}
        same = ran(fallback, pane(4, "claude", "--model", "claude-haiku-5-5", "--effort", "medium"), "claude")
        check((same.model, same.effort, same.env.get("KEEP")) == ("claude-haiku-5-5", "medium", "1"),
              f"a fallback of the same program: {same.model} {same.effort}")

        agy = {"mode": "fallback", "active_runtime": "agy", "active_model": "gemini-4-neon-high",
               "active_billing": "plan"}
        gone = ran(agy, None, "agy")
        check((gone.cli, gone.live_commands, gone.model, gone.effort, gone.resume_flag)
              == (["agy"], ["agy"], "gemini-4-neon-high", "", "--conversation"),
              f"no pane to read: the recorded fallback's program and model: {gone}")
        check(gone.env.get(api_credits.ROLE_BILLING_ENV) == "plan", f"with the record's billing: {gone.env}")
        dialled = ran(agy, pane(8, "agy", "--model", "gemini-4-neon-high", "--effort", "high"), "agy")
        check(dialled.effort == "", f"agy takes no effort from us: {dialled.effort}")
        flagged = dataclasses.replace(own, cli=["agy"], model="gemini-4-neon-high", effort="",
                                      extra_args=["--effort", "high"])
        running = pane(9, "agy", "--model", "gemini-4-neon-high", "--effort", "high")
        check(ran({"mode": "primary", "active_runtime": "agy"}, running, "agy", flagged) is flagged,
              "so an entry that passes agy the flag itself keeps it")

        # A pane the board registered on another program says nothing about the recorded one: the state an earlier
        # recovery left, Claude running where the board records agy.
        wrong = ran(agy, pane(5, "claude", "--model", "claude-opus-5-6"), "claude")
        check((wrong.cli, wrong.model) == (["agy"], "gemini-4-neon-high"), f"the record decides: {wrong.model}")
        stranger = pane(6, "claude", "--model", "claude-sonnet-5-6")
        unregistered = helper.running_role(
            config, own, registration={"runtime": "claude", "process_pid": 999, "process_start_time": 77},
            pane=stranger, proc_root=proc, opener=board({"role": "main", **primary}))
        check(unregistered is own, "nor does a pane the board never registered")


def background_recovery() -> None:
    """The background-session recovery starts the fallback's model, and recovers a role that is on Claude only now."""
    import claude_background_session_test as background
    from scripts import claude_session_recover, role_context_recovery, role_restart, team_launcher as launcher
    from scripts.ticket_board import notify_listener as nl

    def recover(role, record: dict, *, runtime: str, opener=None, model="claude-haiku-5-5") -> tuple[dict, list]:
        with tempfile.TemporaryDirectory(prefix="s1131-bg.") as raw:
            tmp = Path(raw)
            proc = background._make_fake_proc_root(tmp)
            pane_pid, daemon_pid = 6100, 6200
            background._write_fake_proc(
                proc, pane_pid, ppid=1, pgrp=pane_pid, sid=pane_pid, start_ticks=1000,
                argv=["/opt/claude", "--model", model, "--effort", "high"])
            background._write_fake_proc(proc, daemon_pid, ppid=pane_pid, pgrp=daemon_pid, sid=daemon_pid,
                                        start_ticks=2000, argv=["/opt/claude", "daemon", "run"])
            store = nl.PaneHookStateStore(tmp / "state")
            store.write("pgu-audit:0.0", "idle", source="claude.Stop", now=1700001000.0)
            screen = "\n".join(background.SCREENS["agent_view_after_left"])
            alive, started = [True], []

            def runner(argv, **_k):
                if "has-session" in argv:
                    return SimpleNamespace(returncode=0 if alive[0] else 1, stdout="", stderr="")
                if "kill-session" in argv:
                    alive[0] = False
                elif "capture-pane" in argv:
                    return SimpleNamespace(returncode=0, stdout=screen + "\n", stderr="")
                elif "display-message" in argv:
                    return SimpleNamespace(returncode=0, stdout=f"{pane_pid}\n", stderr="")
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            def ensure(target, **_k):
                started.append(target)
                alive[0] = True
                return 0

            def gone(pgid: int, sig: int) -> None:
                if sig == signal.SIGTERM:
                    background._write_fake_proc(proc, pgid, ppid=1, pgrp=pgid, sid=pgid, start_ticks=2000,
                                                argv=["claude", "daemon", "run"], state="Z")

            facts = {"declared": {"name": "audit", "active": True}, "leases": [], "holds": [], "reservation": None,
                     "registration": {"runtime": runtime, "process_pid": pane_pid, "process_start_time": 1000}}
            config = SimpleNamespace(project="pgu", roles=[role], run_as_user="", session_dir=tmp,
                                     role_state_isolation=False, board_url="http://board")
            clock = [0.0]
            with mock.patch.object(role_restart, "_lock", return_value=SimpleNamespace(close=lambda: None)), \
                    mock.patch.object(role_restart, "board_facts", return_value=facts), \
                    mock.patch.object(role_restart, "launch_preflight", return_value=[]), \
                    mock.patch.object(role_restart, "_await_registration",
                                      return_value={"process_pid": 6900, "process_start_time": 9000}), \
                    mock.patch.object(role_restart, "reconnect_slots", return_value=""), \
                    mock.patch.object(launcher, "role_session_dir", return_value=tmp), \
                    mock.patch.object(launcher, "session_id_for_role", return_value="conv-1"):
                answer = claude_session_recover.recover_role(
                    config, config_path=tmp / "pgu.json", role_name="audit", runner=runner,
                    opener=opener or board({"role": "audit", **record}), ensure=ensure, proc_root=proc,
                    pane_state_dir=tmp / "state", killpg=gone, clock=lambda: clock[0],
                    sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds),
                    process_table_reader=lambda: [(pane_pid, 1, 10, pane_pid, 1700000010.0),
                                                  (daemon_pid, pane_pid, 1, daemon_pid, 1700000020.0)])
            return answer, started

    fallback = {"mode": "fallback", "active_runtime": "claude", "active_model": "claude-haiku-5-5",
                "active_billing": "plan"}
    for own in ("claude", "agy"):
        role = background._make_role("audit", [own], ROOT)
        # The pane's model is not the record's: a level's, on top of the fallback.
        answer, started = recover(role, fallback, runtime="claude", model="claude-sonnet-5-6")
        check(answer["status"] == "recovered" and len(started) == 1, f"an {own} role on a claude fallback: {answer}")
        target = started[0]
        check((target.cli, target.model, target.effort) == (["claude"], "claude-sonnet-5-6", "high"),
              f"restarted as it ran: {target.cli} {target.model} {target.effort}")

    glm = {"mode": "fallback", "active_runtime": "claude-glm", "active_model": "glm-5.4", "active_billing": "plan"}
    answer, started = recover(background._make_role("audit", ["claude"], ROOT), glm, runtime="claude-glm",
                              model="glm-5.4")
    check(answer["status"] == "recovered" and len(started) == 1, f"a role on a claude-glm fallback: {answer}")
    check((started[0].cli, started[0].live_commands, started[0].model, started[0].effort)
          == (["claude-glm"], ["claude-glm"], "glm-5.4", "high"), f"restarted on GLM as it ran: {started[0].cli}")

    def silent(_url: str, timeout: float = 5.0):
        raise OSError("no answer")

    role = background._make_role("audit", ["claude"], ROOT)
    answer, started = recover(role, fallback, runtime="claude", opener=silent)
    check(answer["status"] == "refused" and "did not say what audit runs now" in answer["detail"] and not started,
          f"a board that does not say leaves the role alone: {answer}")
    asking = dataclasses.replace(role, env={"TICKET_BOARD_URL": "http://board"})
    unnamed = {"action": "refuse", "ticket": "PGU-1", "reason": "its conversation was never confirmed"}
    with mock.patch.object(role_context_recovery, "board_get", lambda _url: unnamed):
        answer, started = recover(asking, fallback, runtime="claude")
    check(answer["status"] == "refused" and "never confirmed" in answer["detail"] and not started,
          f"a start the launcher would refuse ends nothing: {answer}")

    agy = {"mode": "fallback", "active_runtime": "agy", "active_model": AGY_MODEL, "active_billing": "plan"}
    answer, started = recover(background._make_role("audit", ["claude"], ROOT), agy, runtime="claude")
    check(answer["status"] == "refused" and "not a claude role" in answer["detail"] and not started,
          f"a role the board records on agy is not restarted as Claude: {answer}")


def run_agy_menu() -> None:
    from scripts import provider_resume, role_self_restart, team_launcher as launcher
    from temporary_cluster import temporary_cluster

    os.environ["SYRD1126_PATH"] = os.environ["PATH"]
    with temporary_cluster(prefix="s1131", shutdown="immediate") as cluster, \
            tempfile.TemporaryDirectory(prefix="s1131.") as raw:
        tmp = Path(raw)
        os.environ["SHELL"] = "/bin/sh"  # as live panes have it: the pane's process is the CLI, not a shell above it
        with mock.patch.object(role_self_restart, "lock_path", lambda _c, r: tmp / "locks" / f"{r.role}.lock"), \
                mock.patch.object(launcher, "_owner_home_for_auth", lambda *_a, **_k: tmp / "home"), \
                mock.patch.object(provider_resume, "agy_conversation_root_for_session_dir",
                                  lambda *_a, **_k: tmp / "home" / ".gemini" / "antigravity-cli"):
            p = rig.Project(tmp, cluster, "agy")
            try:
                agy_menu(p)
            finally:
                p.close()


CASES = {"running_role": running_role_cases, "background_recovery": background_recovery, "agy_menu": run_agy_menu}


def main() -> int:
    for name in sys.argv[1:] or CASES:
        CASES[name]()
    print(f"recovery_on_fallback_live_test: {rig.CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(fixture_processes.owned_main(main))  # SYRD-1270: nothing it starts outlives it
