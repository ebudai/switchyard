#!/usr/bin/env python3
"""SYRD-1106: `codex exec` gets `--effort` where that Codex has it; the interactive one refuses that flag.

codex-cli 0.180.0 calls `-c model_reasoning_effort=...` deprecated and gives
`exec` an `--effort` flag. The interactive `codex` and `codex resume`, which
role panes run, refuse that flag; a pane picks its own form (SYRD-1147,
`codex_pane_effort_test.py`), and what is run here is the `-c` one. The one `codex exec` with an effort is the
model check, which asks the installed Codex's `exec --help` which form to use.

The real-Codex check runs in its own network and process namespace against a
stand-in for the model service on loopback, and reads the effort from the
request Codex sends. Nothing leaves this machine and no account is used.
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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "scripts"), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import live_boundary  # noqa: E402

live_boundary.isolate()  # SYRD-627: no live home, pane store or runtime directory, here or in a child

from tmux_bus_isolation import isolate_tmux_bus  # noqa: E402

isolate_tmux_bus()  # SYRD-55: this suite's tmux panes must not reach the user's systemd bus

import team_launcher as tl  # noqa: E402
from scripts import model_validation, role_command  # noqa: E402

CHECKS = 0
INSIDE = "--inside-namespace"


def check(condition: bool, detail: str) -> None:
    global CHECKS
    assert condition, detail
    CHECKS += 1


def load_role(root: Path, program: str, *, effort: str, name: str = "ops", **fields):
    role = {"role": name, "cli": [program], "slot": 0, "workdir": str(root / name), "model": "gpt-6-sol",
            "effort": effort, **fields}
    path = root / f"{name}-{effort or 'none'}.json"
    path.write_text(json.dumps({"project": "porter", "board_url": "http://127.0.0.1:1/", "roles": [role]}),
                    encoding="utf-8")
    return tl.load_project_config("porter", path).roles[0]


# --- stand-ins -------------------------------------------------------------------------------------

STAND_IN = """#!/bin/sh
printf '%s\\n' "$*" >> {log}
if [ "$1 $2" = "exec --help" ]; then
  printf '%s\\n' 'Options:' '  -c, --config <key=value>' '          Use --model and --effort to update those defaults' {effort_line}
  exit {help_status}
fi
case " $* " in *" --effort "*) [ {knows} = yes ] || {{ echo "error: unexpected argument '--effort' found" >&2; exit 2; }};; esac
cat {token_file}
echo model-ok
"""


def stand_in(root: Path, *, knows_effort: bool, help_status: int = 0, name: str = "codex") -> tuple[Path, Path]:
    """A program named `codex` that lists and takes `--effort`, or does neither."""
    home = root / ("new" if knows_effort else "old") / str(help_status)
    home.mkdir(parents=True)
    program, log = home / name, home / "argv.log"
    program.write_text(STAND_IN.format(
        log=shlex.quote(str(log)), help_status=help_status, knows="yes" if knows_effort else "no",
        token_file=model_validation.MODEL_PROBE_FILENAME,
        effort_line=shlex.quote("      --effort <LEVEL>" if knows_effort else "      --color <WHEN>")))
    program.chmod(0o755)
    return program, log


def run_check(roles: list, home: Path, runner=subprocess.run) -> list:
    return model_validation.validate_role_models(
        roles, owner_user=tl.current_user_name(), owner_home=home, runner=runner, print_func=lambda line: None)


def asked(log: Path) -> tuple[list[str], list[str]]:
    lines = log.read_text(encoding="utf-8").splitlines()
    helps = [line for line in lines if line.startswith("exec --help")]
    return helps, [line for line in lines if line not in helps]


def test_the_model_check_uses_the_form_that_codex_takes() -> None:
    for knows, status, expected, absent in (
        (True, 0, "--effort high", "model_reasoning_effort"),
        (False, 0, '-c model_reasoning_effort="high"', "--effort"),
        (True, 1, '-c model_reasoning_effort="high"', "--effort"),  # its help cannot be read
    ):
        with tempfile.TemporaryDirectory(prefix="syrd1106.") as raw:
            root = Path(raw)
            program, log = stand_in(root, knows_effort=knows, help_status=status)
            roles = [load_role(root, str(program), effort="high"),
                     load_role(root, str(program), effort="low", name="app")]
            failures = run_check(roles, root)
            helps, probes = asked(log)
            check(failures == [], f"knows={knows} status={status}: the check passes: {failures}")
            check(len(helps) == 1, f"one program is asked for its help once: {helps}")
            check(len(probes) == 2, f"and each role once: {probes}")
            check(expected in probes[0] and absent not in probes[0], f"knows={knows} status={status}: {probes[0]}")
            check(expected.replace("high", "low") in probes[1], f"each role its own level: {probes[1]}")


def test_each_configured_codex_is_asked_for_itself() -> None:
    with tempfile.TemporaryDirectory(prefix="syrd1106-two.") as raw:
        root = Path(raw)
        new, new_log = stand_in(root, knows_effort=True)
        old, old_log = stand_in(root, knows_effort=False)
        roles = [load_role(root, str(new), effort="high"), load_role(root, str(old), effort="high", name="app")]
        check(run_check(roles, root) == [], "the check passes for both")
        for log, expected, absent in ((new_log, "--effort high", "model_reasoning_effort"),
                                      (old_log, '-c model_reasoning_effort="high"', "--effort")):
            helps, probes = asked(log)
            check(len(helps) == 1 and len(probes) == 1, f"its own help, its own question: {helps} {probes}")
            check(expected in probes[0] and absent not in probes[0], f"and the form it takes itself: {probes[0]}")


def watched_check(role, home: Path, *, owner: str, help_answers: bool = True) -> list[tuple]:
    """Run the model check with a runner that runs nothing; return what was said and run, in order."""
    events: list[tuple] = []

    def runner(args, **kwargs):
        events.append(("run", list(args), kwargs.get("timeout")))
        if "--help" in args:
            if not help_answers:
                raise subprocess.TimeoutExpired(args, kwargs["timeout"])
            return subprocess.CompletedProcess(args, 0, stdout="      --effort <LEVEL>\n", stderr="")
        token = (Path(kwargs["cwd"]) / model_validation.MODEL_PROBE_FILENAME).read_text(encoding="utf-8")
        return subprocess.CompletedProcess(args, 0, stdout=f"{token}model-ok\n", stderr="")

    failures = model_validation.validate_role_models(
        [role], owner_user=owner, owner_home=home, runner=runner,
        print_func=lambda line: events.append(("say", line)))
    check(failures == [], f"the check passes: {failures}")
    return events


def test_the_operator_is_told_before_codex_is_run() -> None:
    """SYRD-245: nothing the check runs may hang behind a silent screen."""
    with tempfile.TemporaryDirectory(prefix="syrd1106-said.") as raw:
        root = Path(raw)
        role = load_role(root, "codex", effort="high")
        for answers, form in ((True, "--effort"), (False, "-c")):
            events = watched_check(role, root, owner=tl.current_user_name(), help_answers=answers)
            check([event[0] for event in events] == ["say", "run", "run"], f"said first: {events}")
            _, helped, probe = events
            check("--help" in helped[1] and helped[2] == model_validation.CODEX_HELP_TIMEOUT_SECONDS
                  < tl.OWNER_CLI_PROBE_TIMEOUT_SECONDS, f"the help has a short wait of its own: {helped}")
            check(probe[2] == tl.OWNER_CLI_PROBE_TIMEOUT_SECONDS, f"the question keeps its wait: {probe}")
            check(form in probe[1], f"help answered={answers}: {probe[1]}")


def test_the_help_is_read_as_the_tenant_owner() -> None:
    with tempfile.TemporaryDirectory(prefix="syrd1106-owner.") as raw:
        root = Path(raw)
        owner = "somebody-else"
        check(owner != tl.current_user_name(), "an owner who is not the caller")
        events = watched_check(load_role(root, "codex", effort="high"), root / "owner-home", owner=owner)
        runs = [event[1] for event in events if event[0] == "run"]
        check(len(runs) == 2 and "--help" in runs[0], f"the help, then the question: {runs}")
        for args in runs:
            check(args[:4] == ["sudo", "-u", owner, "env"] and f"HOME={root / 'owner-home'}" in args,
                  f"run as the owner, in the owner's home: {args}")


def test_a_role_with_no_effort_asks_nothing() -> None:
    with tempfile.TemporaryDirectory(prefix="syrd1106-none.") as raw:
        root = Path(raw)
        program, log = stand_in(root, knows_effort=True)
        check(run_check([load_role(root, str(program), effort="")], root) == [], "the check passes")
        helps, probes = asked(log)
        check(helps == [], f"nothing to decide, so no help is read: {helps}")
        check(len(probes) == 1 and "effort" not in probes[0], f"and no effort is sent: {probes}")
        silent = load_role(root, str(program), effort="")
        check(role_command.codex_exec_effort_args(silent, "      --effort <LEVEL>\n") == [], "whatever the help says")
        log.unlink()
        check(run_check([load_role(root, str(program), effort="high", model="")], root) == [], "no model to check")
        check(not log.exists(), "so nothing of that Codex is run, its help included")


def test_only_a_codex_is_asked_for_exec_help() -> None:
    with tempfile.TemporaryDirectory(prefix="syrd1106-claude.") as raw:
        root = Path(raw)
        program, log = stand_in(root, knows_effort=True, name="claude")
        check(run_check([load_role(root, str(program), effort="high")], root) == [], "the check passes")
        helps, probes = asked(log)
        check(helps == [] and len(probes) == 1 and "--effort high" in probes[0], f"claude's own flag: {helps} {probes}")


def test_the_launcher_writes_the_config_form_for_a_pane() -> None:
    with tempfile.TemporaryDirectory(prefix="syrd1106-pane.") as raw:
        root = Path(raw)
        command = tl.cli_command_for_role(load_role(root, "codex", effort="high"), session_dir=root / "s")
        check(command[-2:] == ["-c", 'model_reasoning_effort="high"'] and "--effort" not in command, str(command))


# --- the installed Codex ---------------------------------------------------------------------------

NAMESPACE = ["unshare", "--user", "--map-root-user", "--net", "--pid", "--fork", "--kill-child", "--mount-proc"]


def test_the_installed_codex_sends_the_configured_effort() -> None:
    missing = [name for name in ("codex", "tmux", "ip", "unshare") if shutil.which(name) is None]
    if missing:
        print(f"codex_exec_effort_flag_test: {', '.join(missing)} not installed here; real-Codex check NOT run")
        return
    with tempfile.TemporaryDirectory(prefix="s1106.") as raw:
        done = subprocess.run([*NAMESPACE, sys.executable, str(Path(__file__).resolve()), INSIDE, raw],
                              capture_output=True, text=True, timeout=240)
        check(done.returncode == 0, f"the check in the namespace:\n{done.stdout[-3000:]}\n{done.stderr[-3000:]}")
        print(done.stdout.strip())
        global CHECKS
        CHECKS += int(done.stdout.split("inside: ")[1].split()[0])


class ModelService(BaseHTTPRequestHandler):
    """Enough of the Responses API to end a turn; every request body is kept."""

    requests: list = []

    def log_message(self, *args) -> None:
        pass

    def do_GET(self) -> None:
        self.send_response(404)
        self.end_headers()

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers.get("content-length") or 0))
        if self.path.endswith("/responses"):
            self.requests.append(json.loads(body))
        number = len(self.requests)
        item = {"type": "message", "role": "assistant", "id": f"msg_{number}",
                "content": [{"type": "output_text", "text": "model-ok"}]}
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        for kind, payload in (
            ("response.created", {"response": {"id": f"r{number}"}}),
            ("response.output_item.done", {"item": item}),
            ("response.completed", {"response": {"id": f"r{number}", "usage": {
                "input_tokens": 1, "output_tokens": 1, "total_tokens": 2}}}),
        ):
            self.wfile.write(f"event: {kind}\ndata: {json.dumps({'type': kind, **payload})}\n\n".encode())


def efforts_since(start: int) -> set:
    return {(body.get("reasoning") or {}).get("effort") for body in ModelService.requests[start:]}


def inside(root: Path) -> None:
    subprocess.run(["ip", "link", "set", "lo", "up"], check=True)
    server = ThreadingHTTPServer(("127.0.0.1", 0), ModelService)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    home, work = root / "home", root / "work"
    codex_home = home / ".codex"
    codex_home.mkdir(parents=True)
    work.mkdir()
    (codex_home / "config.toml").write_text(
        'model = "gpt-6-sol"\nmodel_provider = "standin"\ncheck_for_update_on_startup = false\n'
        f'[model_providers.standin]\nname = "standin"\nbase_url = "http://127.0.0.1:{server.server_port}/v1"\n'
        'wire_api = "responses"\nenv_key = "STANDIN_KEY"\n'
        f'[projects."{work}"]\ntrust_level = "trusted"\n')
    os.environ.update(HOME=str(home), CODEX_HOME=str(codex_home), STANDIN_KEY="not-a-key",
                      TMUX_TMPDIR=str(root), TERM="xterm-256color")
    os.environ.pop("TMUX", None)
    subprocess.run(["codex", "login", "--with-api-key"], input="sk-offline-not-a-key\n", text=True,
                   capture_output=True, timeout=60, check=True)

    # exec: the model check itself, on the installed Codex.
    ran: list = []

    def recording(args, **kwargs):
        done = subprocess.run(args, **kwargs)
        ran.append((list(args), done))
        return done

    run_check([load_role(root, "codex", effort="low")], home, runner=recording)
    probes = [(args, done) for args, done in ran if "exec" in args and "--help" not in args]
    check(bool(probes), f"the check asked Codex: {[args for args, _ in ran]}")
    args, done = probes[0]
    check(done.returncode == 0, f"exec answered: {done.stderr[-800:]}")
    check(args[args.index("--effort") + 1] == "low", f"with the flag the installed exec has: {args}")
    check("deprecated" not in done.stdout + done.stderr, f"and no deprecation warning: {done.stderr[-800:]}")
    check(efforts_since(0) == {"low"}, f"exec sent the configured effort: {efforts_since(0)}")
    session = ""  # the one the interactive start makes; a pane resumes in the directory it started in

    # The interactive program, started and resumed with the pane's own arguments.
    def tmux(*words: str) -> str:
        return subprocess.run(["tmux", "-L", "s1106", *words], capture_output=True, text=True, timeout=30).stdout

    for label, effort, resume in (("interactive start", "high", False), ("interactive resume", "xhigh", True)):
        role = load_role(root, "codex", effort=effort, resume_mode="subcommand", resume_subcommand="resume")
        sessions = root / label.replace(" ", "-")
        sessions.mkdir()
        rollouts = set((codex_home / "sessions").rglob("*.jsonl"))
        if resume:
            (sessions / tl.session_file_name(role.target)).write_text(
                json.dumps({"target": role.target, "session_id": session}), encoding="utf-8")
        command = tl.cli_command_for_role(role, session_dir=sessions, resume=resume)
        words = ["codex", *command[command.index("codex") + 1:], "say hello"]
        check((words[1:3] == ["resume", session]) == resume, f"{label}: {words}")
        start = len(ModelService.requests)
        tmux("new-session", "-d", "-s", "p", "-x", "200", "-y", "50", "-c", str(work),
             shlex.join(words) + "; sleep 120")
        end = time.monotonic() + 60
        while time.monotonic() < end and len(ModelService.requests) == start:
            time.sleep(0.2)
        screen = tmux("capture-pane", "-p", "-t", "p")
        check(efforts_since(start) == {effort}, f"{label} sent the configured effort: {efforts_since(start)}\n{screen}")
        tmux("kill-server")
        if not resume:
            made = sorted(set((codex_home / "sessions").rglob("*.jsonl")) - rollouts)
            check(len(made) == 1, f"the start made one session: {made}")
            session = made[0].stem[-36:]
    print(f"codex_exec_effort_flag_test inside: {CHECKS} checks against {shutil.which('codex')}")


def main() -> int:
    if sys.argv[1:2] == [INSIDE]:
        inside(Path(sys.argv[2]))
        return 0
    for name, value in sorted(globals().items()):
        if name.startswith("test_") and callable(value):
            value()
    print(f"codex_exec_effort_flag_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
