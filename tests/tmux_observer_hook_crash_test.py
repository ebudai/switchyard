#!/usr/bin/env python3
"""SYRD-1334: the viewer's observer hook must not crash tmux on a lost client.

In tmux 3.8a and 3.8b, `run-shell -b` sets `cdata->item = NULL` while holding a
reference on the invoking client. If that client drops unexpectedly
(`server_client_lost`, e.g. SIGKILL or closed pty) and its session is destroyed
before the `-b` job finishes, any output, non-zero exit, or signal reaches
`cmd_run_shell_print`, which dereferences `cdata->client->session->curw->window`
on a NULL `curw` and kills the entire tmux server with SIGSEGV.

This test runs a private `tmux -D -S <sock>` server and installs the exact hook
built by `tmux_viewer.tmux_viewer_observer_hook_args` (pointing its helper at a
fixture script that prints to stderr and exits non-zero after the client is
killed and its session destroyed). Without the SYRD-1334 fix (`run-shell`
backgrounded in `/bin/sh` instead of `run-shell -b`), this crashes the server
with SIGSEGV on tmux 3.8a/3.8b.
"""

from __future__ import annotations

import os
import pty
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(ROOT / "tests"))

import fixture_processes
import tmux_socket_cleanup  # noqa: F401 - isolates the user D-Bus on import
from scripts import tmux_viewer

CHECKS = 0


def check(condition: bool, detail: str) -> None:
    global CHECKS
    assert condition, detail
    CHECKS += 1


def _clean_env() -> dict[str, str]:
    env = dict(os.environ)
    env.pop("TMUX", None)
    env.pop("TMUX_PANE", None)
    if not env.get("TERM") or env["TERM"] == "dumb":
        env["TERM"] = "xterm-256color"
    return env


def _wait_for(predicate, *, timeout: float = 5.0, interval: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


def test_observer_hook_avoids_run_shell_background_flag() -> None:
    args = tmux_viewer.tmux_viewer_observer_hook_args("v1334", "client-attached", index=7)
    check(
        args[:4] == ["tmux", "set-hook", "-g", "client-attached[7]"],
        f"expected global indexed client-attached hook: {args!r}",
    )
    command = args[4]
    check(
        command.startswith("run-shell ") and not command.startswith("run-shell -b "),
        f"observer hook must not use `run-shell -b` (SYRD-1334): {command!r}",
    )
    check(
        "switchyard-viewer-layout" in command and "--observers" in command and "#{socket_path}" in command,
        f"observer hook must still invoke switchyard-viewer-layout --observers with socket_path: {command!r}",
    )


def test_observer_hook_survives_lost_client_and_destroyed_session() -> None:
    if shutil.which("tmux") is None:
        return

    env = _clean_env()
    with tempfile.TemporaryDirectory(prefix="syrd1334-hook-") as td:
        tmp = Path(td)
        sock = tmp / "tmux.sock"
        started_marker = tmp / "started.txt"
        go_marker = tmp / "go"
        done_marker = tmp / "done.txt"
        helper_script = tmp / "observer_helper.py"
        helper_script.write_text(
            "import sys, time\n"
            "from pathlib import Path\n"
            f"started = Path({str(started_marker)!r})\n"
            f"go = Path({str(go_marker)!r})\n"
            f"done = Path({str(done_marker)!r})\n"
            "started.write_text(' '.join(sys.argv[1:]), encoding='utf-8')\n"
            "deadline = time.monotonic() + 5.0\n"
            "while not go.exists() and time.monotonic() < deadline:\n"
            "    time.sleep(0.02)\n"
            "done.write_text('exiting', encoding='utf-8')\n"
            "print('observer hook diagnostic output', file=sys.stderr, flush=True)\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )

        server = subprocess.Popen(
            ["tmux", "-D", "-f", "/dev/null", "-S", str(sock)],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        client: subprocess.Popen[bytes] | None = None
        master_fd: int | None = None
        saved_helper_path = tmux_viewer.viewer_layout_helper_path
        try:
            def run_tmux(*extra: str) -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    ["tmux", "-S", str(sock), *extra],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )

            ready = _wait_for(lambda: sock.exists() and run_tmux("start-server").returncode == 0)
            check(ready, f"private tmux server did not become ready (rc={server.poll()})")

            check(run_tmux("new-session", "-d", "-s", "keep", "sleep 30").returncode == 0, "create keep session")
            check(run_tmux("new-session", "-d", "-s", "s1", "sleep 30").returncode == 0, "create s1 session")

            # Install the exact hook built by tmux_viewer.tmux_viewer_observer_hook_args,
            # substituting only the helper path so the hook runs our deterministic fixture.
            tmux_viewer.viewer_layout_helper_path = lambda: helper_script
            hook_args = tmux_viewer.tmux_viewer_observer_hook_args("s1", "client-attached", index=0)
            check(hook_args[0] == "tmux", f"unexpected hook argv: {hook_args!r}")
            installed = run_tmux(*hook_args[1:])
            check(installed.returncode == 0, f"failed to install observer hook: {installed.stderr!r}")

            # Attach a real client over a pty so client-attached fires.
            master_fd, slave_fd = pty.openpty()
            try:
                client = subprocess.Popen(
                    ["tmux", "-S", str(sock), "attach-session", "-t", "=s1"],
                    env=env,
                    stdin=slave_fd,
                    stdout=slave_fd,
                    stderr=slave_fd,
                    start_new_session=True,
                    close_fds=True,
                )
            finally:
                os.close(slave_fd)

            check(
                _wait_for(started_marker.exists, timeout=5.0),
                f"observer hook helper did not start (server rc={server.poll()})",
            )
            recorded_args = started_marker.read_text(encoding="utf-8")
            check(
                str(sock) in recorded_args and "--observers" in recorded_args,
                f"hook helper did not receive expanded socket_path and --observers: {recorded_args!r}",
            )

            # Confirm another hook on the server runs immediately while the observer helper
            # is still waiting: a blocking foreground `run-shell` (without `&` or without
            # closing the job's stdout/stderr) holds up every other hook on the server,
            # including display-slot recovery hooks.
            check(
                run_tmux("set-hook", "-g", "window-renamed", "set-option -g @syrd1334_other_hook yes").returncode == 0,
                "install second hook on server",
            )
            check(
                run_tmux("rename-window", "-t", "=keep:0", "renamed").returncode == 0,
                "trigger second hook while observer helper waits",
            )
            check(
                _wait_for(
                    lambda: run_tmux("show-options", "-gqv", "@syrd1334_other_hook").stdout.strip() == "yes",
                    timeout=1.5,
                )
                and not done_marker.exists(),
                "another hook on the server was blocked while the observer helper ran",
            )

            # Kill the client unexpectedly (server_client_lost), then destroy its session.
            client.send_signal(signal.SIGKILL)
            client.wait(timeout=5)
            client = None
            os.close(master_fd)
            master_fd = None

            check(
                _wait_for(lambda: run_tmux("list-clients").stdout.strip() == "", timeout=5.0),
                "killed client did not disappear from list-clients",
            )
            killed = run_tmux("kill-session", "-t", "=s1")
            check(killed.returncode == 0, f"failed to kill s1: {killed.stderr!r}")

            # Release the helper to print to stderr and exit 1.
            go_marker.write_text("go\n", encoding="utf-8")
            check(_wait_for(done_marker.exists, timeout=5.0), "observer helper did not finish")
            time.sleep(0.2)

            check(
                server.poll() is None,
                f"tmux server crashed after lost client + killed session + hook exit (rc={server.poll()})",
            )
            sessions = run_tmux("list-sessions", "-F", "#{session_name}")
            check(
                sessions.returncode == 0 and "keep" in sessions.stdout.splitlines(),
                f"keep session did not survive (rc={sessions.returncode}, out={sessions.stdout!r})",
            )
        finally:
            tmux_viewer.viewer_layout_helper_path = saved_helper_path
            if client is not None and client.poll() is None:
                client.kill()
                client.wait(timeout=5)
            if master_fd is not None:
                try:
                    os.close(master_fd)
                except OSError:
                    pass
            if server.poll() is None:
                subprocess.run(
                    ["tmux", "-S", str(sock), "kill-server"],
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                    check=False,
                )
                try:
                    server.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait(timeout=5)


def main() -> int:
    test_observer_hook_avoids_run_shell_background_flag()
    test_observer_hook_survives_lost_client_and_destroyed_session()
    print(f"tmux_observer_hook_crash_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(fixture_processes.owned_main(main))
