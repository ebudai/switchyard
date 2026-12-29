#!/usr/bin/env python3
"""SYRD-1280: `switchyard start` from a running role's pane drops the caller's pane identity
before starting or ensuring other roles, so running roles are not refused and no presentation
recovery status is left behind."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.dont_write_bytecode = True

from scripts import launch_phases, presentation_controller, team_launcher as launcher, worker_admission  # noqa: E402
from scripts.session_records import session_file_name  # noqa: E402

CHECKS = 0
DIRECTOR_SESSION = "director-session-1280"


def check(condition: object, detail: object) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


def _make_config(tmp: Path) -> tuple[launcher.ProjectConfig, Path]:
    roles = [
        {"role": "director", "slot": 0, "tmux_session": "p1280-director", "target": "p1280-director:0.0", "cli": ["claude"], "workdir": str(tmp / "wt-director")},
        {"role": "designer", "slot": 1, "tmux_session": "p1280-designer", "target": "p1280-designer:0.0", "cli": ["claude"], "workdir": str(tmp / "wt-designer")},
        {"role": "audit", "slot": 2, "tmux_session": "p1280-audit", "target": "p1280-audit:0.0", "cli": ["claude"], "workdir": str(tmp / "wt-audit")},
        {"role": "gameplay", "slot": 3, "tmux_session": "p1280-gameplay", "target": "p1280-gameplay:0.0", "cli": ["claude"], "workdir": str(tmp / "wt-gameplay")},
        {"role": "graphics", "slot": 4, "tmux_session": "p1280-graphics", "target": "p1280-graphics:0.0", "cli": ["claude"], "workdir": str(tmp / "wt-graphics")},
        {"role": "generalist", "slot": 5, "tmux_session": "p1280-generalist", "target": "p1280-generalist:0.0", "cli": ["claude"], "workdir": str(tmp / "wt-generalist")},
        {"role": "detective", "detached": True, "tmux_session": "p1280-detective", "target": "p1280-detective:0.0", "cli": ["claude"], "workdir": str(tmp / "wt-detective")},
    ]
    session_dir = tmp / "sessions"
    session_dir.mkdir(parents=True, exist_ok=True)
    config_path = tmp / "p1280.json"
    config_path.write_text(
        json.dumps(
            {
                "project": "p1280",
                "layout": "2x3",
                "session_dir": str(session_dir),
                "roles": roles,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    config = launcher.load_project_config("p1280", config_path)
    for role in config.roles:
        sid = DIRECTOR_SESSION if role.role == "director" else f"{role.role}-session-1280"
        role_dir = launcher.role_session_dir(config, role)
        role_dir.mkdir(parents=True, exist_ok=True)
        (role_dir / session_file_name(role.target)).write_text(
            json.dumps({"target": role.target, "session_id": sid}) + "\n",
            encoding="utf-8",
        )
    return config, config_path


def _fake_runner_all_running(seen_envs: list[dict[str, str]] | None = None):
    def runner(args, **_kwargs):
        cmd = [str(a) for a in args]
        if seen_envs is not None and "pane" in cmd:
            seen_envs.append(dict(os.environ))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    return runner


def _ambient_director_env() -> dict[str, str]:
    return {
        "TICKET_BOARD_PANE_SESSION_ID": DIRECTOR_SESSION,
        "PGU_PANE_SESSION_ID": DIRECTOR_SESSION,
        "TICKET_BOARD_PANE_TARGET": "p1280-director:0.0",
        "TICKET_BOARD_CALLER_ROLE": "director",
        "TMUX_PANE": "%1",
        "CLAUDECODE": "1",
        launcher.PRESENTATION_HANDOFF_FD_ENV: "9",
    }


def test_start_separate_layout_from_director_pane_does_not_refuse_running_roles() -> None:
    with tempfile.TemporaryDirectory(prefix="syrd1280-sep.") as tmp:
        tmp_path = Path(tmp)
        config, config_path = _make_config(tmp_path)
        failed_roles: dict[str, str] = {}
        unstarted_seen: list[tuple[str, ...]] = []
        stderr = io.StringIO()

        def fake_launch_presentation(*_args, unstarted=(), **_kwargs):
            unstarted_seen.append(tuple(unstarted))
            return 0

        with mock.patch.dict(os.environ, _ambient_director_env()), \
             mock.patch.object(presentation_controller, "presentation_enabled", return_value=True), \
             mock.patch.object(presentation_controller, "launch_presentation", side_effect=fake_launch_presentation), \
             mock.patch.object(worker_admission, "for_launch", return_value={}), \
             mock.patch.object(launcher, "ensure_owner_state_dirs"), \
             mock.patch.object(launcher, "seed_initial_pane_idle_state"), \
             redirect_stderr(stderr):
            result = launch_phases._start_workers_and_present(
                config,
                allow_stale_launcher=False,
                config_path=config_path,
                delegate_role_sessions_to_owner=False,
                effective_pane_state_dir=tmp_path / "pane-state",
                failed_roles=failed_roles,
                force_reload=False,
                konsole_process_launcher=None,
                layout_environ={},
                layout_mode=launcher.LAYOUT_MODE_SEPARATE,
                layout_output=None,
                mode="attach-or-start",
                output_path=tmp_path / "layout.json",
                pane_script_path=tmp_path / "team-launcher",
                print_func=lambda _msg: None,
                role_process_runner=_fake_runner_all_running(),
                runner=_fake_runner_all_running(),
                window_title="p1280",
            )
            env_after = dict(os.environ)

        check(isinstance(result, launch_phases.WorkerStartup), f"expected WorkerStartup, got {result!r}")
        check(result.worker_start_exit_code == 0, f"expected exit 0, got {result.worker_start_exit_code}")
        check(failed_roles == {}, f"expected no failed_roles, got {failed_roles!r}")
        check(unstarted_seen == [()], f"expected empty unstarted, got {unstarted_seen!r}")
        check(stderr.getvalue() == "", f"expected empty stderr, got {stderr.getvalue()!r}")
        check(env_after.get("TICKET_BOARD_PANE_SESSION_ID") == DIRECTOR_SESSION, "caller session id restored")
        check(env_after.get(launcher.PRESENTATION_HANDOFF_FD_ENV) == "9", "handoff fd restored")


def test_start_viewer_layout_from_director_pane_preserves_handoff_env() -> None:
    with tempfile.TemporaryDirectory(prefix="syrd1280-viewer.") as tmp:
        tmp_path = Path(tmp)
        config, config_path = _make_config(tmp_path)
        failed_roles: dict[str, str] = {}
        handoff_env_seen: list[str | None] = []
        stderr = io.StringIO()

        def fake_hand_back(*_args, **_kwargs):
            handoff_env_seen.append(os.environ.get(launcher.PRESENTATION_HANDOFF_FD_ENV))
            return True

        with mock.patch.dict(os.environ, _ambient_director_env()), \
             mock.patch.object(presentation_controller, "presentation_enabled", return_value=True), \
             mock.patch.object(presentation_controller, "launch_presentation", return_value=0), \
             mock.patch.object(worker_admission, "for_launch", return_value={}), \
             mock.patch.object(launcher, "ensure_owner_state_dirs"), \
             mock.patch.object(launcher, "seed_initial_pane_idle_state"), \
             mock.patch.object(launcher, "running_through_tenant_control", return_value=True), \
             mock.patch.object(launcher, "hand_presentation_back_to_the_caller", side_effect=fake_hand_back), \
             redirect_stderr(stderr):
            result = launch_phases._start_workers_and_present(
                config,
                allow_stale_launcher=False,
                config_path=config_path,
                delegate_role_sessions_to_owner=False,
                effective_pane_state_dir=tmp_path / "pane-state",
                failed_roles=failed_roles,
                force_reload=False,
                konsole_process_launcher=None,
                layout_environ={},
                layout_mode=launcher.LAYOUT_MODE_VIEWER,
                layout_output=None,
                mode="attach-or-start",
                output_path=tmp_path / "layout.json",
                pane_script_path=tmp_path / "team-launcher",
                print_func=lambda _msg: None,
                role_process_runner=_fake_runner_all_running(),
                runner=_fake_runner_all_running(),
                window_title="p1280",
            )

        check(isinstance(result, launch_phases.WorkerStartup) and result.worker_start_exit_code == 0,
              f"viewer start succeeded: {result!r}")
        check(failed_roles == {}, f"no failed roles in viewer layout: {failed_roles!r}")
        check(stderr.getvalue() == "", f"no stderr in viewer layout: {stderr.getvalue()!r}")
        check(handoff_env_seen == ["9"], f"handoff env preserved for hand_presentation_back: {handoff_env_seen!r}")


def test_start_delegated_pane_commands_do_not_inherit_caller_pane_identity() -> None:
    with tempfile.TemporaryDirectory(prefix="syrd1280-delegated.") as tmp:
        tmp_path = Path(tmp)
        config, config_path = _make_config(tmp_path)
        seen_envs: list[dict[str, str]] = []
        runner = _fake_runner_all_running(seen_envs)

        with mock.patch.dict(os.environ, _ambient_director_env()), \
             mock.patch.object(presentation_controller, "presentation_enabled", return_value=True), \
             mock.patch.object(presentation_controller, "launch_presentation", return_value=0), \
             mock.patch.object(worker_admission, "for_launch", return_value={}), \
             mock.patch.object(launcher, "ensure_owner_state_dirs"):
            result = launch_phases._start_workers_and_present(
                config,
                allow_stale_launcher=False,
                config_path=config_path,
                delegate_role_sessions_to_owner=True,
                effective_pane_state_dir=tmp_path / "pane-state",
                failed_roles={},
                force_reload=False,
                konsole_process_launcher=None,
                layout_environ={},
                layout_mode=launcher.LAYOUT_MODE_SEPARATE,
                layout_output=None,
                mode="attach-or-start",
                output_path=tmp_path / "layout.json",
                pane_script_path=tmp_path / "team-launcher",
                print_func=lambda _msg: None,
                role_process_runner=runner,
                runner=runner,
                window_title="p1280",
            )

        check(isinstance(result, launch_phases.WorkerStartup) and result.worker_start_exit_code == 0,
              f"delegated start succeeded: {result!r}")
        check(len(seen_envs) == 7, f"expected 7 pane invocations (1 detached + 6 visible), got {len(seen_envs)}")
        for env in seen_envs:
            check("TICKET_BOARD_PANE_SESSION_ID" not in env, "delegated runner did not see TICKET_BOARD_PANE_SESSION_ID")
            check("PGU_PANE_SESSION_ID" not in env, "delegated runner did not see PGU_PANE_SESSION_ID")
            check("CLAUDECODE" not in env, "delegated runner did not see CLAUDECODE")


def main() -> int:
    for name, case in sorted(globals().items()):
        if name.startswith("test_") and callable(case):
            case()
    print(f"launch_start_pane_identity_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
