#!/usr/bin/env python3
"""SYRD-1209: the worker pool and `switchyard upgrade` on a role that runs on a fallback, on real panes.

Both matched a live pane against the role's launcher entry alone. The rig is `start_on_fallback_live_test.py`'s: a
private tmux server, stand-in CLIs that only wait, a real board and listener, a real checkout and role worktrees. The
role here is an ephemeral one with a fallback of another runtime, put there by the listener's own switch.

* The pool did harm: `observe_worker` said the worker's live pane was "not running" its runtime, so `worker-pool
  start` refused and advised a restart, which ends the fallback pane. It now observes by `start`'s rule
  (`provider_fallback_switch.running_as`). A pane running neither program is reported as before; a board that does not
  answer leaves such a pane "unknown", to be left alone.
* The upgrade does none, and is not changed. Of its three matches, the two that finish an interrupted provider-state
  record skip the fallback role (nothing written, nothing said, and the next `start` leaves its pane alone). The
  third, the identity probe, is read only for roles with their own accounts, which the upgrade has none of by then.
"""

from __future__ import annotations

import contextlib
import dataclasses
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable
from unittest import mock

import provider_fallback_live_start_test as rig
from provider_fallback_live_start_test import ROOT, check
from restart_role_on_fallback_live_test import pane, to_fallback
from start_on_fallback_live_test import Started, a_ticket_branch_and_a_newer_main, look, refuse_connections


# -- the worker pool -----------------------------------------------------------------------------------------------

def worker_start(p: Started) -> Any:
    """`worker-pool start`, for a member with nothing in the way of starting it."""
    from scripts import worker_pool

    ready = mock.Mock(role="main", blockers=())
    return worker_pool.start_worker(p.config, mock.Mock(), "main", readiness=[ready], config_path=p.config_path,
                                    script_path=ROOT / "scripts" / "team-launcher", pane_state_dir=p.tmp / "panes")


def observe(p: Started, **kwargs: Any) -> tuple[str, str]:
    from scripts import worker_pool

    return worker_pool.observe_worker(p.config, "main", runner=subprocess.run, **kwargs)


def other_program(p: Started) -> None:
    """The role's pane replaced by one that runs neither its own program nor its fallback."""
    p.tmux("kill-session", "-t", "=pgu-main")
    p.program("other", f"#!{sys.executable}\nimport time\ntime.sleep(600)\n")
    p.tmux("new-session", "-d", "-s", "pgu-main", "-c", str(p.workdir), str(p.bindir / "other"))


def worker_observed(p: Started) -> None:
    to_fallback(p)
    before = (pane(p)[0], *look(p))
    state, seen = observe(p)
    check(state == "running", f"a worker on its fallback is running: {state}: {seen}")
    started = worker_start(p)
    check(started.action == "already running" and started.succeeded, f"nothing to start: {started}")
    from scripts import ephemeral_command

    role = ephemeral_command.start_role(p.config, "main", config_path=p.config_path)
    check(role[0] == "already running", f"`switchyard ephemeral disable` leaves it: {role}")
    check((pane(p)[0], *look(p)) == before, f"same pane, worktree and record: {look(p)} was {before}")
    # A question its screen is stopped at is read as the program the pane runs, not the launcher's.
    from scripts import worker_screen

    asked: list[str] = []
    with mock.patch.object(worker_screen, "live_question",
                           lambda role, *_a, **_k: asked.append(p.launcher._role_cli_name(role)) or "asked"):
        state, seen = observe(p)
    check(state == "blocked" and asked == [p.fallback], f"the fallback's screen is read: {state} {asked} {seen}")


def worker_own_program(p: Started) -> None:
    p.start_primary()
    check(observe(p)[0] == "running", f"on its own program: {observe(p)}")
    refuse_connections(p)
    check(observe(p)[0] == "running", f"and with a board that does not answer: {observe(p)}")


def worker_neither(p: Started) -> None:
    to_fallback(p)
    other_program(p)
    state, seen = observe(p)
    check(state == "not its runtime" and p.primary in seen, f"as before: {state}: {seen}")
    started = worker_start(p)
    check(started.action == "not started" and "worker-pool pgu restart main" in started.detail, f"{started}")


def worker_board_silent(p: Started) -> None:
    """Nothing says what the pane runs: it is not called running, stopped or foreign, and nothing is done to it."""
    to_fallback(p)
    before = (pane(p)[0], p.running())
    refuse_connections(p)
    state, seen = observe(p)
    check(state == "unknown" and "the board did not say what it runs" in seen, f"{state}: {seen}")
    started = worker_start(p)
    check(started.action == "not started" and "restart" not in started.detail
          and "worker-pool pgu status" in started.detail, f"left alone, no restart advised: {started}")
    check((pane(p)[0], p.running()) == before, f"same pane: {pane(p)} was {before}")


def worker_stopped(p: Started) -> None:
    to_fallback(p)
    p.tmux("kill-session", "-t", "=pgu-main")
    check(observe(p)[0] == "stopped", f"no session: {observe(p)}")


# -- switchyard upgrade --------------------------------------------------------------------------------------------

def interrupted_state(p: Started, *, dry_run: bool) -> tuple[bool, list[str]]:
    """The upgrade's repair of a broken provider-state store, with main's store broken until it is repaired."""
    from scripts import role_state_restore

    repaired: list[str] = []
    said: list[str] = []
    with mock.patch.object(p.launcher, "provider_state_store_problem",
                           lambda _c, role: "" if repaired or role.role != "main" else "not the owner's"), \
            mock.patch.object(p.launcher, "repair_role_state_ownership",
                              lambda *_a, **k: k["dry_run"] or repaired.append("yes") or True):
        done = role_state_restore.restore_interrupted_role_state(
            p.config, dry_run=dry_run, runner=subprocess.run, print_func=said.append, owner_home=p.home)
    return done, said


def upgrade_record(p: Started) -> None:
    """The one thing the upgrade writes about a live pane: skipped for a role on its fallback, and no harm follows."""
    to_fallback(p)
    a_ticket_branch_and_a_newer_main(p)
    before = (pane(p)[0], *look(p))
    for dry_run in (True, False):
        done, said = interrupted_state(p, dry_run=dry_run)
        check(done and said == [], f"the upgrade goes on and says nothing of main: {done} {said}")
    check(p.launcher.recorded_provider_state_generation(p.config, p.role) == "", "no record written for its pane")
    code, started = p.start()
    check(code == 0 and (pane(p)[0], *look(p)) == before,
          f"the launch after the upgrade leaves it, record or no record: {code} {look(p)} was {before}\n{started}")


def upgrade_record_own(p: Started) -> None:
    """The control: on its own program the record is finished, so the case above reaches the same code."""
    p.start_primary()
    done, said = interrupted_state(p, dry_run=False)
    check(done and any("finished the provider-state record main" in line for line in said), f"{done} {said}")


def upgrade_identities(p: Started) -> None:
    """The identity probe does not see a fallback pane, and nothing of the upgrade turns on it: no role of this project
    has its own account, so the cutover is complete and there is nothing to repatriate."""
    to_fallback(p)
    before = (pane(p)[0], *look(p))
    check("main" not in p.launcher.running_role_identities(p.config), "the probe does match the launcher entry alone")
    cutover = p.launcher.role_account_cutover(p.config, runner=subprocess.run)
    check(cutover.is_complete and not cutover.is_partial, f"no probe is read: {cutover}")
    moved, problems = p.launcher.repatriate_role_runtime_state(
        p.config, config_path=p.config_path, dry_run=True, runner=subprocess.run)
    check(problems == [], f"nothing refuses the upgrade: {moved} {problems}")
    check((pane(p)[0], *look(p)) == before, f"untouched: {look(p)} was {before}")


SCENARIOS: tuple[Callable[[Started], None], ...] = (
    worker_observed, worker_own_program, worker_neither, worker_board_silent, worker_stopped,
    upgrade_record, upgrade_record_own, upgrade_identities,
)
PAIRS = {"claude": ("claude", "agy"), "claude-sdk": ("claude-sdk", "claude")}
CASES = [("claude", scenario.__name__) for scenario in SCENARIOS] + [("claude-sdk", "worker_observed")]


def run_case(name: str) -> None:
    import os

    from scripts import role_self_restart, team_launcher as launcher
    from scripts.ticket_board import api_credits
    from temporary_cluster import temporary_cluster

    os.environ["SYRD1126_PATH"] = os.environ["PATH"]
    os.environ["SHELL"] = "/bin/sh"
    os.environ.pop(api_credits.KEY_FILE_ENV, None)
    pair, scenario = name.split(":")
    primary, fallback = PAIRS[pair]
    with temporary_cluster(prefix="s1209", shutdown="immediate") as cluster, \
            tempfile.TemporaryDirectory(prefix="s1209.") as raw:
        tmp = Path(raw)
        with mock.patch.object(role_self_restart, "lock_path", lambda _c, r: tmp / "locks" / f"{r.role}.lock"), \
                mock.patch.object(launcher, "_owner_home_for_auth", lambda *_a, **_k: tmp / "home"), \
                mock.patch.object(launcher, "_control_repository_owner_home", lambda _config: tmp), \
                mock.patch.object(launcher, "AGY_CONVERSATION_ROOT", tmp / "home" / launcher.AGY_CREDENTIAL_DIR_NAME):
            p = Started(tmp, cluster, fallback, primary=primary, effort="high" if fallback != "agy" else "",
                        models={"claude-sdk": "claude-opus-5-5", fallback: rig.MODELS[fallback]})
            try:
                key = api_credits.default_key_path(p.home)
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
    # The cases share nothing -- each has its own process, board, tmux server and home -- so they run side by side.
    names = [f"{pair}:{scenario}" for pair, scenario in CASES]
    with ThreadPoolExecutor(max_workers=4) as pool:
        done = list(pool.map(lambda name: (name, subprocess.run(
            [sys.executable, __file__, name], capture_output=True, text=True, stdin=subprocess.DEVNULL)), names))
    failed = [name for name, run in done if run.returncode != 0]
    for name, run in done:
        print(run.stdout.strip().splitlines()[-1] if run.returncode == 0
              else f"{name}: FAILED\n{run.stdout[-2000:]}{run.stderr[-3000:]}")
    print(f"upgrade_and_pool_on_fallback_live_test: {'ok' if not failed else 'FAILED'}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
