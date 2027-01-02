#!/usr/bin/env python3
"""SYRD-1252: a process a test starts to last a while never holds the test's output, and never outlives the test.

A suite starts a long-lived stand-in -- `sleep 3600`, a `python -c "time.sleep(3600)"` -- as a pane's live process. Started
with a plain Popen it inherits the test's stdout and stderr, and the test's pipe waits on it. A test stopped by a time
limit then leaves it running, and `timeout 100 python3 tests/x_test.py | tail` waits for it for an hour. The board counts
that as background work and holds the role's notices.

`fixture_processes.standin()` is the one way to start such a process: its streams are /dev/null, and it is SIGKILLed with
the test however the test ends. This suite fails for:

- R1: an argv written out in a test that sleeps ten seconds or more -- `["sleep", N]`, `["/usr/bin/sleep", N]`,
  `["sleep", "infinity"]`, `["bash", "-c", "sleep N"]`, a `python -c` script that sleeps N -- unless it is the argv of a
  standin() call, or a script that starts its own sleep through `standin([...])`. A start that names a tmux command is not
  one: tmux runs the pane in its own server, not as the test's child.
- R2: a Popen or popen whose argv is not written out here and that names neither stdout nor stderr, so that whatever it
  starts inherits the test's output. Such a call must start through standin(), or name its streams, or be a named exception.
- the helper itself: a child started with standin() has /dev/null for its three streams, is SIGKILLed with its parent
  while its stand-in is alive, and the pipe that carried the child's output reaches end-of-file at once.

A named exception is an entry in EXCEPTIONS: the file, the stripped source line, and why that start stays. An entry whose
line no longer exists fails too.

What it cannot see: a sleep whose length is computed or built at run time, a command assembled from pieces, an argv held
in a variable and started with a stream named, a script held in a variable, a start through a helper that is not in the same file (a spawner is one
only when this file defines it), and a process a command starts through a further shell (a `bash -c` script's own
children are the script's to keep). A process the test's child starts is the child's own to keep (that child is started through
standin(), or with preexec_fn=child_dies_with_this_process()). fixture_processes.py is not scanned: it is where standin()
starts processes.

- R3: a child a test starts to run its own scenario (an argv with `--scenario`, or the test's own __file__) takes
  child_dies_with_this_process(signal.SIGTERM), not the SIGKILL form. A scenario child holds a cluster and a directory it
  removes in a SIGTERM handler; SIGKILL reaches it before the handler has finished, and the directory stays in /tmp.
- the same, behaviourally: a child that removes its directory on SIGTERM, with only its test's pid stopped (so the child
  gets only its parent-death signal), leaves neither the process nor the directory. A group stop would also hand the
  child its SIGTERM directly and hide the SIGKILL form.

Not seen by R1-R3: open_ticket_hold_test's provider. Its command is written to a file first, so the rule that a suite with
its own fake server or provider runs in owned() cannot see it; that suite is covered by its owned() call, not by the rule.
"""

from __future__ import annotations

import ast
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))

import fixture_processes as fp  # noqa: E402

LONG_SECONDS = 10.0  # a pipe that waits on a killed test's stand-in for longer than this is not "a few seconds"
STARTS = frozenset({"Popen", "popen"})
CHILD_RUNNERS = frozenset({"run", "Popen", "check_output", "check_call", "call"})
HELPER = "fixture_processes.py"
SLEEP_NAMES = frozenset({"sleep", "/bin/sleep", "/usr/bin/sleep"})
SHELLS = frozenset({"bash", "sh", "zsh", "dash", "/bin/sh", "/bin/bash", "/usr/bin/bash"})
DURATION = r"\d+(?:\.\d+)?[smhd]?"
UNITS = {"": 1.0, "s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}

TMUX_SUBCOMMANDS = frozenset({"new-session", "new-window", "split-window", "respawn-pane", "respawn-window"})
SHELL_SLEEP = re.compile(r"(?:^|[\s;&|(])(?:/(?:usr/)?bin/)?sleep\s+(" + DURATION + r"|infinity)(?![\w.])")
SCRIPT_SLEEP = re.compile(r"time\.sleep\(\s*(\d+(?:\.\d+)?)\s*\)")
SCRIPT_ARGV_SLEEP = re.compile(r"""["'](?:/(?:usr/)?bin/)?sleep["']\s*,\s*["'](\d+(?:\.\d+)?)""")
STANDIN_OPEN = re.compile(r"standin\(\s*\[\s*$")

#: Named exceptions: (file, the stripped source line) -> why that start stays as it is. Each names where the data is
#: started through standin() instead.
EXCEPTIONS: dict[tuple[str, str], str] = {
    ('tests/fixture_processes_test.py', 'bare = subprocess.Popen(["sleep", "30"], env={}, start_new_session=True, **quiet)'):
        "a child the run is told nothing of (no mark, not in its ledger), which the run's end must still stop (SYRD-1270)",
    ('tests/api_credits_probe_test.py', 'return subprocess.Popen(cmd + ["--api-url", stub_url], env=child_env, **kwargs)'):
        "the listener's spawn passes it stdout=PIPE, which the probe's text is read from",
    ('tests/api_credits_probe_test.py', 'lambda _cmd, **kw: subprocess.Popen([sys.executable, "-c", crash_code], env=child_env, **kw),'):
        "the listener's spawn passes it stdout=PIPE, which the probe's text is read from",
    ('tests/api_credits_probe_test.py', 'lambda _cmd, **kw: subprocess.Popen([sys.executable, "-c", edge_code], env=child_env, **kw),'):
        "the listener's spawn passes it stdout=PIPE, which the probe's text is read from",
    ('tests/api_credits_probe_test.py', 'lambda _cmd, **kw: subprocess.Popen([sys.executable, "-c", "raise SystemExit(2)"], env=child_env, **kw),'):
        "the listener's spawn passes it stdout=PIPE, which the probe's text is read from",
    ('tests/api_credits_probe_test.py', 'return subprocess.Popen(cmd + ["--api-url", bstub_url], env=child_env, **kwargs)'):
        "the listener's spawn passes it stdout=PIPE, which the probe's text is read from",
    ('tests/background_episode_test.py', 'proc.add(6000, ppid=PROVIDER, session=6000, age=600, argv=["sleep", "3600"])'):
        'a row of the fake process table this suite writes (Proc.add): no process is started',
    ('tests/background_episode_test.py', 'proc.add(6100, ppid=PROVIDER, session=6100, age=600, argv=["sleep", "3600"])'):
        'a row of the fake process table this suite writes (Proc.add): no process is started',
    ('tests/background_episode_test.py', 'proc.add(6100, ppid=PROVIDER, session=6100, age=600, argv=["sleep", "3600"], state="Z")  # exited, unreaped'):
        'a row of the fake process table this suite writes (Proc.add): no process is started',
    ('tests/background_episode_test.py', 'proc.add(6200, ppid=PROVIDER, session=6200, age=600, argv=["sleep", "3600"])'):
        'a row of the fake process table this suite writes (Proc.add): no process is started',
    ('tests/background_episode_test.py', 'proc.add(6200, ppid=PROVIDER, session=6200, pgid=6201, age=600, argv=["sleep", "3600"])'):
        'a row of the fake process table this suite writes (Proc.add): no process is started',
    ('tests/background_episode_test.py', 'proc.add(6300, ppid=PROVIDER, session=6300, age=5, argv=["sleep", "3600"])'):
        'a row of the fake process table this suite writes (Proc.add): no process is started',
    ('tests/background_episode_test.py', 'argv=["bash", "-c", "while pgrep -f sweep.sh >/dev/null; do sleep 20; done"])'):
        'a row of the fake process table this suite writes (Proc.add): no process is started',
    ('tests/bounded_run_test.py', 'hung = subprocess.run([sys.executable, tool, "run", "--case-seconds", "1", "--", sys.executable, "-c",'):
        "the bounded wrapper ends the command at its one-second case limit; the run is this test's blocking call",
    ('tests/first_run_single_login_test.py', 'child = ['):
        "a provider on a pty of its own: the launcher ends it when its watch ends; its output is the pty, not a pipe of the test's",
    ('tests/fixture_processes_test.py', 'stray = subprocess.Popen(["sleep", "30"], start_new_session=True)  # not run.popen: not in the ledger'):
        'the stray the sentinel must find: this suite kills it itself after the check',
    ('tests/folder_removal_test.py', 'argv = how.pop("argv", ["sleep", "600"])'):
        'the default argv of used(), which starts it through standin() on the next line',
    ('tests/gui_integration.py', 'proc = subprocess.Popen([program, *map(str, argv[1:])], env=dict(env), **popen_kwargs)'):
        "the caller's popen_kwargs name the streams; a real GUI launch is opt-in",
    ('tests/handoff_child_report_test.py', '"not timeout": hc.bounded_until(["sleep", "900"], start),'):
        'a classification of a timeout command: bounded_until reads the argv and starts nothing',
    ('tests/project_vm_panes_test.py', '"104": ["sleep", "infinity"], "self": ["x"]}'):
        'a row of the fake process listing this suite writes: no process is started',
    ('tests/project_vm_reports_test.py', 'sleeper = [sys.executable, "-c", "import time; time.sleep(3600)"]'):
        "the report argv the supervisor under test starts with its own streams: a product process, not the test's child (a residual)",
    ('tests/release_smoke_test.py', '[sys.executable, "-c", "import signal, subprocess, time\\n"'):
        "the sleep is the stray's own child, which _stop_strays must end: a standin would die with the stray and hide that; it holds no output, and the test kills it",
    ('tests/startup_capture_test.py', 'lives = role("lives", ["sleep", "300"], ["sleep"], scratch)'):
        'a live command of a team-launcher role: team_launcher starts it in a tmux pane of its own',
    ('tests/startup_capture_test.py', 'resumes = role("resumelives", ["/bin/sh", "-c", "exec sleep 300"], ["sleep"], scratch)'):
        'a live command of a team-launcher role: team_launcher starts it in a tmux pane of its own',
    ('tests/sweep_batch_test.py', 'sweep_batch.in_a_pane(["sleep", "600"], root, root)'):
        'in_a_pane runs it in a tmux pane on its own socket, and ends that pane',
    ('tests/temporary_cluster.py', 'return subprocess.Popen(argv, **kwargs)  # type: ignore[arg-type]'):
        'the helper sets preexec_fn to die_with_parent just above (kwargs.setdefault), so the child dies with the test',
    ('tests/ticket_board_listener_pane_state_authority_test.py', 'child = subprocess.Popen(["sleep", "30"])'):
        'killed and reaped at once: it only holds a pid that has existed',
    ('tests/vm_director_stopped_test.py', 'sleeper = [sys.executable, "-c", "import time; time.sleep(60)"]'):
        'the sleeper argv that standin() starts at the two Popen-into-standin lines of this suite (sup.passt, sup.qemu)',
    ('tests/execution_lease_ticket_test.py', '[sys.executable, "-c", "import os, subprocess, sys, time\\n"'):
        "the sleep is the orphan the test adopts once its command is killed: a standin would die with the command, so it stays a plain Popen with no output, and the run's mark reaps it",
    ('tests/background_episode_test.py', 'argv=["/usr/sbin/zsh", "-c", "while pgrep -f sweep.sh >/dev/null; do sleep 20; done"])'):
        'a row of the fake process table this test builds, not a process it starts',
    ('tests/bounded_exec_output_test.py', '"timeout": run.to_file(["--deadline", "2s", "--grace", "1", "--", "bash", "-c",'):
        'the command the bounded wrapper under test bounds: the wrapper ends it at its deadline, and that is the scenario',
    ('tests/bounded_exec_test.py', 'second = bounded(["--run", "suite", "--total", "3s", "--grace", "0.5", "--", "sleep", "30"], state)'):
        'the command the bounded wrapper under test bounds: the wrapper ends it at its deadline, and that is the scenario',
    ('tests/declared_budget_test.py', 'plan = [sys.executable, str(WRAPPER), "--mutants", "3", "--clean", "2s", "--label", "syrd882 plan", "--",'):
        'the command the declared-budget wrapper bounds with --clean 2s: the wrapper under test ends it, and that is the scenario',
    ('tests/hermes_ticket_boundary_test.py', 'command = shlex.join(["env", "-u", "TICKET_BOARD_PANE_SESSION_ID", f"HERMES_HOME={home}", "sleep", "120"])'):
        "a pane command: the tmux server runs it in the pane, not as the test's child",
}


def seconds(text: str) -> float:
    """A sleep argument in seconds: "3600", "1.5", "2m", "1h", or "infinity"."""
    if text == "infinity":
        return float("inf")
    number, unit = re.fullmatch(r"(\d+(?:\.\d+)?)([smhd]?)", text).groups()
    return float(number) * UNITS[unit]


def is_long(text: str) -> bool:
    return seconds(text) >= LONG_SECONDS


def const_str(node: ast.AST | None) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def name_of(node: ast.AST) -> str:
    if isinstance(node, ast.Attribute):
        return node.attr
    return getattr(node, "id", "") or ""


def is_python(node: ast.AST) -> bool:
    return name_of(node) in {"executable", "python", "python3"} or bool(re.search(r"python3?$", const_str(node) or ""))


def script_sleeps(script: str, in_standin: bool) -> str | None:
    """The first long sleep a `-c` script or a command string makes, unless it starts it through standin()."""
    for match in SHELL_SLEEP.finditer(script):
        if is_long(match.group(1)) and not in_standin:
            return f"a sleep of {match.group(1)} in a command"
    for match in SCRIPT_SLEEP.finditer(script):
        if is_long(match.group(1) + "s") and not in_standin:
            return f"a script that sleeps {match.group(1)}"
    for match in SCRIPT_ARGV_SLEEP.finditer(script):
        if is_long(match.group(1) + "s") and not STANDIN_OPEN.search(script[:match.start()]):
            return f"a script that starts a sleep of {match.group(1)} through no standin()"
    return None


def argv_sleeps(elts: list[ast.expr], in_standin: bool) -> str | None:
    """What a written-out argv makes long: a `sleep N` anywhere in it (behind `env`, `setsid` or `timeout 900`), or a
    shell's or python's command or script with a sleep in it, whatever its flags (`-c`, `-lc`); else None."""
    strings = [const_str(e) for e in elts]
    if not elts or (strings[0] is not None and strings[0].startswith("tmux")):
        return None
    if any(text in TMUX_SUBCOMMANDS for text in strings if text is not None):
        return None  # the argv of a tmux command: the tmux server runs it, not the test
    for index, text in enumerate(strings[:-1]):
        duration = strings[index + 1]
        if text is not None and os.path.basename(text) == "sleep" and duration is not None and (
                duration == "infinity" or (re.fullmatch(DURATION, duration) and is_long(duration))):
            return None if in_standin else f"a long sleep ({duration})"
    command = strings[0] in SHELLS or is_python(elts[0]) or any(
        text is not None and re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", text) for text in strings)
    if command:
        for text in strings:
            what = script_sleeps(text, in_standin) if text is not None else None
            if what:
                return what
    return None


def spawners(tree: ast.AST) -> set[str]:
    """The functions of this file that start a process with no standin() in their body: a string handed to one of them
    is a command it starts. A function that goes through standin() is not one of them, nor one that names a tmux command
    (tmux runs the pane in its own server)."""
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            called = {name_of(c.func) for c in ast.walk(node) if isinstance(c, ast.Call)}
            tmux = any(const_str(n) is not None and const_str(n).startswith("tmux") for n in ast.walk(node))
            if called & (STARTS | CHILD_RUNNERS) and "standin" not in called and not tmux and "tmux" not in node.name:
                found.add(node.name)
    return found


def docstrings(tree: ast.AST) -> set[int]:
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and const_str(first.value) is not None:
                found.add(id(first.value))
    return found


def violations(source: str, name: str) -> list[str]:
    """Each start this suite refuses, as "file:line: what". `name` is the file's path for the message."""
    tree = ast.parse(source, filename=name)
    lines = source.splitlines()
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    helpers = starters(tree)
    found: list[str] = []

    def refused(node: ast.AST, what: str) -> None:
        if (name, lines[node.lineno - 1].strip()) not in EXCEPTIONS:
            found.append(f"{name}:{node.lineno}: {what}")

    def handed_to(node: ast.AST, names: set[str]) -> bool:
        """The argv is the first argument (or `argv=`) of a call to one of `names`."""
        call = parents.get(node)
        if not isinstance(call, ast.Call):
            return False
        first = bool(call.args) and call.args[0] is node
        keyword = any(kw.arg == "argv" and kw.value is node for kw in call.keywords)
        return (first or keyword) and name_of(call.func) in names

    for node in ast.walk(tree):
        if isinstance(node, (ast.List, ast.Tuple)):
            started = handed_to(node, {"standin"} | helpers)
            what = argv_sleeps(node.elts, started)
            if what is not None:
                refused(node, f"R1: {what} that is not standin()'s argv, nor handed to a helper that starts it with standin()")
        if isinstance(node, ast.Call) and name_of(node.func) in STARTS:
            argv = node.args[0] if node.args else next((kw.value for kw in node.keywords if kw.arg == "args"), None)
            if argv is None or handed_to(argv, {"standin"} | helpers):
                continue
            text = const_str(argv)
            if text is not None and (what := script_sleeps(text, False)):
                refused(node, f"R1: {what}, started as a shell command string")
            keywords = {kw.arg for kw in node.keywords}
            if keywords & {"stdout", "stderr", "preexec_fn"}:
                continue  # its streams are named, or it dies with this process (preexec_fn)
            written_out = isinstance(argv, (ast.List, ast.Tuple)) and all(const_str(e) is not None for e in argv.elts)
            if not written_out:
                refused(node, f"R2: {name_of(node.func)}() inherits the test's output and its argv is not written out")
    spawning = spawners(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and name_of(node.func) in spawning:
            for arg in [*node.args, *(kw.value for kw in node.keywords)]:
                text = const_str(arg)
                what = script_sleeps(text, False) if text is not None else None
                if what:
                    refused(node, f"R1: {what}, handed to {name_of(node.func)}(), a helper of this file that starts it with no standin()")
        if isinstance(node, ast.Call) and name_of(node.func) in CHILD_RUNNERS and node.args:
            argv = node.args[0]
            runs_this_suite = isinstance(argv, (ast.List, ast.Tuple)) and any(
                isinstance(n, ast.Name) and n.id == "__file__" for n in ast.walk(argv)) and any(
                const_str(n) == "--scenario" for n in ast.walk(argv)) or (isinstance(argv, (ast.List, ast.Tuple))
                and any(const_str(n) == "--scenario" for n in ast.walk(argv)))
            if runs_this_suite and "preexec_fn" not in {kw.arg for kw in node.keywords}:
                refused(node, "R3: a child that runs this suite again must die with the test: preexec_fn="
                              "fixture_processes.child_dies_with_this_process()")
    return found


def starters(tree: ast.AST) -> set[str]:
    """The functions of this file that pass one of their own parameters to standin(): a call of theirs starts its argv
    through standin(). A function that calls standin() on something else starts nothing it was handed."""
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            params = {a.arg for a in [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]}
            if node.args.vararg:
                params.add(node.args.vararg.arg)
            if any(isinstance(c, ast.Call) and name_of(c.func) == "standin" and c.args and isinstance(c.args[0], ast.Name)
                   and c.args[0].id in params for c in ast.walk(node)):
                found.add(node.name)
    return found


def self_check() -> None:
    """The scan, on known text: each long start is caught in every shape, and the short, standin'd and tmux ones are not."""
    def caught(src: str) -> list[str]:
        return violations(src, "x.py")

    assert len(caught('subprocess.Popen(["sleep", "3600"])\n')) == 1
    assert caught('subprocess.Popen(["sleep", "21.253"], stdout=DEVNULL, start_new_session=True)\n')
    assert caught('subprocess.Popen([sys.executable, "-c", "import time; time.sleep(3600)"], stdout=DEVNULL)\n')
    assert caught('run.popen(["sleep", "601"], start_new_session=True)\n')
    assert caught('subprocess.Popen(("sleep", "3600"), stdout=DEVNULL)\n')
    assert caught('subprocess.Popen(["sleep", "infinity"], stdout=DEVNULL)\n')
    assert caught('subprocess.Popen(["/usr/bin/sleep", "3600"], stdout=DEVNULL)\n')
    assert caught('tool(["sleep", "1h"], state, log)\n')
    assert caught('subprocess.Popen(args=["sleep", "3600"], stdout=DEVNULL)\n')
    assert caught('subprocess.Popen(["bash", "-c", "sleep 3600"], stdout=DEVNULL)\n')
    assert caught('subprocess.Popen([sys.executable, "-c", "import time\\ntime.sleep(300)"], stdout=DEVNULL)\n')
    assert caught('subprocess.Popen(argv, start_new_session=True)\n')
    assert caught('subprocess.Popen(argv, **kwargs)\n')
    assert caught('subprocess.Popen(argv, stdout=None, stderr=None)\n') == []
    assert not caught('subprocess.Popen(argv, stdout=DEVNULL)\n')
    assert not caught('subprocess.Popen(["sleep", "5"])\n')
    assert not caught('subprocess.Popen(["tmux", "new-session", "-d", "sleep 3600"])\n')
    assert not caught('fp.standin(["sleep", "3600"])\n')
    assert not caught('fp.standin([sys.executable, "-c", "import time; time.sleep(3600)"], cwd=d)\n')
    assert not caught('s = "from fp import standin\\np = standin([\\"sleep\\", \\"300\\"])"\nsubprocess.Popen([sys.executable, "-c", s], stdout=DEVNULL)\n')
    assert not caught('"""docs: sleep 3600 in prose"""\n')
    assert caught('subprocess.Popen(["setsid", "sleep", "3600"], stdout=DEVNULL)\n')
    assert caught('subprocess.Popen(["env", "sleep", "3600"], stdout=DEVNULL)\n')
    assert caught('subprocess.Popen(["timeout", "900", "sleep", "3600"], stdout=DEVNULL)\n')
    assert caught('subprocess.Popen(["bash", "-lc", "sleep 3600"], stdout=DEVNULL)\n')
    assert caught('subprocess.Popen(["bash", "-c", "exec sleep infinity"], stdout=DEVNULL)\n')
    assert caught('subprocess.Popen("sleep 3600", shell=True, stdout=DEVNULL)\n')
    assert caught('subprocess.Popen(args=argv, start_new_session=True)\n')
    assert caught('def spawn(script):\n    return subprocess.Popen(["bash", "-c", script], stdout=DEVNULL)\nspawn("sleep 740.3")\n')
    assert not caught('def spawn(script):\n    return fp.standin(["bash", "-c", script], stdout=DEVNULL)\nspawn("sleep 740.3")\n')
    assert not caught('subprocess.Popen(["setsid", "sleep", "5"], stdout=DEVNULL)\n')
    assert historical_helper_repaired('from router_role_board_test import Board\nsubprocess.run(["git", "archive", c])\n', "x.py")
    assert runs_fake_servers_unowned("subprocess.Popen([sys.executable, '-c', TMUX_SERVER], stdout=DEVNULL)\n", "x.py")
    assert not runs_fake_servers_unowned("with fp.owned(d) as run:\n    subprocess.Popen([sys.executable, '-c', TMUX_SERVER])\n", "x.py")
    assert runs_fake_servers_unowned("fp.standin([sys.executable, '-c', TMUX_SERVER], stdin=DEVNULL)\n", "x.py")
    assert not historical_helper_repaired('from router_role_board_test import Board\nsubprocess.run(["git", "archive", c, "scripts"])\n', "x.py")
    assert not historical_helper_repaired('subprocess.run(["git", "archive", c])\n', "x.py")
    assert not historical_helper_repaired('from router_role_board_test import Board\nsubprocess.run(["git", "archive", c])\nkeep_historical_panes_with_their_child(t)\n', "x.py")
    assert not caught('x = fp.standin(argv, stdout=log)\n')
    assert sigterm_for_scenario_children('subprocess.run([sys.executable, "x.py", "--scenario", d], preexec_fn=fp.child_dies_with_this_process())\n', "x.py")
    assert not sigterm_for_scenario_children('subprocess.run([sys.executable, "x.py", "--scenario", d], preexec_fn=fp.child_dies_with_this_process(signal.SIGTERM))\n', "x.py")
    assert sigterm_for_scenario_children('subprocess.Popen([sys.executable, __file__, part], preexec_fn=fp.child_dies_with_this_process())\n', "x.py")
    assert not sigterm_for_scenario_children('subprocess.Popen([sys.executable, "-c", TMUX_SERVER], preexec_fn=fp.child_dies_with_this_process())\n', "x.py")
    assert sigterm_for_scenario_children('subprocess.run([sys.executable, "x.py", "--tree", d], preexec_fn=fp.child_dies_with_this_process(signal.SIGKILL))\n', "x.py")
    assert not sigterm_for_scenario_children('subprocess.run([sys.executable, "x.py", "--upgrade", d], preexec_fn=fp.child_dies_with_this_process(15))\n', "x.py")


def unpacks_tests(source: str) -> bool:
    """Whether a suite unpacks a git tree of history that carries tests/: a `git archive` argv with no paths named, or
    with `tests` among them."""
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, (ast.List, ast.Tuple)) and "archive" in [const_str(e) for e in node.elts]:
            after = node.elts[[const_str(e) for e in node.elts].index("archive") + 2:]
            paths = [const_str(e) for e in after if const_str(e) is not None]
            if not paths or "tests" in paths:
                return True
    return False


def historical_helper_repaired(source: str, name: str) -> list[str]:
    """A suite that unpacks a historical tree with tests/ and uses the router helper repairs that tree's pane stand-ins."""
    if unpacks_tests(source) and "router_role_board_test" in source and "keep_historical_panes_with_their_child" not in source:
        return [f"{name}: unpacks a historical tree and uses router_role_board_test, which starts its panes with a plain "
                "Popen: call fixture_processes.keep_historical_panes_with_their_child(tree) on that tree"]
    return []


def runs_fake_servers_unowned(source: str, name: str) -> list[str]:
    """A suite that starts its own fake tmux server or provider (the sources TMUX_SERVER and PROVIDER of this module,
    which stop their panes and commands on SIGTERM or with their parent) runs in fixture_processes.owned(), so the run's
    guardian stops every pane and command it started, whatever ends the test (SYRD-1252)."""
    tree = ast.parse(source, filename=name)
    fake = owned = False
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if name_of(node.func) == "owned":
            owned = True
        if name_of(node.func) in STARTS | CHILD_RUNNERS | {"standin"}:
            for arg in ast.walk(node):
                if isinstance(arg, ast.Name) and arg.id in {"TMUX_SERVER", "PROVIDER"}:
                    fake = True
                if isinstance(arg, ast.Attribute) and arg.attr in {"TMUX_SERVER", "PROVIDER"}:
                    fake = True
    if fake and not owned:
        return [f"{name}: starts a fake tmux server or provider without fixture_processes.owned(): its panes and commands "
                "are not stopped when the test ends"]
    return []


#: The argv markers of a child that runs a suite's own scenario, or a suite's own probe (the `--tree` and `--upgrade` ones).
SCENARIO_FLAGS = frozenset({"--scenario", "--tree", "--upgrade"})


def signals_term(call: ast.Call) -> bool:
    """True when a child_dies_with_this_process(...) call names SIGTERM, by name or by number (15)."""
    if not call.args:
        return False
    arg = call.args[0]
    return (isinstance(arg, ast.Attribute) and arg.attr == "SIGTERM") or (isinstance(arg, ast.Name) and arg.id == "SIGTERM") \
        or (isinstance(arg, ast.Constant) and arg.value == 15)


def sigterm_for_scenario_children(source: str, name: str) -> list[str]:
    """R3: a start whose argv runs a scenario (`--scenario`, or the test's own file) takes the SIGTERM form of the
    preexec_fn, so the child's SIGTERM handler removes what the child holds before the child ends (SYRD-1252)."""
    tree = ast.parse(source, filename=name)
    found = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and name_of(node.func) in CHILD_RUNNERS):
            continue
        runs_scenario = any((isinstance(arg, ast.Constant) and arg.value in SCENARIO_FLAGS)
                            or (isinstance(arg, ast.Name) and arg.id == "__file__")
                            for arg in ast.walk(node))
        if not runs_scenario:
            continue
        for kw in node.keywords:
            if kw.arg == "preexec_fn" and isinstance(kw.value, ast.Call) \
                    and name_of(kw.value.func) == "child_dies_with_this_process" and not signals_term(kw.value):
                found.append(f"{name}:{node.lineno}: a scenario child takes the SIGKILL form of child_dies_with_this_process(); "
                             "use child_dies_with_this_process(signal.SIGTERM), so its cleanup runs with the test")
    return found


def scan_repository() -> list[str]:
    found = []
    texts = {}
    for path in sorted(HERE.glob("*.py")):
        if path.name in (Path(__file__).name, HELPER):
            continue
        texts[path.relative_to(ROOT).as_posix()] = path.read_text(encoding="utf-8")
        found += violations(texts[path.relative_to(ROOT).as_posix()], path.relative_to(ROOT).as_posix())
        found += historical_helper_repaired(texts[path.relative_to(ROOT).as_posix()], path.relative_to(ROOT).as_posix())
        found += runs_fake_servers_unowned(texts[path.relative_to(ROOT).as_posix()], path.relative_to(ROOT).as_posix())
        found += sigterm_for_scenario_children(texts[path.relative_to(ROOT).as_posix()], path.relative_to(ROOT).as_posix())
    for name, line in EXCEPTIONS:
        if name not in texts or line not in [text.strip() for text in texts[name].splitlines()]:
            found.append(f"an exception no longer matches a line of {name}: {line}")
    return found


def stand_in_holds_no_output_and_dies_with_the_test() -> None:
    """A child started with standin() has /dev/null for its three streams, and its stand-in dies when the child is
    SIGKILLed. The child's stdout is the pipe a test would hold: the pipe must reach end-of-file at once."""
    code = (f"import sys, time; sys.path.insert(0, {str(HERE)!r}); import fixture_processes as fp\n"
            "p = fp.standin(['sleep', '3600'])\n"
            "print(p.pid, fp.start_time(p.pid), flush=True)\n"
            "time.sleep(100)\n")
    child = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL)
    try:
        pid, start = map(int, child.stdout.readline().split())
        assert fp.start_time(pid) == start, "the stand-in is not running"
        for fd in (0, 1, 2):
            target = os.readlink(f"/proc/{pid}/fd/{fd}")
            assert target == "/dev/null", f"the stand-in's fd {fd} is {target}, not /dev/null: it holds the test's output"
        child.kill()
        child.wait(timeout=10)
        deadline = time.monotonic() + 10
        while fp.start_time(pid) == start and time.monotonic() < deadline:
            time.sleep(0.05)
        assert fp.start_time(pid) != start, f"the stand-in {pid} outlived its SIGKILLed test"
        deadline = time.monotonic() + 10
        while True:
            ready, _, _ = select.select([child.stdout], [], [], max(0.0, deadline - time.monotonic()))
            if not ready:
                raise AssertionError("a stand-in still holds the test's output 10 s after the test was killed")
            if not os.read(child.stdout.fileno(), 65536):
                break
    finally:
        if child.poll() is None:
            child.kill()
        child.stdout.close()


def ledger_and_preexec_hold() -> None:
    """A stand-in started inside owned() is in the run's ledger, and the caller's own preexec_fn runs before the one
    that ends it with the test: each is what the test's cleanup and its end depend on."""
    with tempfile.TemporaryDirectory(prefix="standin-guard.") as raw:
        work = Path(raw)
        marker = work / "preexec-ran"
        with fp.owned(work) as run:
            proc = fp.standin(["sleep", "30"], preexec_fn=lambda: marker.touch())
            try:
                assert marker.exists(), "the caller's preexec_fn did not run before the stand-in's exec"
                ledger = fp.recorded(run.ledger)
                assert ledger.get(proc.pid) == fp.start_time(proc.pid), f"the stand-in is not in the run's ledger: {ledger}"
            finally:
                proc.kill()
                proc.wait(timeout=10)


def scenario_child_leaves_nothing_when_its_test_is_stopped() -> None:
    """A scenario child holds a directory it removes in a SIGTERM handler, as temporary_cluster does. Its test is stopped
    by a SIGTERM to the test's own pid, so the child gets only its parent-death signal: the child must end, and its
    directory must be gone, within 10 s. (SYRD-1252: with SIGKILL the handler never ran, and the directory stayed in /tmp.
    A SIGTERM to the whole group would also hand the child its SIGTERM directly and hide that, so it is not used here.)"""
    child_code = ("import os, shutil, signal, sys, time\n"
                  "d = sys.argv[1]\n"
                  "os.makedirs(d, exist_ok=True)\n"
                  "def stop(*_):\n"
                  "    shutil.rmtree(d, ignore_errors=True)\n"
                  "    os._exit(143)\n"
                  "signal.signal(signal.SIGTERM, stop)\n"
                  "open(os.path.join(d, 'ready'), 'w').close()\n"
                  "time.sleep(300)\n")
    test_code = (f"import signal, subprocess, sys, time; sys.path.insert(0, {str(HERE)!r}); import fixture_processes as fp\n"
                 "child = subprocess.Popen([sys.executable, '-c', CHILD, sys.argv[1]], stdin=subprocess.DEVNULL,\n"
                 "    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,\n"
                 "    preexec_fn=fp.child_dies_with_this_process(signal.SIGTERM))\n"
                 "print(child.pid, fp.start_time(child.pid), flush=True)\n"
                 "time.sleep(300)\n").replace("CHILD", repr(child_code))
    with tempfile.TemporaryDirectory(prefix="scenario-guard.") as raw:
        cluster = Path(raw) / "cluster"
        test = subprocess.Popen([sys.executable, "-c", test_code, str(cluster)], start_new_session=True,
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        try:
            pid, start = map(int, test.stdout.readline().split())
            deadline = time.monotonic() + 10
            while not (cluster / "ready").exists():
                assert time.monotonic() < deadline, "the scenario child never installed its handler"
                time.sleep(0.05)
            os.kill(test.pid, signal.SIGTERM)  # the test only: the child gets its parent-death signal and nothing else
            test.wait(timeout=10)
            deadline = time.monotonic() + 10
            while fp.start_time(pid) == start and time.monotonic() < deadline:
                time.sleep(0.05)
            assert fp.start_time(pid) != start, f"the scenario child {pid} outlived its stopped test"
            deadline = time.monotonic() + 10
            while cluster.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            assert not cluster.exists(), "the scenario child's directory is still there after its test was stopped"
        finally:
            try:
                os.killpg(test.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            test.wait(timeout=10)
            shutil.rmtree(cluster, ignore_errors=True)


def main() -> int:
    self_check()
    found = scan_repository()
    assert not found, "a start must go through fixture_processes.standin() (or be a named exception):\n" + "\n".join(found)
    proc = fp.standin(["sleep", "3600"])
    try:
        assert proc.stdin is None and proc.stdout is None and proc.stderr is None, "no stream of the test's"
        for fd in (0, 1, 2):
            assert os.readlink(f"/proc/{proc.pid}/fd/{fd}") == "/dev/null", f"fd {fd} is not /dev/null"
        assert fp.start_time(proc.pid) is not None, "the stand-in is not running"
    finally:
        proc.kill()
        proc.wait(timeout=10)
    stand_in_holds_no_output_and_dies_with_the_test()
    ledger_and_preexec_hold()
    scenario_child_leaves_nothing_when_its_test_is_stopped()
    print("standin_process_guard_test: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
