#!/usr/bin/env python3
"""SYRD-1086, live: `set-role-runtime` run from the pane of the role it switches.

sapi's Director moved itself to another model from its own pane: the command ended that pane, died with it, and nobody
was left to start the Director again. Here a real tmux server runs a role's pane with the launcher's own pane command,
registered with the production board handler over a real AF_UNIX socket (`role_restart_registration_live_test`'s rig).
The pane's CLI is a stand-in that, told to, runs a tool command as Claude Code does -- in a session of its own, with a
pipe behind it -- and that command is the real switch, which starts its real successor from this tree. Nothing of the
switch, the successor or the launcher is stood in for; the provider sign-in check and the board's workflow storage are.

Each case runs in a process of its own, at the same time as the others: every one has its own tmux server and board.
`SYRD1086_TREE` names another tree whose scripts run instead, to see the same cases on an earlier commit.
"""

from __future__ import annotations

import json
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve()
TREE = Path(sys.argv[2] if sys.argv[1:2] == ["--driver"] else os.environ.get("SYRD1086_TREE") or HERE.parents[1])
sys.path[:0] = [str(TREE), str(HERE.parent)]

import role_restart_registration_live_test as rig  # noqa: E402
import fixture_processes  # noqa: E402

ROLE, PROJECT, CONVERSATION = "director", "p1086", "11111111-2222-4333-8444-555555555555"
OLD, NEW, BAD = "claude-opus-5-5", "claude-opus-5-6", "claude-sonnet-5-6"
#: A model the stand-in CLI comes up on, is registered on, and then exits on, inside the 5 seconds a start is watched.
LATE = "claude-haiku-5-5"
#: Longer than every bound the successor has on a way that ends in a running role.
BACK_SECONDS = 100.0
CHECKS = 0


def check(condition: object, detail: object) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


class Stand(rig.Live):
    """The rig, with a CLI that runs a tool command when told to, and a board that also holds a workflow."""

    def __init__(self) -> None:
        super().__init__()
        os.environ["TICKET_BOARD_PANE_STATE_DIR"] = str(self.panes)
        self.tool, self.said = self.tmp / "tool.sh", self.tmp / "tool.out"
        cli = (
            f"#!{sys.executable}\n"
            "import os, signal, subprocess, sys, time\n"
            "if sys.argv[1:2] == ['--version']:\n    print('2.1.357 (Claude Code)'); sys.exit(0)\n"
            f"if {BAD!r} in sys.argv:\n    time.sleep(1); sys.exit(1)\n"
            "running = []\n"
            "def tool(*_):\n"
            f"    running.append(subprocess.Popen(['/bin/sh', {str(self.tool)!r}], start_new_session=True))\n"
            # Claude Code kills the tool commands still running as it shuts down: the report's exit code 137.
            "def leave(*_):\n"
            "    for command in running:\n"
            "        try:\n            os.killpg(command.pid, signal.SIGKILL)\n"
            "        except ProcessLookupError:\n            pass\n"
            "    os._exit(0)\n"
            "signal.signal(signal.SIGHUP, leave)\n"
            "signal.signal(signal.SIGUSR1, tool)\n"
            f"open({str(self.tmp)!r} + '/up-' + str(os.getpid()), 'w').close()\n"
            f"if {LATE!r} in sys.argv:\n    time.sleep(4); sys.exit(1)\n"
            "while True:\n    time.sleep(0.2)\n")
        for name in ("claude", "codex"):
            (self.bindir / name).write_text(cli)
            (self.bindir / name).chmod(0o755)
        self.document = {"schema": "switchyard.workflow.v1", "project": PROJECT, "roles": [
            {"name": ROLE, "active": True, "runtime": "claude", "target": f"{PROJECT}-{ROLE}:0.0"}]}
        self.revision = 7
        self.board.store.runtime_targets = self.targets
        self.board.store.project = PROJECT
        stand = self

        class Http(BaseHTTPRequestHandler):
            def log_message(self, *_args) -> None: ...

            def answer(self, body: object, status: int = 200) -> None:
                raw = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/api/workflow":
                    return self.answer({"document": stand.document, "revision": stand.revision})
                rows = stand.targets()
                if self.path == "/api/runtime-assignments":
                    return self.answer({"project": PROJECT, "authority_mode": "process", "assignments": rows})
                row = rows.get(self.path.rsplit("/", 1)[-1])
                return self.answer({"assignment": row} if row else {}, 200 if row else 404)

            def do_POST(self) -> None:  # noqa: N802 - the switch's workflow write, from the driver below
                asked = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if not asked["dry_run"]:
                    if asked["expected_revision"] != stand.revision:
                        return self.answer({"error": "revision moved"}, 409)
                    stand.document, stand.revision = asked["document"], stand.revision + 1
                return self.answer({"revision": stand.revision})

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Http)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def targets(self) -> dict:
        """The board's current rows: a live process, on the runtime the workflow declares (`app.runtime_targets`)."""
        from scripts.ticket_board.peer_identity import read_process

        row = self.board.store.assignment
        if not row or row["runtime"] != self.document["roles"][0]["runtime"]:
            return {}
        process = read_process(row["process_pid"])
        live = process is not None and process.start_time == row["process_start_time"]
        return {row["role"]: {**row, "actual_target": row.get("target")}} if live else {}

    def config(self):
        from scripts import team_launcher as launcher

        path = self.tmp / f"{PROJECT}.json"
        if not path.exists():
            (self.tmp / ROLE).mkdir()
            path.write_text(json.dumps({
                "project": PROJECT, "board_url": f"http://127.0.0.1:{self.http.server_port}/",
                "board_socket": str(self.board_socket), "role_state_isolation": True,
                "session_dir": str(self.tmp / "sessions"), "desktop_access": {"mode": "headless"},
                "roles": [{"role": ROLE, "detached": True, "workdir": str(self.tmp / ROLE), "model": OLD,
                           "effort": "high", "cli": ["claude"], "live_commands": ["claude"],
                           "resume_mode": "flag", "resume_flag": "--resume",
                           "env": {"TICKET_BOARD_DIRECTORCTL": str(TREE / "scripts" / "directorctl"),
                                   "TICKET_BOARD_PROJECT": PROJECT}}]}))
        return launcher.load_project_config(PROJECT, path), path

    def journal(self) -> Path:
        from scripts import role_runtime

        config, path = self.config()
        return role_runtime.journal_path_for(config, config_path=path, role_name=ROLE)

    def outcome(self) -> dict:
        from scripts import role_self_restart

        config, _path = self.config()
        try:
            return json.loads(role_self_restart.outcome_path(config, config.roles[0]).read_text())
        except OSError:
            return {}

    def switch_from_the_pane(self, *words: str):
        """Start the role on its conversation, then have its own CLI run the switch; the pane's process before it."""
        config, path = self.config()
        self.record_conversation(config, CONVERSATION)
        from scripts import team_launcher as launcher

        record = launcher.role_session_dir(config, config.roles[0]) / launcher.session_file_name(config.roles[0].target)
        record.write_text(json.dumps({**json.loads(record.read_text()), "source": "claude.SessionStart"}))
        workdir = config.roles[0].workdir  # where Claude Code keeps the transcript, by the launcher's own rule
        transcript = launcher._claude_project_dir_for_workdir(workdir, home=Path.home()) / f"{CONVERSATION}.jsonl"
        transcript.parent.mkdir(parents=True, exist_ok=True)
        transcript.write_text(json.dumps({"type": "user", "sessionId": CONVERSATION, "cwd": str(workdir)}) + "\n")
        before = self.start(config)
        self.turn()
        driver = [sys.executable, "-B", str(HERE), "--driver", str(TREE), str(path), *words]
        self.tool.write_text(f"{shlex.join(driver)} 2>&1 | tail -n 12 > {shlex.quote(str(self.said))}\n")
        rig.wait_for(lambda: (self.tmp / f"up-{before.pid}").exists())
        os.kill(before.pid, signal.SIGUSR1)
        return before

    def turn(self) -> None:
        """The CLI is in the turn that runs the command, as its hooks record it."""
        from scripts.ticket_board.notify_listener import PaneHookStateStore

        PaneHookStateStore(self.panes).write(f"{PROJECT}-{ROLE}:0.0", "busy", source="claude.UserPromptSubmit")

    def back(self, before) -> list[str]:
        """The command line of the role's registered pane once another process holds it for good; [] when none comes."""
        def settled() -> bool:
            state = self.outcome().get("state")
            return state in ("complete", "stopped", "failed", "refused", "aborted")

        rig.wait_for(settled, BACK_SECONDS)
        row = self.targets().get(ROLE) or {}
        if not row or row["process_pid"] == before.pid:
            return []
        return (Path("/proc") / str(row["process_pid"]) / "cmdline").read_bytes().decode().split("\0")

    def words(self) -> str:
        try:
            return self.said.read_text()
        except OSError:
            return ""


def _value(argv: list[str], flag: str) -> str:
    return argv[argv.index(flag) + 1] if flag in argv else ""


def case_a_new_model_from_its_own_pane(live: Stand) -> None:
    before = live.switch_from_the_pane("claude", NEW)
    argv = live.back(before)
    what = f"{argv[-8:]} outcome {live.outcome()} journal {live.journal().exists()} said {live.words()!r}"
    check(argv, f"the role comes back after switching itself: {what}")
    check(_value(argv, "--model") == NEW and _value(argv, "--resume") == CONVERSATION,
          f"on the new model, in the conversation it was in: {what}")
    check(live.outcome().get("state") == "complete" and not live.journal().exists(),
          f"the successor finished the switch, and its journal is gone: {what}")
    config, _path = live.config()
    check(config.roles[0].model == NEW, "and the configuration names the new model")


def case_a_model_it_does_not_come_up_on(live: Stand) -> None:
    before = live.switch_from_the_pane("claude", BAD)
    argv = live.back(before)
    config, _path = live.config()
    what = f"{argv[-8:]} outcome {live.outcome()} said {live.words()!r}"
    check(argv and _value(argv, "--model") == OLD and _value(argv, "--resume") == CONVERSATION,
          f"a model its CLI exits on is put back, and the role returns as it was: {what}")
    check(config.roles[0].model == OLD and live.outcome().get("switch_undone") and not live.journal().exists(),
          f"the configuration too, and the record says why: {what}")


def case_a_model_it_exits_on_once_registered(live: Stand) -> None:
    before = live.switch_from_the_pane("claude", LATE)
    argv = live.back(before)
    outcome = live.outcome()
    what = f"{argv[-8:]} outcome {outcome} said {live.words()!r}"
    check(argv and _value(argv, "--model") == OLD and _value(argv, "--resume") == CONVERSATION
          and outcome.get("switch_undone") and not live.journal().exists(),
          f"a start that registers and then ends is no start: the switch is put back: {what}")


def case_another_runtime_from_its_own_pane(live: Stand) -> None:
    before = live.switch_from_the_pane("codex", "gpt-6-luna")
    argv = live.back(before)
    what = f"{argv[:6]} outcome {live.outcome()} said {live.words()!r}"
    check(any(Path(word).name == "codex" for word in argv[:3]), f"the role comes back on the other runtime: {what}")
    check(live.document["roles"][0]["runtime"] == "codex" and live.outcome().get("state") == "complete"
          and not live.journal().exists(), f"which the board declares, and the switch is finished: {what}")
    from scripts import runtime_return_records
    from scripts import team_launcher as launcher

    config, _path = live.config()
    role = config.roles[0]
    kept = runtime_return_records.kept_path(role, launcher.role_session_dir(config, role), "claude")
    check(kept.is_file() and json.loads(kept.read_text())["session_id"] == CONVERSATION, "its Claude conversation is kept for its return")


def case_another_runtime_that_does_not_start(live: Stand) -> None:
    before = live.switch_from_the_pane("codex", BAD)
    argv = live.back(before)
    outcome = live.outcome()
    what = f"{argv[:6]} outcome {outcome} said {live.words()!r}"
    check(argv == [] and outcome.get("state") == "stopped" and outcome.get("recover") == f"switchyard recover-display {PROJECT}",
          f"a runtime that does not start cannot be put back from outside the pane: stopped, with what starts it: {what}")
    journal = json.loads(live.journal().read_text())
    check("worker_stopped" in journal["steps_applied"] and outcome["recover"] in journal["recovery"],
          f"and the journal is kept for the start that finishes it: {journal['steps_applied']} {journal['recovery']}")
    # The cause mended, the project's start: the launcher's own start of what is down, between the two halves of ours.
    (live.bindir / "codex").write_text((live.bindir / "codex").read_text().replace(repr(BAD), "'mended'"))
    from scripts import interrupted_switch
    from scripts import team_launcher as launcher

    config, path = live.config()
    config, pending = interrupted_switch.before_launch(config, config_path=path)
    role = config.roles[0]
    started = launcher.ensure_visible_role_session_for_viewer(
        role, mode="attach-or-start", session_dir=launcher.role_session_dir(config, role), pane_state_dir=live.panes,
        bin_user="", runner=subprocess.run)
    interrupted_switch.after_launch(config, pending, config_path=path)
    check(started == 0 and live.targets().get(ROLE, {}).get("runtime") == "codex" and not live.journal().exists(),
          f"a start finishes it: the role runs, registered as the board declares it, and the journal is gone: exit {started}")


def driver(tree: str, config_path: str, runtime: str, model: str) -> int:
    """The tool command: the real switch, in the pane, as `switchyard set-role-runtime` calls it."""
    from urllib import request

    from scripts import role_runtime
    from scripts import team_launcher as launcher

    config = launcher.load_project_config(PROJECT, Path(config_path))

    class Client:
        def configure_workflow(self, document, *, expected_revision, dry_run=False):
            body = json.dumps({"document": document, "expected_revision": expected_revision, "dry_run": dry_run})
            with request.urlopen(request.Request(f"{config.board_url.rstrip('/')}/apply", data=body.encode())) as answer:
                return json.load(answer)

    role_runtime._readiness_blockers = lambda *_a, **_k: ()  # signed in, as the reporting Director was
    # A tree before SYRD-1086 calls the turn running this command busy; its Director passed --force, as it offered.
    forced = {"force": True, "reason": "live test"} if not (Path(tree) / "scripts/role_runtime_own_pane.py").exists() else {}
    result = role_runtime.switch_role_runtime(config, config_path=Path(config_path), role_name=ROLE, runtime=runtime,
                                              model=model, client=Client(), **forced)
    print(result.describe())
    return 0


def main() -> int:
    if sys.argv[1:2] == ["--driver"]:
        return driver(*sys.argv[2:])
    cases = {name: case for name, case in globals().items() if name.startswith("case_")}
    if sys.argv[1:2] == ["--case"]:
        live = Stand()
        try:
            cases[sys.argv[2]](live)
        finally:
            live.reset()
            live.board.close()
        print(f"{CHECKS} checks")
        return 0
    named = [name for name in sys.argv[1:] if name in cases] or list(cases)
    with tempfile.TemporaryDirectory(prefix="s1086.") as tmp:
        running = {}
        for name in named:
            out = open(Path(tmp) / name, "w+")
            running[name] = (subprocess.Popen([sys.executable, "-B", str(HERE), "--case", name], stdout=out,
                                              stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL), out)
        failed = []
        total = 0
        for name, (process, out) in running.items():
            process.wait()
            out.seek(0)
            text = out.read().strip()
            if process.returncode:
                failed.append(f"{name}:\n{text}")
            else:
                total += int(text.splitlines()[-1].split()[0])
    if failed:
        print("\n\n".join(failed))
        print(f"FAILED CHECK: {len(failed)} of {len(named)} cases")
        return 1
    print(f"set_role_runtime_own_pane_live_test: {total} checks ok")
    return 0


if __name__ == "__main__":
    # A case or its driver is inside the parent's run; only the parent starts one of its own (SYRD-1270).
    inside = sys.argv[1:2] in (["--case"], ["--driver"])
    raise SystemExit(main() if inside else fixture_processes.owned_main(main))
