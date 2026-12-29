#!/usr/bin/env python3
"""SYRD-76: an operator attaches to a role by project and role name.

During the partial per-role-account migration `tmux ls` under the project owner
showed only `<project>-display-N` proxy sessions while the worker lived on
another Unix user's tmux server. Reaching a role then meant knowing a slot
number, an account, or an internal session name -- none of which an operator
should have to hold. `switchyard attach <project> <role>` resolves all three
from the registered assignment.

The registered row is the resolver, not the launcher projection, for the same
reason presentation uses it: a replacement worker may sit on a recovery target,
and the operator still names the role.
"""

from __future__ import annotations

import fcntl
import shutil
import struct
import termios
import time
from types import SimpleNamespace
from typing import Any

from team_launcher_test_helpers import *
from tmux_socket_cleanup import (
    assert_private_tmux_socket,
    kill_private_tmux_server,
    private_tmux_args,
    private_tmux_socket,
)
from scripts import presentation_controller
import fixture_processes  # noqa: E402

PROJECT = "porter"
ROLES = ("director", "app")
# Captured at import, before `run_team_launcher_tests` replaces it with an
# identity function for the whole module. These launcher suites have no board
# to ask, so that stub is right for every case but the one below -- which is
# about the resolution itself and has to drive the real thing.
_REAL_RUNTIME_ASSIGNMENT_CONFIG = presentation_controller.runtime_assignment_config


def _config(root: Path, *, project: str = PROJECT, run_as_user: str = "", role_accounts: bool = False):
    layout = root / "layout.json"
    layout.write_text(
        json.dumps(team_launcher._new_project_layout_payload(2), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    roles = []
    for slot, role in enumerate(ROLES):
        entry = {
            "role": role,
            "slot": slot,
            "tmux_session": f"{project}-{role}",
            "target": f"{project}-{role}:0.0",
            "workdir": str(root / role),
            "cli": ["codex"],
            "live_commands": ["codex"],
        }
        if role_accounts:
            entry["run_as_user"] = f"{project}-{role}"
        roles.append(entry)
        (root / role).mkdir(exist_ok=True)
    payload = {
        "project": project,
        "layout": str(layout),
        "session_dir": str(root / "sessions"),
        "presentation": {"slot_count": 2, "layouts": {"default": {"0": "director", "1": "app"}}},
        "roles": roles,
    }
    if run_as_user:
        payload["run_as_user"] = run_as_user
    path = root / f"{project}.json"
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return load_project_config(project, path)


class _Tenant:
    """A runner whose roles are live, recording every tmux call it is given."""

    def __init__(self, *, live: set[str] | None = None, project: str = PROJECT):
        self.project = project
        self.live = {f"{project}-{role}" for role in ROLES} if live is None else set(live)
        self.calls: list[list[str]] = []
        self.clients: dict[str, list[str]] = {}
        self.fail: set[str] = set()  # SYRD-973: tmux subcommands this tenant refuses

    def __call__(self, args, **kwargs):
        argv = list(args)
        self.calls.append(argv)
        # Presentation reaches a role account's server through `sudo -u <acct>
        # -H tmux ...`. A runner that only understands bare tmux argv reports
        # every cross-account role as absent, which is the state in which this
        # command would never lock or attach anything.
        if argv[:2] == ["sudo", "-u"]:
            argv = argv[4:] if argv[3:4] == ["-H"] else argv[3:]
        if argv[:1] != ["tmux"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[1:2] and argv[1] in self.fail:
            return subprocess.CompletedProcess(argv, 1, "", f"refused {argv[1]}")
        target = ""
        if "-t" in argv:
            target = argv[argv.index("-t") + 1].lstrip("=").split(":", 1)[0]
        if argv[1:2] == ["has-session"]:
            return subprocess.CompletedProcess(argv, 0 if target in self.live else 1, "", "can't find session")
        if argv[1:2] == ["display-message"]:
            return subprocess.CompletedProcess(argv, 0, "0\n", "")
        if argv[1:2] == ["list-clients"]:
            return subprocess.CompletedProcess(argv, 0, "\n".join(self.clients.get(target, [])), "")
        return subprocess.CompletedProcess(argv, 0, "", "")


def _attach(config, role_name, *, runner, **kwargs):
    """Run the command with the attach itself captured instead of performed."""
    captured: list[list[str]] = []
    printed: list[str] = []
    result = presentation_controller.attach_role_command(
        config,
        role_name=role_name,
        runner=runner,
        attacher=lambda argv: captured.append(argv) or kwargs.get("exit_code", 0),
        print_func=printed.append,
        **{k: v for k, v in kwargs.items() if k != "exit_code"},
    )
    return result, captured, "\n".join(printed)


def test_an_operator_attaches_by_role_name_alone() -> None:
    """The whole ask: a project and a role, nothing internal."""
    with tempfile.TemporaryDirectory(prefix="attach-by-name.") as tmp:
        config = _config(Path(tmp))
        tenant = _Tenant()

        result, captured, printed = _attach(config, "app", runner=tenant)

        assert result == 0, printed
        assert len(captured) == 1, captured
        argv = captured[0]
        # tmux refuses to nest without this, and an operator may well already
        # be inside tmux when they run the command.
        assert argv[:2] == ["env", "TMUX="], argv
        assert argv[2] == "tmux", argv
        assert argv[3] == "attach", argv
        assert argv[-2:] == ["-t", "=porter-app"], argv
        assert "app" in printed and "detached" in printed, printed


def test_the_session_comes_from_the_registered_assignment() -> None:
    """A replacement worker is reached by the role's name, not by convention.

    The launcher projection still says `porter-app`; the board says the live
    worker is somewhere else. Attaching must follow the board, which is the row
    notifications and write authority already resolve from.
    """
    with tempfile.TemporaryDirectory(prefix="attach-registered.") as tmp:
        root = Path(tmp)
        config = team_launcher.replace(_config(root), role_state_isolation=True)
        recovery = "porter-app-r2:0.0"
        payload = {
            "project": PROJECT,
            "authority_mode": "process",
            "assignments": {
                "director": {"actual_target": "porter-director:0.0", "runtime": "codex"},
                "app": {"actual_target": recovery, "runtime": "codex"},
            },
        }
        tenant = _Tenant(live={"porter-director", "porter-app-r2"})

        stub = presentation_controller.runtime_assignment_config
        presentation_controller.runtime_assignment_config = lambda cfg, **_kwargs: (
            _REAL_RUNTIME_ASSIGNMENT_CONFIG(cfg, opener=lambda _url: _JsonResponse(payload))
        )
        try:
            result, captured, printed = _attach(config, "app", runner=tenant)
        finally:
            presentation_controller.runtime_assignment_config = stub

        assert result == 0, printed
        assert captured[0][-2:] == ["-t", "=porter-app-r2"], captured[0]
        # And the operator never had to see that name.
        assert "porter-app-r2" not in printed, printed


class _JsonResponse:
    def __init__(self, payload):
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, *args):
        return json.dumps(self._payload).encode("utf-8")


def test_crossing_accounts_goes_through_the_role_control_grant_and_locks_it() -> None:
    """A caller who is not the worker's account must not get a shell as it.

    The grant permits tmux as that account and nothing else, and the session's
    prefix and key table are taken away first -- otherwise prefix-c in the
    attached client is a shell in the worker's account, which is exactly the
    privileged parent this command exists to avoid.
    """
    with tempfile.TemporaryDirectory(prefix="attach-cross-account.") as tmp:
        config = _config(Path(tmp), run_as_user="porter-owner", role_accounts=True)
        tenant = _Tenant()

        _result, captured, _printed = _attach(config, "app", runner=tenant)

        argv = captured[0]
        assert argv[:3] == ["env", "TMUX=", "/usr/bin/sudo"], argv
        assert argv[3:7] == ["-n", "-u", "porter-app", "/usr/bin/tmux"], argv
        _assert_locked_attach(tenant, argv, worker="porter-app", account="porter-app")


def test_a_same_account_role_is_reached_directly_and_not_locked() -> None:
    """Nothing is taken away from a session the caller already owns outright."""
    with tempfile.TemporaryDirectory(prefix="attach-same-account.") as tmp:
        config = _config(Path(tmp))
        tenant = _Tenant()

        _result, captured, _printed = _attach(config, "app", runner=tenant)

        assert "/usr/bin/sudo" not in captured[0], captured[0]
        assert [call for call in tenant.calls if "set-option" in call] == [], tenant.calls


def _as_caller(name: str):
    """This process, as the account `name` (current_user_name), for the attach's own decision."""
    import contextlib
    from unittest import mock

    from scripts import presentation_display_session, team_launcher as launcher

    stack = contextlib.ExitStack()
    for module in {id(launcher): launcher, id(presentation_controller.team_launcher): presentation_controller.team_launcher,
                   id(presentation_display_session.team_launcher): presentation_display_session.team_launcher}.values():
        stack.enter_context(mock.patch.object(module, "current_user_name", lambda name=name: name))
    return stack


def test_a_shared_account_tenant_is_attached_as_its_owner_from_another_account() -> None:
    """SYRD-964 (rlg, 2026-12-02): every role of a shared-account tenant runs as its owner. Attached by root (under
    switchyard's sudo) or by another user, the attach reached tmux as that caller -- an empty server, "no sessions"
    -- though the status read had gone to the owner. It reaches the session as the owner now, through the same
    grant-shaped argv, and locks it first; the owner attaching its own tenant keeps the plain path, unlocked."""
    with tempfile.TemporaryDirectory(prefix="attach-shared-account.") as tmp:
        config = _config(Path(tmp), run_as_user="porter-owner")
        for caller in ("root", "eric"):
            tenant = _Tenant()
            with _as_caller(caller):
                _result, captured, _printed = _attach(config, "app", runner=tenant)
            argv = captured[0]
            assert argv[:7] == ["env", "TMUX=", "/usr/bin/sudo", "-n", "-u", "porter-owner", "/usr/bin/tmux"], (caller, argv)
            assert argv[7:9] == ["attach", "-f"], (caller, argv)
            _assert_locked_attach(tenant, argv, worker="porter-app", account="porter-owner")
        tenant = _Tenant()
        with _as_caller("porter-owner"):
            _result, captured, _printed = _attach(config, "app", runner=tenant)
        assert captured[0][:3] == ["env", "TMUX=", "tmux"] and "/usr/bin/sudo" not in captured[0], captured[0]
        assert captured[0][-2:] == ["-t", "=porter-app"], captured[0]
        assert [call for call in tenant.calls if "set-option" in call or "new-session" in call] == [], tenant.calls
        assert "detach with the tmux prefix (Ctrl-b by default), then d" in _printed, _printed
        # A display slot, which runs as the owner, is unchanged whoever runs the code that renders it.
        role = next(r for r in config.roles if r.role == "app")
        with _as_caller("root"):
            slot = presentation_controller.worker_attach_argv(config, role, observer=False)
        assert slot[:3] == ["env", "TMUX=", "tmux"], slot


def _assert_locked_attach(tenant, argv, *, worker: str, account: str) -> None:
    """SYRD-969: a crossing attach lands in a session of its own, grouped with the worker's, locked but for one
    detach binding, all made as the worker's account; the worker's own session is not touched."""
    from scripts import presentation_display_session as pds

    session = argv[-1].lstrip("=")
    assert session.startswith(f"{worker}-attach-") and argv[-2] == "-t", argv
    made = [call for call in tenant.calls if call[:3] == ["sudo", "-u", account] and call[4:5] == ["tmux"]]
    role = SimpleNamespace(tmux_session=worker)
    assert [call[4:] for call in made if call[5] in ("new-session", "set-option", "bind-key", "set-hook")] == \
        list(pds.locked_attach_commands(role, session)), made
    assert not [call for call in tenant.calls if f"={worker}:" in call], tenant.calls
    assert pds.locked_attach_commands(role, session)[0][-4:] == ["-t", f"={worker}", "-s", session]


def test_the_caller_is_the_effective_account_whatever_sudo_user_says() -> None:
    """SYRD-969 (Audit's MY_SUDOUSER): an owner running `sudo switchyard attach` is root, and is answered as root --
    the session reached as the owner, locked -- however SUDO_USER names the owner; read as SUDO_USER, it got plain
    tmux as root: "no sessions" again."""
    from unittest import mock

    with tempfile.TemporaryDirectory(prefix="attach-sudo-user.") as tmp:
        config = _config(Path(tmp), run_as_user="porter-owner")
        tenant = _Tenant()
        with mock.patch.dict(os.environ, {"SUDO_USER": "porter-owner", "USER": "porter-owner",
                                          "LOGNAME": "porter-owner"}), _as_caller("root"):
            _result, captured, printed = _attach(config, "app", runner=tenant)
        assert captured[0][:6] == ["env", "TMUX=", "/usr/bin/sudo", "-n", "-u", "porter-owner"], captured[0]
        assert "detach with Ctrl-b d" in printed, printed
        with mock.patch.dict(os.environ, {"SUDO_USER": "porter-owner"}), \
                mock.patch.object(team_launcher.os, "geteuid", lambda: 0):
            assert team_launcher.current_user_name() == "root", team_launcher.current_user_name()


def test_a_locked_attach_detaches_on_ctrl_b_d_and_nothing_else_runs() -> None:
    """SYRD-969, against a real tmux: the crossing attach's own session, its client on a real pty. Ctrl-b c opens no
    window (no shell as the worker's account); Ctrl-b d detaches, the command returns 0, and the session is gone; the
    worker session's options and the display slots' key table are as they were."""
    if shutil.which("tmux") is None:
        return
    with tempfile.TemporaryDirectory(prefix="attach-locked-tmux.") as tmp:
        root = Path(tmp)
        tmux_tmp = root / "tmux"
        tmux_tmp.mkdir(mode=0o700)
        config = _config(root, run_as_user="porter-owner")
        env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
        env["TMUX_TMPDIR"] = str(tmux_tmp)
        env["TERM"] = "xterm-256color"
        socket = private_tmux_socket(tmux_tmp)
        assert_private_tmux_socket(socket, tmux_tmp)

        def tmux(*args: str, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
            return subprocess.run(private_tmux_args(socket, list(args)), env=env, text=True, **kwargs)

        def local(argv: list[str]) -> list[str]:
            # This host cannot become porter-owner: the account hop is taken off, and the rest runs as built.
            argv = list(argv)
            if argv[:2] == ["sudo", "-u"]:
                argv = argv[4:] if argv[3:4] == ["-H"] else argv[3:]
            if argv[2:4] == ["/usr/bin/sudo", "-n"]:
                argv = argv[:2] + ["tmux"] + argv[7:]
            return argv

        def runner(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
            kwargs.pop("env", None)
            return subprocess.run(local(args), env=env, **kwargs)

        try:
            tmux("new-session", "-d", "-s", "porter-app", "-x", "80", "-y", "24", "sh", "-c", "exec sleep 600",
                 check=True)
            seen: dict = {}

            def attacher(argv: list[str]) -> int:
                master, slave = os.openpty()
                fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
                client = subprocess.Popen(local(argv), env=env, stdin=slave, stdout=slave, stderr=slave,
                                          start_new_session=True)
                os.close(slave)
                session = argv[-1].lstrip("=")
                deadline = time.time() + 20
                while time.time() < deadline and not seen.get("attached"):
                    listing = tmux("list-clients", "-F", "#{client_session}", stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL).stdout or ""
                    seen["attached"] = session in listing.split()
                    time.sleep(0.2)
                os.write(master, b"\x02c")
                time.sleep(0.8)
                seen["windows"] = tmux("list-windows", "-t", "=porter-app", "-F", "#I", stdout=subprocess.PIPE).stdout.split()
                os.write(master, b"\x02d")
                try:
                    return client.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    seen["still attached after Ctrl-b d"] = True
                    client.kill()
                    return client.wait(timeout=10) or 99
                finally:
                    os.close(master)

            with _as_caller("root"):
                try:
                    result = presentation_controller.attach_role_command(
                        config, role_name="app", runner=runner, attacher=attacher, print_func=lambda _line: None)
                except SystemExit as exc:  # a refusal, or an attach that failed: judged below, not a crash
                    result = str(exc)
            time.sleep(0.5)
            sessions = tmux("list-sessions", "-F", "#S", stdout=subprocess.PIPE).stdout.split()
            display_keys = tmux("list-keys", "-T", presentation_controller.DISPLAY_KEY_TABLE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL).stdout.strip()
            worker_table = tmux("show-options", "-v", "-t", "=porter-app:", "key-table", stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL).stdout.strip()
            assert seen.get("attached") and result == 0, (seen, result)
            assert seen["windows"] == ["0"], f"Ctrl-b c opened a window as the worker's account: {seen['windows']}"
            assert sessions == ["porter-app"], f"the attach's own session is gone on detach: {sessions}"
            assert display_keys == "" and worker_table == "", (display_keys, worker_table)
        finally:
            kill_private_tmux_server(socket, tmux_tmp, env)


def test_a_locked_attach_that_never_happens_removes_its_session() -> None:
    """SYRD-973: a crossing attach's own session goes whenever the attach does not happen -- an attach that exits
    nonzero (never attached, so its hook never armed), or a setup step after new-session that fails (made, but not
    secured: the server's prefix, no hook). Each removed as the worker's account; the setup failure refuses the attach
    with that step's reason."""
    with tempfile.TemporaryDirectory(prefix="attach-never.") as tmp:
        config = _config(Path(tmp), run_as_user="porter-owner")

        def made_then_killed(tenant) -> tuple[list[str], list[str]]:
            made = [c[4:] for c in tenant.calls if c[:3] == ["sudo", "-u", "porter-owner"] and c[5:6] == ["new-session"]]
            killed = [c[4:] for c in tenant.calls if c[:3] == ["sudo", "-u", "porter-owner"] and c[5:6] == ["kill-session"]]
            return made, killed

        tenant = _Tenant()
        with _as_caller("root"):
            try:
                _attach(config, "app", runner=tenant, exit_code=1)
            except SystemExit as exc:
                failed = str(exc)
            else:
                failed = ""
        made, killed = made_then_killed(tenant)
        session = made[0][made[0].index("-s") + 1] if made else ""
        assert "failed (exit 1)" in failed and session.startswith("porter-app-attach-"), (failed, made)
        assert killed == [["tmux", "kill-session", "-t", f"={session}"]], (made, killed)
        assert tenant.calls.index(next(c for c in tenant.calls if "kill-session" in c)) > \
            tenant.calls.index(next(c for c in tenant.calls if "new-session" in c)), tenant.calls

        tenant = _Tenant()
        tenant.fail = {"set-hook"}
        with _as_caller("root"):
            try:
                _result, captured, _printed = _attach(config, "app", runner=tenant)
            except SystemExit as exc:
                refused, captured = str(exc), None
            else:
                refused = ""
        made, killed = made_then_killed(tenant)
        session = made[0][made[0].index("-s") + 1] if made else ""
        assert captured is None and "could not secure porter role app before attaching, so it was not attached: " \
            "refused set-hook" in refused, (refused, captured)
        assert killed == [["tmux", "kill-session", "-t", f"={session}"]] and session, (made, killed)


def test_a_second_watcher_does_not_resize_what_the_first_one_shows() -> None:
    """A display slot already showing the role must keep its geometry (SYRD-27)."""
    with tempfile.TemporaryDirectory(prefix="attach-observer.") as tmp:
        config = _config(Path(tmp))

        alone = _Tenant()
        _r, captured_alone, _p = _attach(config, "app", runner=alone)

        watched = _Tenant()
        watched.clients["porter-app"] = ["/dev/pts/40"]
        _r, captured_watched, _p = _attach(config, "app", runner=watched)

        flags_alone = captured_alone[0][captured_alone[0].index("-f") + 1]
        flags_watched = captured_watched[0][captured_watched[0].index("-f") + 1]
        assert "ignore-size" not in flags_alone, flags_alone
        assert "ignore-size" in flags_watched, flags_watched


def test_the_listing_names_roles_and_nothing_internal() -> None:
    """Slot numbers, accounts and session names stay out of the operator's way."""
    with tempfile.TemporaryDirectory(prefix="attach-listing.") as tmp:
        config = _config(Path(tmp), run_as_user="porter-owner", role_accounts=True)
        tenant = _Tenant(live={"porter-director"})
        printed: list[str] = []

        result = presentation_controller.attach_role_command(
            config, role_name=None, runner=tenant, print_func=printed.append
        )
        output = "\n".join(printed)

        assert result == 0, output
        for role in ROLES:
            assert role in output, output
        assert "director" in output and "live" in output, output
        assert "app" in output and "missing" in output, output
        assert "slot" not in output.casefold(), output
        assert "porter-app" not in output, output
        assert "porter-director:0.0" not in output, output


def test_an_unknown_role_is_named_back_with_the_ones_that_exist() -> None:
    with tempfile.TemporaryDirectory(prefix="attach-unknown-role.") as tmp:
        config = _config(Path(tmp))
        tenant = _Tenant()

        try:
            _attach(config, "auditt", runner=tenant)
        except SystemExit as exc:
            message = str(exc)
        else:
            raise AssertionError("an unknown role attached")

        assert "auditt" in message, message
        assert "director" in message and "app" in message, message
        # Nothing was attached on the way to finding out.
        assert not [call for call in tenant.calls if "attach" in call], tenant.calls


def test_a_role_that_is_not_running_says_so_by_name() -> None:
    with tempfile.TemporaryDirectory(prefix="attach-not-running.") as tmp:
        config = _config(Path(tmp))
        tenant = _Tenant(live={"porter-director"})

        try:
            _attach(config, "app", runner=tenant)
        except SystemExit as exc:
            message = str(exc)
        else:
            raise AssertionError("a missing worker attached")

        assert "app" in message and "missing" in message, message
        assert "recover app" in message, message


def test_a_failed_attach_is_reported_as_a_failure() -> None:
    """tmux exiting nonzero is not a detach, and must not read as one."""
    with tempfile.TemporaryDirectory(prefix="attach-failed.") as tmp:
        config = _config(Path(tmp))
        tenant = _Tenant()

        try:
            _attach(config, "app", runner=tenant, exit_code=1)
        except SystemExit as exc:
            message = str(exc)
        else:
            raise AssertionError("a failed attach reported success")

        assert "app" in message and "exit 1" in message, message


def test_a_role_pointing_outside_the_project_is_refused() -> None:
    """Attaching by name must not become a way to reach another tenant."""
    with tempfile.TemporaryDirectory(prefix="attach-foreign.") as tmp:
        root = Path(tmp)
        config = _config(root)
        foreign = team_launcher.replace(
            config.roles[1], tmux_session="other-app", target="other-app:0.0"
        )
        config = team_launcher.replace(config, roles=[config.roles[0], foreign])
        tenant = _Tenant(live={"porter-director", "other-app"})

        try:
            _attach(config, "app", runner=tenant)
        except SystemExit as exc:
            message = str(exc)
        else:
            raise AssertionError("a foreign session attached")

        assert "app" in message and "other-app" in message, message
        assert not [call for call in tenant.calls if "attach" in call], tenant.calls


def test_attach_is_never_escalated() -> None:
    """Escalating it would put back the privileged parent it exists to remove."""
    assert "attach" in team_launcher.SWITCHYARD_COMMANDS
    assert "attach" in team_launcher.SWITCHYARD_UNPRIVILEGED_COMMANDS
    assert "attach" not in team_launcher.SWITCHYARD_PRIVILEGED_COMMANDS
    for argv in (["attach", PROJECT], ["attach", PROJECT, "app"]):
        assert team_launcher.switchyard_invocation_requires_root(argv) is False, argv


def test_a_real_terminal_attaches_to_a_real_worker_and_returns_on_detach() -> None:
    """The end of the ticket, against a real tmux rather than a description.

    A real worker session; a real client attached by the exact argv this
    command builds, unmodified -- an isolated `TMUX_TMPDIR` is what keeps it
    off this host's own server, so nothing about the argv has to be rewritten
    to make it testable. Detached from outside the way a human presses
    Ctrl-b d, and the command returns 0 with the worker still running.
    """
    if shutil.which("tmux") is None:
        return
    with tempfile.TemporaryDirectory(prefix="attach-real-tmux.") as tmp:
        root = Path(tmp)
        tmux_tmp = root / "tmux"
        tmux_tmp.mkdir(mode=0o700)
        config = _config(root)
        env = dict(os.environ)
        env.pop("TMUX", None)
        env.pop("TMUX_PANE", None)
        env["TMUX_TMPDIR"] = str(tmux_tmp)
        # A client started under TERM=dumb exits with "open terminal failed"
        # before it can be the client this case is about.
        env["TERM"] = "xterm-256color"

        # Named socket, not just a directory: `TMUX` beats `TMUX_TMPDIR`, and
        # this case stops a server when it is done (SYRD-219).
        socket = private_tmux_socket(tmux_tmp)
        assert_private_tmux_socket(socket, tmux_tmp)

        def tmux(*args: str, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
            return subprocess.run(
                private_tmux_args(socket, list(args)), env=env, text=True, **kwargs
            )

        def runner(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
            call_env = dict(env)
            call_env.update(kwargs.pop("env", None) or {})
            return subprocess.run(list(args), env=call_env, **kwargs)

        try:
            tmux("new-session", "-d", "-s", "porter-app", "-x", "80", "-y", "24",
                 "sh", "-c", "exec sleep 600", check=True)
            worker_pid = tmux("display-message", "-p", "-t", "=porter-app:0.0", "#{pane_pid}",
                              stdout=subprocess.PIPE).stdout.strip()
            assert worker_pid, "the worker never started"

            printed: list[str] = []
            attached: list[str] = []

            def attacher(argv: list[str]) -> int:
                # The built argv verbatim, on a pty of its own and with no shell
                # between: a shell here would be both unlike the command (which
                # runs the argv directly) and actively misleading -- zsh reads
                # the exact-target `=porter-app` as equals-expansion.
                master, slave = os.openpty()
                fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
                client = subprocess.Popen(
                    argv, env=env, stdin=slave, stdout=slave, stderr=slave,
                    start_new_session=True,
                )
                os.close(slave)
                deadline = time.time() + 20
                while time.time() < deadline and not attached:
                    listing = tmux("list-clients", "-t", "=porter-app", "-F", "#{client_tty}",
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                    attached.extend(
                        line.strip() for line in (listing.stdout or "").splitlines() if line.strip()
                    )
                    if not attached:
                        time.sleep(0.25)
                assert attached, "no client ever attached to the worker"
                tmux("detach-client", "-t", attached[0])
                try:
                    return client.wait(timeout=20)
                finally:
                    os.close(master)

            result = presentation_controller.attach_role_command(
                config, role_name="app", runner=runner, attacher=attacher, print_func=printed.append
            )
            output = "\n".join(printed)

            assert result == 0, output
            assert "detached from porter role app" in output, output
            # A detach is not a stop: the worker is the same process it was.
            still = tmux("display-message", "-p", "-t", "=porter-app:0.0", "#{pane_pid}",
                         stdout=subprocess.PIPE).stdout.strip()
            assert still == worker_pid, (still, worker_pid)
        finally:
            kill_private_tmux_server(socket, tmux_tmp, env)


def main() -> int:
    run_team_launcher_tests(globals(), first=())
    print("team_launcher_attach_by_role_test: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(fixture_processes.owned_main(main))  # SYRD-1270: nothing it starts outlives it
