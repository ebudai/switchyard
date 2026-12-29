#!/usr/bin/env python3
"""SYRD-1061: live private-tmux tests for `scripts/agy_menu_recover.py` (never calls real `agy`).

Verifies:
1. Happy path: stops stuck agy pane, starts replacement resuming the recorded `--conversation`, awaits registration.
2. Bounded second start: when the first start fails after killing the old pane, a second start succeeds.
3. Refusals: refuses `director`, refuses busy pane / background child work, refuses open execution lease, refuses active quota hold.
"""

from __future__ import annotations

import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from tmux_bus_isolation import isolate_tmux_bus  # noqa: E402

isolate_tmux_bus()

from provider_store_fixture import agy_conversation  # noqa: E402
from scripts import agy_menu_recover, launch_environment, provider_resume, role_restart, role_self_restart, team_launcher as launcher  # noqa: E402
from scripts.ticket_board import notify_listener as nl, peer_identity  # noqa: E402
import fixture_processes  # noqa: E402

TMUX_SOCKET = f"s1061live-{os.getpid()}"
CHECKS = 0


def check(condition: object, detail: object) -> None:
    global CHECKS
    assert condition, detail
    CHECKS += 1


def tmux(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["tmux", "-L", TMUX_SOCKET, *args], capture_output=True, text=True)


def install_tmux_wrapper(bindir: Path, real_tmux: str) -> None:
    wrapper = bindir / "tmux"
    wrapper.write_text(
        "#!/bin/sh\n"
        f'case "$1" in -L|-S) exec {shlex.quote(real_tmux)} "$@" ;; esac\n'
        f'exec {shlex.quote(real_tmux)} -L {shlex.quote(TMUX_SOCKET)} "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)


def install_fake_agy(bindir: Path, log_path: Path) -> None:
    fake = bindir / "agy"
    fake.write_text(
        f"#!{sys.executable}\n"
        "import sys, time\n"
        f"open({str(log_path)!r}, 'a', encoding='utf-8').write(' '.join(sys.argv[1:]) + '\\n')\n"
        "time.sleep(120)\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)


def main() -> int:
    real_tmux = shutil.which("tmux")
    if not real_tmux:
        print("agy_menu_recover_live_test: skipped (no tmux)")
        return 0
    with tempfile.TemporaryDirectory(prefix="syrd1061-recover.") as tmp:
        tmp_path = Path(tmp)
        bindir = tmp_path / "bin"
        bindir.mkdir()
        workdir = tmp_path / "work"
        workdir.mkdir()
        sess_dir = tmp_path / "sessions"
        sess_dir.mkdir()
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        log_path = tmp_path / "agy-args.log"
        install_tmux_wrapper(bindir, real_tmux)
        install_fake_agy(bindir, log_path)
        old_path = os.environ.get("PATH", "")
        old_home = os.environ.get("HOME")
        fake_home = tmp_path / "home"
        fake_home.mkdir()
        os.environ["PATH"] = f"{bindir}:{old_path}"
        os.environ["HOME"] = str(fake_home)
        lock_dir = tmp_path / "locks"
        lock_dir.mkdir()
        agy_root = fake_home / ".gemini" / "antigravity-cli"
        lock_patch = mock.patch.object(
            role_self_restart,
            "lock_path",
            side_effect=lambda _cfg, role: lock_dir / f"{role.role}.successor.lock",
        )
        agy_root_patch = mock.patch.object(
            provider_resume,
            "agy_conversation_root_for_session_dir",
            return_value=agy_root,
        )
        lock_patch.start()
        agy_root_patch.start()
        try:
            (workdir / "director").mkdir()
            (workdir / "app").mkdir()
            config_path = tmp_path / "p1061.json"
            config_doc = {
                "project": "p1061",
                "board_url": "http://127.0.0.1:1/",
                "session_dir": str(sess_dir),
                "desktop_access": {"mode": "headless"},
                "roles": [
                    {"role": "director", "slot": 0, "workdir": str(workdir / "director"), "cli": [str(bindir / "agy")],
                     "model": "gemini-4-neon-medium", "resume_mode": "flag", "resume_flag": "--conversation"},
                    {"role": "app", "slot": 1, "workdir": str(workdir / "app"), "cli": [str(bindir / "agy")],
                     "model": "gemini-4-neon-medium", "resume_mode": "flag", "resume_flag": "--conversation"},
                ],
            }
            config_path.write_text(json.dumps(config_doc), encoding="utf-8")
            config = launcher.load_project_config("p1061", config_path)
            role_app = next(r for r in config.roles if r.role == "app")

            # Record a conversation id + local Antigravity store entry so resume uses --conversation conv-1061-live.
            conv_dir = launcher.role_session_dir(config, role_app)
            conv_dir.mkdir(parents=True, exist_ok=True)
            agy_conversation(
                provider_resume.agy_conversation_root_for_session_dir(conv_dir),
                "conv-1061-live",
                str(role_app.workdir),
            )
            rec_path = conv_dir / launcher.session_file_name(role_app.target)
            rec_path.write_text(json.dumps({
                "target": role_app.target,
                "session_id": "conv-1061-live",
                "updated_at": time.time(),
            }), encoding="utf-8")

            # Start initial pane in private tmux (under clean launch environment).
            with launch_environment.applied():
                rc = launcher.ensure_visible_role_session_for_viewer(
                    role_app, mode="attach-or-start", session_dir=launcher.role_session_dir(config, role_app),
                    pane_state_dir=state_dir, bin_user="", runner=subprocess.run,
                )
            check(rc == 0, f"initial fake agy pane started: rc={rc}")
            store = nl.PaneHookStateStore(state_dir)
            store.write(role_app.target, "idle", source="gemini.Stop")

            # Dynamic fake board API backed by the live private tmux pane pid.
            board_state: dict = {"leases": [], "holds": []}

            def current_reg(role_obj):
                pid = launcher.pane_pid_for_role(role_obj)
                if not pid:
                    return None
                proc = peer_identity.read_process(pid)
                if proc is None:
                    return None
                return {"role": role_obj.role, "runtime": "agy", "process_pid": proc.pid, "process_start_time": proc.start_time}

            def opener(url: str, timeout: float = 5.0):
                if url.endswith("/api/workflow"):
                    body = {"document": {"roles": [
                        {"name": "director", "active": True, "runtime": "agy", "capabilities": ["set_manually_controlled", "merge"]},
                        {"name": "app", "active": True, "runtime": "agy", "ephemeral": True},
                    ]}}
                elif url.endswith("/api/runtime-assignments"):
                    reg = current_reg(role_app)
                    body = {"assignments": {"app": reg} if reg else {}}
                elif url.endswith("/api/reservations"):
                    body = {"reservations": {"app": {"ticket": "P1061-1", "state": "in_progress"}}}
                elif url.endswith("/api/execution-leases"):
                    body = {"leases": list(board_state["leases"])}
                elif url.endswith("/api/provider-fallbacks"):
                    body = {"roles": [{"role": "app", "mode": "primary", "active_runtime": "agy"}]}
                elif url.endswith("/api/provider-holds"):
                    body = {"holds": list(board_state["holds"]), "accounts": {"held": []}}
                else:
                    raise AssertionError(f"unexpected URL {url}")
                return io.BytesIO(json.dumps(body).encode("utf-8"))

            # 1. Refuses director.
            res_dir = agy_menu_recover.recover_agy_menu(
                config, config_path=config_path, role_name="director", opener=opener, pane_state_dir=state_dir,
            )
            check(res_dir["status"] == "refused" and "director" in res_dir["detail"].lower(),
                  f"director is refused: {res_dir}")

            # 2. Refuses open execution lease.
            board_state["leases"] = [{"id": 7, "role": "app", "command": "pytest", "ended_at": None}]
            res_lease = agy_menu_recover.recover_agy_menu(
                config, config_path=config_path, role_name="app", opener=opener, pane_state_dir=state_dir,
            )
            check(res_lease["status"] == "refused" and "lease" in res_lease["detail"].lower(),
                  f"open execution lease is refused: {res_lease}")
            board_state["leases"] = []

            # 3. Refuses active quota hold.
            board_state["holds"] = [{"role": "app", "current": True, "state": "held"}]
            res_hold = agy_menu_recover.recover_agy_menu(
                config, config_path=config_path, role_name="app", opener=opener, pane_state_dir=state_dir,
            )
            check(res_hold["status"] == "refused" and "quota" in res_hold["detail"].lower(),
                  f"active quota hold is refused: {res_hold}")
            board_state["holds"] = []

            # 4. Refuses busy pane (live turn / background command running under pane).
            store.write(role_app.target, "busy", source="gemini.PreInvocation")
            res_busy = agy_menu_recover.recover_agy_menu(
                config, config_path=config_path, role_name="app", opener=opener, pane_state_dir=state_dir,
            )
            check(res_busy["status"] == "refused" and "working" in res_busy["detail"].lower(),
                  f"busy pane is refused: {res_busy}")
            store.write(role_app.target, "idle", source="gemini.Stop")

            # Also refuse when a background descendant process is running under the idle pane.
            app_pid = launcher.pane_pid_for_role(role_app)
            res_bg = agy_menu_recover.recover_agy_menu(
                config, config_path=config_path, role_name="app", opener=opener, pane_state_dir=state_dir,
                process_table_reader=lambda: [(app_pid, 1, 10, app_pid, 100.0), (999001, app_pid, 10, 999001, 101.0)],
            )
            check(res_bg["status"] == "refused" and "working" in res_bg["detail"].lower(),
                  f"background descendant under pane is refused: {res_bg}")

            # 5. Happy path: replaces pane and resumes the exact recorded conversation.
            old_pid = launcher.pane_pid_for_role(role_app)
            res_ok = agy_menu_recover.recover_agy_menu(
                config, config_path=config_path, role_name="app", opener=opener, pane_state_dir=state_dir,
                process_table_reader=lambda: [],
            )
            check(res_ok["status"] == "restarted" and res_ok["old_pid"] == old_pid and res_ok["new_pid"] != old_pid,
                  f"happy-path restart succeeded with new pid: {res_ok}")
            args_logged = log_path.read_text(encoding="utf-8")
            check("--conversation conv-1061-live" in args_logged,
                  f"replacement resumed recorded conversation: {args_logged!r}")

            # 6. Bounded second start: first ensure() fails -> second ensure() succeeds!
            store.write(role_app.target, "idle", source="gemini.Stop")
            ensure_calls = [0]

            def flaky_ensure(*args, **kwargs):
                ensure_calls[0] += 1
                if ensure_calls[0] == 1:
                    return 1
                return launcher.ensure_visible_role_session_for_viewer(*args, **kwargs)

            res_retry = agy_menu_recover.recover_agy_menu(
                config, config_path=config_path, role_name="app", opener=opener, pane_state_dir=state_dir,
                ensure=flaky_ensure, process_table_reader=lambda: [],
            )
            check(ensure_calls[0] == 2 and res_retry["status"] == "restarted",
                  f"bounded second start recovered transient first-start failure: calls={ensure_calls[0]}, res={res_retry}")
        finally:
            agy_root_patch.stop()
            lock_patch.stop()
            tmux("kill-server")
            os.environ["PATH"] = old_path
            if old_home is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = old_home
    print(f"agy_menu_recover_live_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(fixture_processes.owned_main(main))  # SYRD-1270: nothing it starts outlives it
