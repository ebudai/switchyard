#!/usr/bin/env python3
"""SYRD-1147: a Codex pane sends its role's effort without the `-c` form Codex calls deprecated.

`scripts/ticket_board/codex_effort.py` runs in the pane, asks the Codex it is about to start for its help, and gives
it the effort as `--effort`, as a profile of the pane's own, or as `-c`.

* Stand-ins for a newer and an older Codex, run through the launcher's own pane command.
* The installed Codex, in network and process namespaces of its own against a stand-in for the model service on
  loopback: the effort is read from the requests Codex sends and the warnings from its screen. Nothing leaves this
  machine and no account is used. Its panes run side by side, told apart by their prompts.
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
import tomllib
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "scripts"), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import live_boundary  # noqa: E402

live_boundary.isolate()  # SYRD-627: no live home, pane store or runtime directory, here or in a child

from tmux_bus_isolation import isolate_tmux_bus  # noqa: E402
import fixture_processes  # noqa: E402

isolate_tmux_bus()  # SYRD-55: this suite's tmux panes must not reach the user's systemd bus

import team_launcher as tl  # noqa: E402
from codex_exec_effort_flag_test import ModelService  # noqa: E402
from scripts import pane_hooks, provider_fallback_switch  # noqa: E402
from scripts.runtime_handover import RuntimeHandover  # noqa: E402
from scripts.ticket_board import codex_effort, codex_hook_trust, listener_health  # noqa: E402

CHECKS = 0
INSIDE = "--inside-namespace"
INSIDE_HOOKS = "--inside-namespace-hooks"
CONFIG_FORM = 'model_reasoning_effort="{}"'
PROFILE_HELP = ("Options:\n  -c, --config <key=value>\n          Deprecated.\n\n  -p, --profile <CONFIG_PROFILE_V2>\n"
                "          Layer $CODEX_HOME/<name>.config.toml on top of the base user config\n\n  -s, --sandbox <MODE>\n")
WRAPPED_HELP = PROFILE_HELP.replace("Layer $CODEX_HOME/<name>.config.toml on", "Layer\n          $CODEX_HOME/<name>.config.toml\n          on")
FLAG_HELP = PROFILE_HELP + "\n      --effort <LEVEL>\n          Reasoning effort\n"
OLD_HELP = ("Options:\n  -c, --config <key=value>\n          Use --effort <LEVEL> with exec\n\n  -p, --profile <CONFIG_PROFILE>\n"
            "          Configuration profile from config.toml to specify default options\n\n"
            "      --other <X>\n          Reads <name>.config.toml\n")


def check(condition: bool, detail: str) -> None:
    global CHECKS
    assert condition, detail
    CHECKS += 1


def load_role(root: Path, name: str, *, effort: str = "high", cli: str = "codex", **fields):
    role = {"role": name, "cli": [cli], "slot": 0, "workdir": str(root / "work"), "model": "gpt-6-sol", "effort": effort,
            "resume_mode": "subcommand", "resume_subcommand": "resume", **fields}
    path = root / f"{name}.json"
    path.write_text(json.dumps({"project": "porter", "board_url": "http://127.0.0.1:1/", "roles": [role]}), encoding="utf-8")
    return tl.load_project_config("porter", path).roles[0]


def profiles(codex_home: Path) -> list[str]:
    return sorted(path.name.removesuffix(".config.toml") for path in codex_home.glob("*.config.toml"))


def raised(call) -> str:
    try:
        call()
    except codex_effort.KeepConfigForm as exc:
        return str(exc)
    return ""


# --- stand-ins -------------------------------------------------------------------------------------

def stand_in_start(root: Path, help_text: str | None, *, effort: str = "high", resume: bool = False,
                   extra_args: list[str] | None = None) -> tuple[list[str], list[str]]:
    """(what the pane's Codex was asked first, what it was then started with), by the launcher's own command."""
    root.mkdir(parents=True)
    (root / "work").mkdir()
    (root / ".codex").mkdir()
    program, log = root / "codex", root / "argv.log"
    (root / "help.txt").write_text(help_text or "", encoding="utf-8")
    program.write_text(
        f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> {shlex.quote(str(log))}\n"
        f"case \" $* \" in *' --help '*) cat {shlex.quote(str(root / 'help.txt'))}; exit {0 if help_text else 1};; esac\n")
    program.chmod(0o755)
    role = load_role(root, "ops", effort=effort, cli=str(program), extra_args=extra_args or [])
    sessions = root / "sessions"
    sessions.mkdir()
    if resume:
        (sessions / tl.session_file_name(role.target)).write_text(
            json.dumps({"target": role.target, "session_id": "sid-1"}), encoding="utf-8")
    command = tl.cli_command_for_role(role, session_dir=sessions, resume=resume)
    env = {**os.environ, "HOME": str(root)}
    env.pop("CODEX_HOME", None)
    done = subprocess.run(command, cwd=root / "work", env=env, capture_output=True, text=True, timeout=120)
    check(done.returncode == 0, f"the pane's command runs: {done.stderr}")
    asked, *started = log.read_text(encoding="utf-8").splitlines()
    check(len(started) <= 1, f"one start: {started}")
    return ([asked], started) if started else ([], [asked])


def test_the_installed_program_decides_the_form() -> None:
    with tempfile.TemporaryDirectory(prefix="syrd1147.") as raw:
        root = Path(raw)
        old = "--model gpt-6-sol -c " + CONFIG_FORM.format("high")
        asked, started = stand_in_start(root / "old", OLD_HELP)
        check((asked, started) == (["--help"], [old]), f"an older Codex gets the -c form: {asked} {started}")
        check(profiles(root / "old/.codex") == [], "and no profile is written for it")
        asked, started = stand_in_start(root / "mute", None)
        check(started == [old], f"one whose help fails, too: {started}")
        asked, started = stand_in_start(root / "flag", FLAG_HELP)
        check(started == ["--model gpt-6-sol --effort high"], f"one with a flag gets the flag: {started}")
        check(profiles(root / "flag/.codex") == [], "and no profile")
        asked, started = stand_in_start(root / "resume", FLAG_HELP, resume=True)
        check(asked == ["resume --help"], f"a resume asks the help of `resume`: {asked}")
        check(started == ["resume sid-1 --model gpt-6-sol --effort high"], str(started))
        asked, started = stand_in_start(root / "none", FLAG_HELP, effort="")
        check((asked, started) == ([], ["--model gpt-6-sol"]), f"no effort: nothing is asked or added: {asked} {started}")
        asked, started = stand_in_start(root / "own", PROFILE_HELP, extra_args=["--profile", "mine"])
        check(started == [old + " --profile mine"], f"a profile of the role's own is left as it is: {started}")
        asked, started = stand_in_start(root / "extra", FLAG_HELP, extra_args=["-c", CONFIG_FORM.format("low"), "-c", "a=1"])
        check(started == ["--model gpt-6-sol --effort low -c a=1"], f"the last effort counts, other settings stay: {started}")


def test_which_help_means_what() -> None:
    for text, form in ((PROFILE_HELP, "profile"), (WRAPPED_HELP, "profile"), (FLAG_HELP, "flag"), (OLD_HELP, "config"), ("", "config")):
        check(codex_effort.takes(text) == form, f"{form}: {text}")


def test_a_codex_that_never_answers_is_started_with_config() -> None:
    def hang(args, **kwargs):
        check(kwargs["timeout"] == codex_effort.HELP_TIMEOUT_SECONDS <= RuntimeHandover().settle_seconds / 2,
              f"over well before a switch stops watching the new pane: {kwargs}")
        raise subprocess.TimeoutExpired(args, kwargs["timeout"])

    with mock.patch.object(codex_effort.subprocess, "run", hang):
        check(codex_effort.read_help(["codex"]) == "", "no help")


def test_the_profile_file() -> None:
    with tempfile.TemporaryDirectory(prefix="syrd1147-file.") as raw:
        home = Path(raw)
        name = codex_effort.write_profile(home, "porter-ops:0.0", "high")
        path = home / f"{name}.config.toml"
        check(name == "switchyard-porter-ops-0-0-high", name)
        check(path.stat().st_mode & 0o777 == 0o600, "only the account reads it")
        check(codex_effort._toml(path) == {codex_effort.KEY: "high"}, path.read_text())
        # What Codex keeps in it stays, through a start on the same level and one on another.
        with path.open("a", encoding="utf-8") as handle:
            handle.write(f'\n[tui]\ntheme = "dark"\n{codex_effort.KEY} = "kept"\n')
        codex_effort.write_profile(home, "porter-ops:0.0", "high")
        other = codex_effort.write_profile(home, "porter-ops-high:0.0", "low")
        again = codex_effort.write_profile(home, "porter-ops:0.0", "low")
        check(profiles(home) == sorted([other, again]), f"one file for each pane: {profiles(home)}")
        check(codex_effort._toml(home / f"{again}.config.toml")
              == {codex_effort.KEY: "low", "tui": {"theme": "dark", codex_effort.KEY: "kept"}}, "only the level changed")
        check(codex_effort._toml(home / f"{other}.config.toml") == {codex_effort.KEY: "low"}, "the other pane's is its own")
        check(sorted(p.name for p in home.iterdir()) == sorted(f"{n}.config.toml" for n in (other, again)), "nothing else is left")
        # Panes whose names begin alike, and two whose names come out the same.
        for pane, level in (("a", "high"), ("a-b", "low"), ("a", "low")):
            codex_effort.write_profile(home, pane, level)
        check({"switchyard-a-low", "switchyard-a-b-low"} <= set(profiles(home)), f"another pane's file stays: {profiles(home)}")
        check("a-b" in raised(lambda: codex_effort.write_profile(home, "a.b", "low")), "and is not shared")
        # A file that is not ours is never touched, though its name is the one we would use.
        foreign = home / "switchyard-porter-app-0-0-high.config.toml"
        foreign.write_text("x = 1\n")
        check("not the one Switchyard writes" in raised(lambda: codex_effort.write_profile(home, "porter-app:0.0", "high")), "refused")
        check(foreign.read_text() == "x = 1\n", "and left as it was")
        foreign.unlink()
        target = home / "elsewhere"
        target.write_text(codex_effort.MARK.format(pane="porter-app:0.0") + "\n")
        foreign.symlink_to(target)
        check(raised(lambda: codex_effort.write_profile(home, "porter-app:0.0", "high")) != "" and foreign.is_symlink(), "nor a link")
        odd = 'x = """\nmodel_reasoning_effort = 1\n"""\n'
        check(raised(lambda: codex_effort.profile_text(odd, "p", "high")) != "", "nothing but the effort may change")


def test_the_shared_answers_about_trust_win() -> None:
    old = ('model_reasoning_effort = "low"\n[hooks.state."/h:stop:0:0"]\ntrusted_hash = "old"\nenabled = false\n'
           '[hooks.state."/own:stop:0:0"]\ntrusted_hash = "own"\n[projects."/a"]\ntrust_level = "untrusted"\n'
           '[projects."/b"]\ntrust_level = "trusted"\n[tui]\ntrusted_hash = "x"\n')
    shared = {"hooks": {"state": {"/h:stop:0:0": {"trusted_hash": "new"}}}, "projects": {"/a": {"trust_level": "trusted"}}}
    refused = raised(lambda: codex_effort.profile_text(old, "p", "high", shared))
    check(refused == "", refused)
    got = tomllib.loads(codex_effort.profile_text(old, "p", "high", shared))
    check(got == {codex_effort.KEY: "high", "tui": {"trusted_hash": "x"},
                  "hooks": {"state": {"/h:stop:0:0": {"enabled": False}, "/own:stop:0:0": {"trusted_hash": "own"}}},
                  "projects": {"/a": {}, "/b": {"trust_level": "trusted"}}}, f"only what the shared config answers goes: {got}")
    inline = 'hooks = { state = { "/h:stop:0:0" = { trusted_hash = "old" } } }\n'
    check(raised(lambda: codex_effort.profile_text(inline, "p", "high", shared)) != "", "an answer it cannot take out")


def test_when_a_profile_would_not_do() -> None:
    with tempfile.TemporaryDirectory(prefix="syrd1147-when.") as raw:
        root = Path(raw)
        home, work = root / ".codex", root / "repo" / "sub"
        home.mkdir()
        work.mkdir(parents=True)
        words = ["codex", "-c", CONFIG_FORM.format("high"), "hi"]

        def start(given=words, cwd=work, help_text=PROFILE_HELP):
            return codex_effort.started_with(given, pane="porter-ops", help_text=help_text, environ={"HOME": str(root)}, cwd=cwd)

        trusted = f'[projects."{root}/repo"]\ntrust_level = "trusted"\n[projects."{work}"]\ntrust_level = "untrusted"\n'
        (home / "config.toml").write_text(trusted)
        def refusal(**more) -> str:
            return raised(lambda: check("--profile" in start(**more), f"a profile, or a reason: {more}"))

        with mock.patch.object(codex_effort.os, "geteuid", return_value=os.geteuid() + 1):
            check("never by root" in raised(start), "nor does another account")
        check(profiles(home) == [], "nothing was written")
        (home / "config.toml").write_text('model_reasoning_effort = "medium"\n' + trusted)
        check(refusal() == "", "the shared default is no obstacle")
        check(start() == ["codex", "--profile", "switchyard-porter-ops-high", "hi"], "the profile stands where -c stood")
        for folder in (work, root / "repo"):
            (folder / ".codex").mkdir()
            (folder / ".codex/config.toml").write_text('model = "x"\n')
            check(refusal() == "", "a project that sets no effort is no obstacle")
            (folder / ".codex/config.toml").write_text('model_reasoning_effort = "low"\n')
            check("outranks" in raised(start), f"a project that does is: {folder}")
            check("outranks" in raised(lambda: start([*words, "-C", str(work)], cwd=root)), "in the directory Codex works in")
            shutil.rmtree(folder / ".codex")
        # Trust: for the folder itself, or for the root of the ordinary checkout it belongs to.
        other = root / "other"
        other.mkdir()
        check(refusal(cwd=other) == "", "outside git Codex does not ask")
        (root / "repo/.git/worktrees/w").mkdir(parents=True)
        (home / "config.toml").rename(home / "kept")
        check("trust" in raised(start), "no config at all, so it would ask")
        (home / "config.toml").write_text(f'[projects."{root}"]\ntrust_level = "trusted"\n')
        check("trust" in raised(start), "a folder above the checkout does not count")
        (home / "config.toml").write_text(f'[projects."{root}/repo"]\ntrust_level = "trusted"\n')
        check(refusal() == "", "a checkout's root does, for a folder in it")
        (root / "repo/.git/worktrees/w/commondir").write_text("../..\n")
        (other / ".git").write_text(f"gitdir: {root}/repo/.git/worktrees/w\n")
        check(refusal(cwd=other) == "", "and for a linked worktree of it")
        (root / "repo/.git").rename(root / "repo/control.git")
        (other / ".git").write_text(f"gitdir: {root}/repo/control.git/worktrees/w\n")
        check("trust" in raised(lambda: start(cwd=other)), "but nothing around a bare repository does")
        (home / "kept").rename(home / "config.toml")
        # Hooks: each one of the account's as it is now, approved in the shared config.
        hooks = home / "hooks.json"
        hooks.write_text(json.dumps({"hooks": {event: [{"hooks": [{"type": "command", "command": "/bin/x"}]}] for event in ("Stop", "SessionStart")}}))
        entries = codex_hook_trust.codex_command_hook_trust_entries(root)
        kept = (home / "config.toml").read_text()
        check("/hooks" in raised(start), "hooks nobody approved")
        (home / "config.toml").write_text(kept + codex_hook_trust.render_codex_hook_trust_records(entries[:1], include_parent_header=True))
        check("/hooks" in raised(start), "one of two approved")
        (home / "config.toml").write_text(kept + codex_hook_trust.render_codex_hook_trust_records(entries, include_parent_header=True))
        check(refusal() == "", "all approved")
        hooks.write_text(hooks.read_text().replace("/bin/x", "/bin/y"))
        check("/hooks" in raised(start), "and changed since")
        hooks.unlink()
        check("not an effort level" in raised(lambda: start(["codex", "-c", 'model_reasoning_effort="a b"'])), "an odd level")


def test_root_writes_no_profile_even_in_a_home_of_its_own() -> None:
    if shutil.which("unshare") is None:
        print("codex_pane_effort_test: unshare not installed here; the root check is NOT run")
        return
    with tempfile.TemporaryDirectory(prefix="syrd1147-root.") as raw:
        root = Path(raw)
        (root / ".codex").mkdir()
        program = root / "codex"
        program.write_text(f"#!/bin/sh\ncase \"$1\" in --help) cat <<'EOT'\n{PROFILE_HELP}\nEOT\n;; *) echo \"ran as $(id -u): $*\";; esac\n")
        program.chmod(0o755)
        start = codex_effort.pane_command("p", [str(program), "-c", CONFIG_FORM.format("high")], python=sys.executable)
        for namespace, uid, form in ((["unshare", "--user", "--map-root-user"], 0, "-c "), ([], os.getuid(), "--profile ")):
            done = subprocess.run([*namespace, *start], cwd=root, env={"HOME": str(root), "PATH": os.environ["PATH"]},
                                  capture_output=True, text=True, timeout=60)
            check(done.stdout.startswith(f"ran as {uid}: {form}"), f"{done.stdout} {done.stderr}")
            check(bool(profiles(root / ".codex")) == (uid != 0), f"as {uid}: {profiles(root / '.codex')}")


def test_the_level_is_read_from_the_process() -> None:
    for argv, level in (
        (["codex", "resume", "s", "--profile", "switchyard-porter-ops-high-0-0-xhigh"], "xhigh"),
        (["codex", "--profile=switchyard-porter-ops-low"], "low"),
        (["codex", "-p", "switchyard-porter-ops-low"], "low"),
        (["codex", "--profile", "work-high"], None),
        (["codex", "--profile", "switchyard-porter-ops-high", "-c", CONFIG_FORM.format("low")], "low"),
        (["codex"], None),
    ):
        with tempfile.TemporaryDirectory(prefix="syrd1147-proc.") as raw:
            (Path(raw) / "7").mkdir()
            (Path(raw) / "7/cmdline").write_bytes("\0".join(argv).encode() + b"\0")
            check(listener_health.effort_of(7, proc=Path(raw)) == level, f"{argv}: {level}")


# --- the installed Codex ---------------------------------------------------------------------------

#: The caller keeps its own uid in there: root writes no profile.
NAMESPACE = ["unshare", "--user", "--map-current-user", "--keep-caps", "--net", "--pid", "--fork", "--kill-child", "--mount-proc"]


def test_the_installed_codex() -> None:
    missing = [name for name in ("codex", "tmux", "ip", "unshare", "git") if shutil.which(name) is None]
    if missing:
        print(f"codex_pane_effort_test: {', '.join(missing)} not installed here; real-Codex check NOT run")
        return
    def run(mode: str) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory(prefix="s1147.") as raw:
            return subprocess.run([*NAMESPACE, sys.executable, str(Path(__file__).resolve()), mode, raw],
                                  capture_output=True, text=True, timeout=600)

    with ThreadPoolExecutor() as pool:
        for done in pool.map(run, (INSIDE, INSIDE_HOOKS)):
            check(done.returncode == 0, f"the check in the namespaces:\n{done.stdout[-4000:]}\n{done.stderr[-4000:]}")
            print(done.stdout.strip())
            global CHECKS
            CHECKS += int(done.stdout.split("inside: ")[1].split()[0])


def tmux(*words: str) -> str:
    return subprocess.run(["tmux", "-L", "s1147", *words], capture_output=True, text=True, timeout=60).stdout


def requests_with(prompt: str) -> list[dict]:
    """The requests of the pane whose last prompt was `prompt`."""
    return [body for body in list(ModelService.requests) if prompt in json.dumps((body.get("input") or [])[-1:])]


TRUST, HOOKS = "Trust this folder?", "Hooks need review"
#: What Codex may ask as it starts, and the keys that say yes.
QUESTIONS = {TRUST: ["Enter"], HOOKS: ["Down", "Enter"]}


class Pane:
    """One Codex, started by the launcher's own command; what it sent, warned of, and ran as."""

    def __init__(self, role, prompt: str, *, resume: str = "", question: str = "", keep: bool = False) -> None:
        sessions = Path(os.environ["HOME"]) / f"sessions-{prompt}"
        sessions.mkdir()
        if resume:
            (sessions / tl.session_file_name(role.target)).write_text(
                json.dumps({"target": role.target, "session_id": resume}), encoding="utf-8")
        command = tl.cli_command_for_role(role, session_dir=sessions, resume=bool(resume))
        check(("resume" in command) == bool(resume), f"{prompt}: {command}")
        tmux("new-session", "-d", "-s", prompt, "-x", "200", "-y", "50", "-c", role.workdir,
             shlex.join([*command, prompt]) + "; sleep 600")
        end = time.monotonic() + 45
        self.asked = set()
        while time.monotonic() < end and not requests_with(prompt):
            screen = tmux("capture-pane", "-p", "-t", prompt)
            for asked, keys in QUESTIONS.items():
                if asked in screen:
                    self.asked.add(asked)
                    if asked == question:  # again until it goes: a key pressed as the question is drawn can be lost
                        tmux("send-keys", "-t", prompt, *keys)
                    else:
                        end = 0
            time.sleep(0.5)
        check(self.asked == ({question} if question else set()), f"{prompt}: Codex asks {question or 'nothing'}: {self.asked}")
        self.sent = {(body.get("reasoning") or {}).get("effort") for body in requests_with(prompt)}
        self.argv, self.effort = [], None
        for entry in Path("/proc").iterdir():
            try:
                argv = (entry / "cmdline").read_bytes().decode().split("\0")[:-1] if entry.name.isdigit() else []
            except OSError:
                continue
            if argv[:1] == ["codex"] and argv[-1] == prompt:
                # A child it has just forked has the same command line, and may be gone by the second read.
                self.argv, self.effort = argv, listener_health.effort_of(int(entry.name)) or self.effort
        self.detail = f"{prompt}: sent {self.sent}, ran {self.argv}"
        if keep:
            return
        time.sleep(1)
        self.warnings = ""
        tmux("send-keys", "-t", prompt, "F2")
        for _ in range(3):  # each warning in turn; the last one stays
            time.sleep(1)
            self.warnings += "\n".join(filter(str.strip, tmux("capture-pane", "-p", "-t", prompt).splitlines())) + "\n"
            tmux("send-keys", "-t", prompt, "Right")
        self.detail += f"\n{self.warnings[-1500:]}"
        tmux("kill-session", "-t", prompt)


def signed_in_home(root: Path, *trusted: Path) -> str:
    """A Codex home under `root` with the stand-in service, this process's from here on; its config.toml."""
    subprocess.run(["ip", "link", "set", "lo", "up"], check=True)
    server = ThreadingHTTPServer(("127.0.0.1", 0), ModelService)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    codex_home = root / "home" / ".codex"
    codex_home.mkdir(parents=True)
    shared = ('model = "gpt-6-sol"\nmodel_provider = "standin"\nmodel_reasoning_effort = "medium"\n'
              'check_for_update_on_startup = false\n'
              f'[model_providers.standin]\nname = "standin"\nbase_url = "http://127.0.0.1:{server.server_port}/v1"\n'
              'wire_api = "responses"\nenv_key = "STANDIN_KEY"\n'
              + "".join(f'[projects."{folder}"]\ntrust_level = "trusted"\n' for folder in trusted))
    (codex_home / "config.toml").write_text(shared)
    os.environ.update(HOME=str(root / "home"), CODEX_HOME=str(codex_home), STANDIN_KEY="not-a-key", TMUX_TMPDIR=str(root),
                      TERM="xterm-256color", SHELL="/bin/sh")
    os.environ.pop("TMUX", None)
    subprocess.run(["codex", "login", "--with-api-key"], input="sk-offline-not-a-key\n", text=True,
                   capture_output=True, timeout=60, check=True)
    tmux("new-session", "-d", "-s", "keep", "sleep 900")
    return shared


def inside_hooks(root: Path) -> None:
    """An approval of the account's hooks counts for every role, whichever pane gave it (Audit on 18c80e88)."""
    work, codex_home = root / "work", root / "home/.codex"
    work.mkdir()
    subprocess.run(["git", "init", "-q", str(work)], check=True)
    signed_in_home(root, work)

    def install(version: str) -> None:
        (codex_home / "hooks.json").write_text(json.dumps({"hooks": {event: [{"hooks": [
            {"type": "command", "command": f"/bin/true {version}"}]}] for event in ("SessionStart", "Stop")}}))

    one, two, three = (load_role(root, name, effort=level) for name, level in (("one", "high"), ("two", "low"), ("three", "high")))
    yolo = load_role(root, "yolo", effort="high", yolo=True)

    def report() -> list:
        return pane_hooks.stale_codex_hook_trust_for_roles([one, two], owner_home=root / "home")

    def enter(pane: str, text: str) -> None:
        tmux("send-keys", "-t", pane, "-l", text)
        time.sleep(0.7)
        tmux("send-keys", "-t", pane, "Enter")

    def approve_in(pane: str) -> None:
        end = time.monotonic() + 30
        enter(pane, "/hooks")
        while "trust all" not in (screen := tmux("capture-pane", "-p", "-t", pane)) and time.monotonic() < end:
            time.sleep(0.3)
        check("trust all" in screen, f"/hooks in {pane} shows hooks to approve: {screen}")
        while "trust all" in screen and time.monotonic() < end:
            tmux("send-keys", "-t", pane, "t")
            time.sleep(0.7)
            screen = tmux("capture-pane", "-p", "-t", pane)
        check("trust all" not in screen, f"/hooks in {pane} takes the approval: {screen}")

    def on_profile(pane: Pane, level: str) -> None:
        check(pane.sent == {level} and "--profile" in pane.argv, f"on its profile, with its level: {pane.detail}")

    install("v1")
    check(len(report()) == 2, "new hooks wait for approval")
    first = Pane(one, "one-asked", question=HOOKS)
    check(first.sent == {"high"} and "-c" in first.argv, f"a pane that asks about them has no profile: {first.detail}")
    check(report() == [], "its answer at the start is the project's")
    on_profile(Pane(two, "two-runs", keep=True), "low")  # and another role is not asked

    # The hooks change under a pane that runs on a profile. A running Codex reads them again at `/clear` or `/new`, and
    # only `/hooks` shows that they wait: the approval stays with that pane, and the report says so.
    install("v2")
    enter("two-runs", "/clear")
    time.sleep(3)
    approve_in("two-runs")
    left = report()
    said = pane_hooks._format_codex_hook_trust_report(left, owner_user="owner")
    check(len(left) == 2 and "restarted since the hooks changed" in said and "already running keeps the approval" in said, said)
    check("trusted_hash" in next(codex_home.glob("switchyard-porter-two-*")).read_text(), "the approval is in its profile")
    tmux("kill-session", "-t", "two-runs")
    again = Pane(two, "two-again", question=HOOKS)
    check(again.sent == {"low"} and "-c" in again.argv, f"restarted, it asks for the project: {again.detail}")
    check(report() == [], "and that answer counts for all")
    on_profile(Pane(three, "three-runs"), "high")

    # Approved with /hooks in a pane started since; the older approval in the second role's profile does not outrank it.
    install("v3")
    check(Pane(yolo, "yolo", keep=True).sent == {"high"}, "a role that bypasses hook trust is not asked")
    approve_in("yolo")
    check(report() == [], "/hooks in a pane started since the change is the project's answer")
    with ThreadPoolExecutor() as pool:
        for pane, level in ((pool.submit(Pane, two, "two-last"), "low"), (pool.submit(Pane, three, "three-last"), "high")):
            on_profile(pane.result(), level)
    tmux("kill-server")
    print(f"codex_pane_effort_test hooks inside: {CHECKS} checks against {shutil.which('codex')}")


def inside(root: Path) -> None:
    home, work, project, linked = root / "home", root / "work", root / "project", root / "linked"
    codex_home = home / ".codex"
    fresh = root / "fresh"
    fresh.mkdir()
    (work / "sub").mkdir(parents=True)
    for folder in (work, fresh):
        subprocess.run(["git", "init", "-q", str(folder)], check=True)
    (project / ".codex").mkdir(parents=True)
    (project / ".codex/config.toml").write_text('model_reasoning_effort = "minimal"\n')
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-C", str(project)]
    for words in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "x"], ["worktree", "add", "-q", str(linked)]):
        subprocess.run([*git, *words], check=True, capture_output=True)
    shared = signed_in_home(root, work, project, linked)
    (codex_home / "mine.config.toml").write_text('model_verbosity = "low"\n')
    ops, app = load_role(root, "ops", effort="high"), load_role(root, "app", effort="low")
    claude = load_role(root, "main", effort="medium", cli="claude", model="claude-opus-5-5")
    switched = provider_fallback_switch.override_role_config(claude, runtime="codex", model="gpt-6-sol", effort="xhigh")

    with ThreadPoolExecutor() as pool:
        first = {name: pool.submit(Pane, role, name) for name, role in (
            ("start-ops", ops), ("start-app", app), ("switched", switched),
            ("in-project", load_role(root, "p", effort="high", workdir=str(project))),
            ("in-linked", load_role(root, "l", effort="high", workdir=str(linked))),
            ("own-profile", load_role(root, "o", effort="high", extra_args=["--profile", "mine"])),
        )}
        panes = {name: pane.result() for name, pane in first.items()}
    # Alone: panes that start together each rewrite config.toml, and one could lose the answer of another.
    panes["trust-asked"] = Pane(load_role(root, "t", effort="high", workdir=str(fresh)), "trust-asked", question=TRUST)
    made = {name: next((path.stem[-36:] for path in (codex_home / "sessions").rglob("*.jsonl") if f'"{name}"' in path.read_text()), "")
            for name in ("start-ops", "start-app")}
    # A session is resumed on the level the role has now, not the one it was started on.
    with ThreadPoolExecutor() as pool:
        second = {"resume-ops": pool.submit(Pane, load_role(root, "ops", effort="xhigh"), "resume-ops", resume=made["start-ops"]),
                  "resume-app": pool.submit(Pane, app, "resume-app", resume=made["start-app"]),
                  "trust-known": pool.submit(Pane, load_role(root, "t", effort="high", workdir=str(fresh)), "trust-known"),
                  "in-subfolder": pool.submit(Pane, load_role(root, "s", effort="high", workdir=str(work / "sub")), "in-subfolder")}
        panes.update({name: pane.result() for name, pane in second.items()})
    tmux("kill-server")

    # A linked worktree is not under its main checkout's settings, so a profile does there.
    for name, level in (("in-linked", "high"), ("in-subfolder", "high"), ("trust-known", "high"), ("start-ops", "high"), ("start-app", "low"), ("switched", "xhigh"), ("resume-ops", "xhigh"), ("resume-app", "low")):
        pane = panes[name]
        check(pane.sent == {level}, f"{name} sends {level}: {pane.detail}")
        check("Warnings" in pane.warnings and "deprecated" not in pane.warnings, f"{name}: no deprecation warning: {pane.detail}")
        check("--profile" in pane.argv and "-c" not in pane.argv, f"{name}: {pane.argv}")
        check(pane.effort == level, f"{name}: the running process says {pane.effort}")
    for name in ("in-project", "own-profile", "trust-asked"):
        pane = panes[name]
        check(pane.sent == {"high"} and pane.effort == "high", f"{name} still sends the role's level: {pane.detail}")
        check(CONFIG_FORM.format("high") in pane.argv, f"{name} keeps -c: {pane.argv}")
        check("deprecated" in pane.warnings, f"{name}: the warning this suite looks for is on the screen: {pane.detail}")
    check(f'"{fresh}"' in (codex_home / "config.toml").read_text(), "the answer to the trust question is in the shared config")
    check(len([name for name in profiles(codex_home) if "-ops-" in name]) == 1, f"one file for each pane: {profiles(codex_home)}")
    check((codex_home / "config.toml").read_text().startswith(shared.split("[projects.")[0]), "the shared settings are as they were")
    print(f"codex_pane_effort_test inside: {CHECKS} checks against {shutil.which('codex')}")


def main() -> int:
    if sys.argv[1:2] == [INSIDE]:
        inside(Path(sys.argv[2]))
        return 0
    if sys.argv[1:2] == [INSIDE_HOOKS]:
        inside_hooks(Path(sys.argv[2]))
        return 0
    for name, value in sorted(globals().items()):
        if name.startswith("test_") and callable(value):
            value()
    print(f"codex_pane_effort_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    # The namespace modes are inside the parent's run; only the parent starts one (SYRD-1270).
    inside_run = sys.argv[1:2] in ([INSIDE], [INSIDE_HOOKS])
    raise SystemExit(main() if inside_run else fixture_processes.owned_main(main))
