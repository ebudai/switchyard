#!/usr/bin/env python3
"""SYRD-1094: a project in its own VM is not stopped by a restart that could not start it again.

On sapi (2026-12-23) `switchyard vm-restart sapi` restarted the VM and then refused to start the project: six roles
were configured for `claude-opus-5-6` and their conversations last ran `claude-opus-5-5`, though their panes had been
started with `--model claude-opus-5-6`.

- **A pane started on the configured model is that choice.** The real start writes what it was given into the pane's
  launch log, and the drift check reads it: no drift, unless the latest launch is older than the turn, gave something
  else, was not Claude, or `/model` or `/effort` was typed in the pane since. `_start_role_session`, `role_model_drift`.
- **Asked before anything stops.** `switchyard start <slug> --check` changes nothing and says why a start would be
  refused, with commands that work from the host. The VM runner asks it before it detaches a tab or stops a pane, for
  `restart`, `vm-restart` and `vm-upgrade`; a host tenant's `restart` asks it before its stop; the control bridge has
  the verb. A guest too old to answer is said, and the restart goes on.
- **The reason said is the real one:** the missing panes rule is named only when sudo would ask for a password.
- **From the host:** `attach` goes into the VM; the role commands of a project created there name the command that
  does the work; `status` no longer reads the archived copy as a stopped project.

The host's sudo, ssh, the guest's helpers and tmux are stand-ins; no provider, board or unit is reached.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import time
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.dont_write_bytecode = True
sys.path[:0] = [str(SCRIPTS), str(ROOT), str(ROOT / "tests")]
import project_vm_attach as attach  # noqa: E402
import project_vm_lifecycle_test as life  # noqa: E402  - its host, VM and guest stand-ins
from scripts import (archived_copy, command_crossing, project_status, project_vm_panes as panes,  # noqa: E402
                     resume_history, role_model_selection as selection, switchyard_dispatch,
                     team_launcher as launcher, tenant_control_helper, tenant_placement, tenant_restart, vm_placement)

CHECKS = 0
SLUG = life.SLUG
ME = life.ME
CONFIGURED, RAN = "claude-opus-5-6", "claude-opus-5-5"


def check(condition: object, detail: object) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


Patched = life.Patched


def stamp(at: float) -> str:
    return datetime.fromtimestamp(at, timezone.utc).isoformat().replace("+00:00", "Z")


# --- a tenant with a conversation that last ran another model ----------------------------------------------------------


class Tenant:
    """One Claude role configured for CONFIGURED whose conversation's last turn, an hour ago, ran RAN on high."""

    def __init__(self, tmp: Path, *, effort: str = "high", roles=("designer",)) -> None:
        self.tmp, self.ran_at = tmp, time.time() - 3600
        home = tmp / "home"
        self.provision = tmp / "provision"
        self.config_path = self.provision / "otto.json"
        self.provision.mkdir(parents=True)
        (self.provision / "otto-konsole-layout.json").write_text(json.dumps(launcher._new_project_layout_payload(2)))
        entries = []
        for slot, name in enumerate(roles):
            (home / "worktrees" / name).mkdir(parents=True)
            entries.append({"cli": ["claude"], "live_commands": ["claude"], "role": name, "slot": slot, "yolo": True,
                            "model": CONFIGURED, "effort": effort, "target": f"otto-{name}:0.0",
                            "tmux_session": f"otto-{name}", "workdir": str(home / "worktrees" / name)})
        self.config_path.write_text(json.dumps({
            "project": "otto", "layout": "otto-konsole-layout.json", "roles": entries,
            "run_as_user": launcher.current_user_name(), "session_dir": str(tmp / "sessions"),
            "role_state_isolation": True, "desktop_access": {"mode": "headless"}}))
        self.config = launcher.load_project_config("otto", self.config_path)
        self.role = self.config.roles[0]
        self.store = launcher.role_session_dir(self.config, self.role)
        for role in self.config.roles:
            store = launcher.role_session_dir(self.config, role)
            store.mkdir(parents=True, exist_ok=True)
            transcript = tmp / f"{role.role}.jsonl"
            (store / launcher.session_file_name(role.target)).write_text(json.dumps({
                "target": role.target, "session_id": role.role, "source": "claude.SessionStart",
                "payload": {"session_id": role.role, "transcript_path": str(transcript)}}))
            transcript.write_text(json.dumps({"type": "user", "cwd": role.workdir,
                                              "message": {"role": "user", "content": "hi"},
                                              "timestamp": stamp(self.ran_at - 5)}) + "\n"
                                  + json.dumps({"type": "assistant", "effort": "high", "timestamp": stamp(self.ran_at),
                                                "message": {"model": RAN, "role": "assistant"}}) + "\n")
        self.transcript = tmp / f"{self.role.role}.jsonl"
        self.log = launcher.role_session_dir(self.config, self.role) / "otto-designer_0.0.resume.log"

    def drift(self) -> list[str]:
        return [item.describe().split(" (last turn")[0]
                for item in selection.role_model_drift(self.config, config_path=self.config_path)]

    def launched(self, *, ago: float = 60, model: str = CONFIGURED, effort: str = "high", cli: str = "claude",
                 event: str = "resumed", by: str = "launcher", saved: dict | None | str = "now") -> None:
        entry = {"by": by, "event": event, "time": time.time() - ago, "cli": cli, "model": model, "effort": effort,
                 "saved": resume_history.saved_picks(self.store) if saved == "now" else saved}
        with open(self.log, "a") as log:
            log.write(json.dumps(entry) + "\n")

    def settings(self, content: object) -> None:
        """The account's Claude settings, as the CLI writes them."""
        path = self.tmp / "home" / ".claude" / "settings.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content if isinstance(content, str) else json.dumps(content))

    def typed(self, content: str, *, ago: float, kind: str = "user") -> None:
        with open(self.transcript, "a") as log:
            log.write(json.dumps({"type": kind, "timestamp": stamp(time.time() - ago),
                                  "message": {"role": "user", "content": content}}) + "\n")


def tenant_case(run, **kwargs) -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        tmp = Path(name)
        saved = os.environ.get("HOME")
        os.environ["HOME"] = str(tmp / "home")
        try:
            run(Tenant(tmp, **kwargs))
        finally:
            os.environ["HOME"] = saved or ""


DRIFT = [f"designer: model {CONFIGURED} is configured, its session last ran {RAN}"]


def test_the_real_start_records_what_the_pane_was_given_and_it_is_no_drift() -> None:
    def case(tenant: Tenant) -> None:
        check(tenant.drift() == DRIFT, f"a role never started on the configured model is drift: {tenant.drift()}")
        started: list[list[str]] = []

        def runner(args, **_kwargs):
            started.append([str(a) for a in args])
            return subprocess.CompletedProcess(args, 0, "", "")

        tenant.settings({"model": "opus"})
        with Patched(launcher, _resume_launch_status=lambda role, **_k: launcher.RESUME_LAUNCH_VERIFIED,
                     _resume_preflight_allows_attempt=lambda *_a, **_k: (True, ""),
                     configure_tmux_session_options=lambda *_a, **_k: 0), redirect_stderr(io.StringIO()):
            code = launcher._start_role_session(tenant.role, session_dir=tenant.store,
                                                pane_state_dir=tenant.tmp / "state", prefer_resume=True,
                                                seed_source="team_launcher.start", runner=runner)
        entry = json.loads(tenant.log.read_text().splitlines()[-1])
        check(code == 0 and any("new-session" in argv for argv in started)
              and (entry["event"], entry["cli"], entry["model"], entry["effort"])
              == ("resumed", "claude", CONFIGURED, "high"),
              f"the start's own log entry carries what the pane was given: {code} {entry}")
        check(entry.get("saved") == {"model": "opus"}, f"and what the account had saved: {entry}")
        check(tenant.drift() == [], f"a pane started on the configured model since its last turn is that choice, "
                                    f"with no turn yet: {tenant.drift()}")
        tenant.settings({"model": "fable"})
        check(tenant.drift() == DRIFT, f"a default saved in the pane after that start: {tenant.drift()}")

    tenant_case(case)


def test_only_the_latest_claude_launch_after_the_turn_counts() -> None:
    for kwargs, expected, said in (
            ({}, [], "the latest launch gave the configured model"),
            ({"event": "fresh_started"}, [], "a fresh start"),
            ({"event": "fallback_started"}, [], "a fresh start after a failed resume"),
            ({"event": "resume_unverified"}, [], "a resume not yet seen"),
            ({"model": "opus"}, DRIFT, "another name for another choice"),
            ({"model": RAN}, DRIFT, "the launch gave the model that ran"),
            ({"model": ""}, DRIFT, "the launch named no model"),
            ({"cli": "agy"}, DRIFT, "a fallback CLI's launch"),
            ({"ago": 7200}, DRIFT, "a launch older than the turn"),
            ({"event": "start_failed"}, DRIFT, "a start that did not happen"),
            ({"by": "hook"}, DRIFT, "not the launcher's entry")):
        def case(tenant: Tenant) -> None:
            tenant.launched(**kwargs)
            check(tenant.drift() == expected, f"{said} ({kwargs}): {tenant.drift()}")

        tenant_case(case)

    def latest(tenant: Tenant) -> None:
        tenant.launched(ago=600)
        tenant.launched(model=RAN, ago=60)
        check(tenant.drift() == DRIFT, f"the latest launch decides, not an earlier one: {tenant.drift()}")
        tenant.launched(event="preflight_refused", ago=1, model=RAN)
        tenant.launched(ago=1)
        tenant.launched(event="start_failed", ago=0, model=RAN)
        check(tenant.drift() == [], f"a later start that failed leaves the launch before it: {tenant.drift()}")
        tenant.launched(cli="agy", ago=0)
        check(tenant.drift() == DRIFT, f"a fallback CLI started since, so the Claude launch before it is not what the "
                                       f"pane ran last: {tenant.drift()}")

    tenant_case(latest)


def test_a_pick_made_inside_the_provider_is_still_held() -> None:
    for command in ("/model", "/effort"):
        def case(tenant: Tenant) -> None:
            tenant.launched(ago=600)
            tenant.typed(f"<command-name>{command}</command-name>\n<command-args></command-args>", ago=60)
            check(tenant.drift() == DRIFT, f"{command} typed since the launch: {tenant.drift()}")

        tenant_case(case)

    def before(tenant: Tenant) -> None:
        tenant.typed("<command-name>/model</command-name>", ago=1800)
        tenant.launched(ago=600)
        tenant.typed("please explain <command-name>/model</command-name>", ago=60)
        tenant.typed("<command-name>/clear</command-name>", ago=50)
        tenant.typed("<command-name>/model</command-name>", ago=40, kind="system")
        check(tenant.drift() == [], f"a pick before the launch, a quoted one and another command are no pick: "
                                    f"{tenant.drift()}")

    tenant_case(before)


#: As Claude Code 2.1.354 writes a command and what it printed (measured, SYRD-1094).
COMMAND = "<command-name>/{0}</command-name>\n            <command-message>{0}</command-message>\n            <command-args></command-args>"


def test_a_pick_made_in_config_is_held_and_another_change_there_is_not() -> None:
    for printed, expected, said in (
            ("Set model to \x1b[1mfable (claude-fable-5-2)\x1b[22m", DRIFT, "a model set in /config"),
            ("Set Verbose output to \x1b[1mon\x1b[22m\nSet model to \x1b[1mfable\x1b[22m", DRIFT,
             "a model set beside another setting"),
            ("Set effort level to low (saved as your default for new sessions)", DRIFT, "an effort set"),
            ("Set Verbose output to \x1b[1mon\x1b[22m", [], "another setting changed in /config"),
            ("Config dialog dismissed", [], "/config left alone")):
        def case(tenant: Tenant) -> None:
            tenant.launched(ago=600)
            tenant.typed(COMMAND.format("config"), ago=60)
            tenant.typed(f"<local-command-stdout>{printed}</local-command-stdout>", ago=60)
            check(tenant.drift() == expected, f"{said}: {tenant.drift()}")

        tenant_case(case)

    def quoted(tenant: Tenant) -> None:
        tenant.launched(ago=600)
        tenant.typed("what does `<local-command-stdout>Set model to opus` mean?", ago=60)
        tenant.typed("<local-command-stdout>Set model to fable</local-command-stdout>", ago=50, kind="system")
        with open(tenant.transcript, "a") as log:
            log.write(json.dumps({"type": "user", "isSidechain": True, "timestamp": stamp(time.time() - 40),
                                  "message": {"role": "user", "content": COMMAND.format("model")}}) + "\n")
        check(tenant.drift() == [], f"a quoted line, another kind of record and a subagent's are no pick: "
                                    f"{tenant.drift()}")

    tenant_case(quoted)


def test_a_default_saved_since_the_launch_is_held() -> None:
    # Alt+P writes nothing to the transcript: its pick is only in the account's saved default.
    for before, after, expected, said in (
            ({}, {"model": "fable"}, DRIFT, "a model saved"),
            ({"model": "opus"}, {"model": "fable"}, DRIFT, "another model saved"),
            ({"model": "opus"}, {}, DRIFT, "the saved model removed"),
            ({}, {"modelSettings": {CONFIGURED: {"effortLevel": "low"}}}, DRIFT, "an effort saved for a model"),
            ({}, {"effortLevel": "low"}, DRIFT, "an effort saved"),
            ({"model": "opus"}, {"model": "opus", "verbose": True, "hooks": {"Stop": []},
                                 "modelSettings": {CONFIGURED: {"other": 1}}}, [], "the file rewritten for else"),
            ({"model": "fable", "modelSettings": {RAN: {"effortLevel": "max"}}},
             {"model": "fable", "modelSettings": {RAN: {"effortLevel": "max"}}}, [], "a default saved long ago")):
        def case(tenant: Tenant) -> None:
            tenant.settings(before)
            tenant.launched()
            tenant.settings(after)
            check(tenant.drift() == expected, f"{said}: {tenant.drift()}")

        tenant_case(case)

    def unreadable(tenant: Tenant) -> None:
        tenant.launched(saved=None)
        check(tenant.drift() == DRIFT, f"a launch that could not read the settings says nothing: {tenant.drift()}")
        tenant.launched()
        check(tenant.drift() == [], f"no settings file is nothing saved: {tenant.drift()}")
        path = tenant.tmp / "home" / ".claude" / "settings.json"
        for content in ("not json", "[1]"):
            tenant.settings(content)
            check(tenant.drift() == DRIFT, f"settings that cannot be compared hold it ({content}): {tenant.drift()}")
        tenant.settings({})
        path.rename(tenant.tmp / "elsewhere.json")
        path.symlink_to(tenant.tmp / "elsewhere.json")
        check(resume_history.saved_picks(tenant.store) is None, "a settings file that is a link is not followed")
        path.unlink()
        os.mkfifo(path)
        check(resume_history.saved_picks(tenant.store) is None and tenant.drift() == DRIFT, "a pipe is not waited for")
        reader = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        writer = os.open(path, os.O_WRONLY)
        try:
            os.write(writer, b'{"model": "fable"}')
            check(resume_history.saved_picks(tenant.store) is None, "a pipe is not settings, whatever is in it")
        finally:
            os.close(writer)
            os.close(reader)

    tenant_case(unreadable)

    def before_this_release(tenant: Tenant) -> None:
        with open(tenant.log, "a") as log:
            log.write(json.dumps({"by": "launcher", "event": "resumed", "time": time.time(), "cli": "claude",
                                  "model": CONFIGURED, "effort": "high"}) + "\n")
        check(tenant.drift() == DRIFT, f"a launch that recorded no saved default: {tenant.drift()}")

    tenant_case(before_this_release)


CHANGED = "; the account's saved default changed since this role started, and another role's pick can be the reason"


def pane(tenant: Tenant, role: str, *, printed: str = "", ago: float = 60, command: str = "model") -> None:
    """`role`'s pane: started on the configured model, and, when `printed` is given, a command typed in it since."""
    store = launcher.role_session_dir(tenant.config, next(r for r in tenant.config.roles if r.role == role))
    with open(store / f"otto-{role}_0.0.resume.log", "a") as log:
        log.write(json.dumps({"by": "launcher", "event": "resumed", "time": time.time() - 600, "cli": "claude",
                              "model": CONFIGURED, "effort": "high",
                              "saved": resume_history.saved_picks(store)}) + "\n")
    if printed:
        with open(tenant.tmp / f"{role}.jsonl", "a") as log:
            for content in (COMMAND.format(command), f"<local-command-stdout>{printed}</local-command-stdout>"):
                log.write(json.dumps({"type": "user", "timestamp": stamp(time.time() - ago),
                                      "message": {"role": "user", "content": content}}) + "\n")


def test_a_pick_another_role_made_does_not_hold_the_rest() -> None:
    fable = {"model": "fable"}
    for printed, after, held, said in (
            ("Set model to `Fable 5.2` and saved as your default for new sessions", fable, False, "typed /model"),
            ("Set model to \x1b[1mfable (claude-fable-5-2)\x1b[22m", fable, False, "picked in /config"),
            ("Set model to \x1b[1mfable\x1b[22m", {"model": "fable[1m]"}, False, "a saved name with a variant"),
            ("Set model to `Fable 5.2` for this session only", fable, True, "a pick that saves nothing"),
            ("Set model to `Sonnet 5.6` and saved as your default for new sessions", fable, True, "another model"),
            ("Set Verbose output to on", fable, True, "no pick"),
            ("Set effort level to low (saved as your default for new sessions)",
             {"modelSettings": {CONFIGURED: {"effortLevel": "low"}}}, False, "an effort set"),
            ("Set effort level to low (saved as your default for new sessions)",
             {"modelSettings": {CONFIGURED: {"effortLevel": "max"}}}, True, "another effort"),
            ("Set model to `Opus 5.6` and saved as your default for new sessions with `medium` effort",
             {"model": "opus", "modelSettings": {CONFIGURED: {"effortLevel": "medium"}}}, False, "both at once"),
            ("Set model to `Fable 5.2` and saved as your default for new sessions",
             {"model": "fable", "effortLevel": "low"}, True, "one change of two accounted for"),
            ("Set effort level to low (saved as your default for new sessions)", {"model": "low"}, True,
             "an effort's line says nothing of a model")):
        def case(tenant: Tenant) -> None:
            tenant.settings({})
            pane(tenant, "designer")
            picked = printed != "Set Verbose output to on"
            pane(tenant, "main", printed=printed, command="model" if picked else "config")
            tenant.settings(after)
            drifts = {item.role: item for item in
                      selection.role_model_drift(tenant.config, config_path=tenant.config_path)}
            # main is held by its own command; with no pick anywhere, both are held over the default.
            check(("designer" in drifts) == held and (not held or drifts["designer"].default_changed)
                  and "main" in drifts and drifts["main"].default_changed == (not picked),
                  f"{said}: {[item.describe() for item in drifts.values()]}")

        tenant_case(case, roles=("designer", "main"))

    def before_the_start(tenant: Tenant) -> None:
        tenant.settings({})
        pane(tenant, "designer")
        pane(tenant, "main", printed="Set model to `Fable 5.2` and saved as your default for new sessions", ago=1800)
        tenant.settings(fable)
        check(any(item.startswith("designer:") for item in tenant.drift()),
              f"a pick made before this role started accounts for nothing: {tenant.drift()}")

    tenant_case(before_the_start, roles=("designer", "main"))

    def quoted(tenant: Tenant) -> None:
        tenant.settings({})
        pane(tenant, "designer")
        pane(tenant, "main")
        with open(tenant.tmp / "main.jsonl", "a") as log:
            log.write(json.dumps({"type": "user", "timestamp": stamp(time.time() - 60), "message": {
                "role": "user", "content": "why `<local-command-stdout>Set model to fable` here?"}}) + "\n")
        tenant.settings(fable)
        check(any(item.startswith("designer:") for item in tenant.drift()),
              f"a line another role only quotes accounts for nothing: {tenant.drift()}")

    tenant_case(quoted, roles=("designer", "main"))


def test_a_refusal_over_the_saved_default_alone_says_so_and_what_goes_on() -> None:
    def case(tenant: Tenant) -> None:
        tenant.settings({})
        pane(tenant, "designer")
        pane(tenant, "main")
        tenant.settings({"model": "fable"})
        said: list[str] = []
        code = launcher.check_start_command(tenant.config, config_path=tenant.config_path, print_func=said.append)
        check(code == 76 and said[0].startswith("switchyard: designer: ") and said[0].endswith(CHANGED)
              and said[1].endswith(CHANGED) and said[-1] ==
              "switchyard:   where only the saved default changed (designer, main) and nobody picked a model there, go "
              "on with the configuration: switchyard reconcile-role-models otto --role designer --role main "
              "--keep configured", said)
        command = said[-1].split("configuration: switchyard ")[1].split()
        roles = [command[i + 1] for i, word in enumerate(command) if word == "--role"]
        with redirect_stdout(io.StringIO()):
            selection.reconcile_role_models_command(
                tenant.config, config_path=tenant.config_path, roles=roles, keep="configured",
                runner=lambda argv, **_k: subprocess.CompletedProcess(argv, 1, "", ""))
        check(tenant.drift() == [], f"the printed command goes on: {tenant.drift()}")

    tenant_case(case, roles=("designer", "main"))

    def seen(tenant: Tenant) -> None:
        tenant.launched(ago=600)
        tenant.typed("<command-name>/model</command-name>", ago=60)
        said: list[str] = []
        launcher.check_start_command(tenant.config, config_path=tenant.config_path, print_func=said.append)
        check(not any("saved default" in line for line in said), f"a pick the transcript shows is said as one: {said}")

    tenant_case(seen)


def test_effort_follows_the_same_rule_and_a_later_turn_still_counts() -> None:
    def case(tenant: Tenant) -> None:
        tenant.launched(effort="medium")
        check(tenant.drift() == [], f"model and effort both given at the launch: {tenant.drift()}")

    tenant_case(case, effort="medium")

    def other(tenant: Tenant) -> None:
        tenant.launched(effort="high")
        check(tenant.drift() == ["designer: effort medium is configured, its session last ran high"],
              f"the launch gave another effort than the configured one: {tenant.drift()}")

    tenant_case(other, effort="medium")

    def later(tenant: Tenant) -> None:
        tenant.launched(ago=600)
        with open(tenant.transcript, "a") as log:
            log.write(json.dumps({"type": "assistant", "effort": "high", "timestamp": stamp(time.time() - 60),
                                  "message": {"model": RAN}}) + "\n")
        check(tenant.drift() == DRIFT, f"a turn after the launch on another model is a choice: {tenant.drift()}")

    tenant_case(later)


def test_the_log_is_read_as_a_tenants_file() -> None:
    def case(tenant: Tenant) -> None:
        tenant.launched()
        elsewhere = tenant.tmp / "elsewhere.log"
        tenant.log.rename(elsewhere)
        tenant.log.symlink_to(elsewhere)
        check(tenant.drift() == DRIFT, f"a log that is a link is not followed: {tenant.drift()}")
        tenant.log.unlink()
        os.mkfifo(tenant.log)
        check(tenant.drift() == DRIFT, f"a pipe there is not waited for: {tenant.drift()}")

    tenant_case(case)


# --- the question asked before anything stops --------------------------------------------------------------------------


def test_the_check_refuses_with_commands_that_work_where_they_are_read() -> None:
    def case(tenant: Tenant) -> None:
        for placed, command in ((False, "switchyard reconcile-role-models otto"),
                                (True, "switchyard vm otto -- sudo switchyard reconcile-role-models otto")):
            said: list[str] = []
            before = tenant.config_path.read_bytes()
            with Patched(vm_placement, vm_placed=lambda slug, placed=placed, **_k: placed and slug == "otto"):
                code = launcher.check_start_command(tenant.config, config_path=tenant.config_path,
                                                    print_func=said.append)
            where = " on the host" if placed else ""
            check(code == selection.START_REFUSED == 76 and tenant.config_path.read_bytes() == before
                  and DRIFT[0] in said[0] and DRIFT[0].replace("designer", "main") in said[1]
                  and "nothing was stopped" in said[2]
                  and said[3:] == [f"switchyard:   keep what each one ran last{where}: {command} --keep running",
                                   f"switchyard:   or put each back on its configuration{where}: {command} "
                                   "--keep configured",
                                   f"switchyard:   or keep a model picked since a role's last turn{where}: {command} "
                                   "--role <role> --model <model>"],
                  f"refused for every role, changing nothing (in a VM: {placed}): {code} {said}")
        for role in tenant.config.roles:
            with open(launcher.role_session_dir(tenant.config, role) / f"otto-{role.role}_0.0.resume.log", "a") as log:
                log.write(json.dumps({"by": "launcher", "event": "resumed", "time": time.time(), "cli": "claude",
                                      "model": CONFIGURED, "effort": "high", "saved": {}}) + "\n")
        said = []
        check(launcher.check_start_command(tenant.config, config_path=tenant.config_path, print_func=said.append) == 0
              and said == [], f"nothing to say when the start would go through: {said}")

    tenant_case(case, roles=("designer", "main"))


def dispatch(argv: list[str], *, moved: str = "", checked: int = 76, **patches):
    """`switchyard_main(argv)` with no project of this host's read: what it asked, started and printed."""
    did: list[str] = []
    entry = SimpleNamespace(slug="otto", config_path=Path("/nowhere/otto.json"))

    def note(name, result=None):
        return lambda *a, **k: (did.append(name), result)[1]

    replaced = {"_resolve_switchyard_project": lambda project: entry,
                "_load_switchyard_project_config_for_command": note("load", SimpleNamespace(project="otto")),
                "check_start_command": note("check", checked), "resume_tenant": note("resume", []),
                "launch_project": note("launch", 0), "prepare_project_desktop": lambda config: config,
                "present_project_board": note("present"), **patches}
    out = io.StringIO()
    with Patched(launcher, **replaced), Patched(tenant_placement, moved_to=lambda slug, registry_dir=None: moved), \
            Patched(archived_copy, refusal=lambda argv: ""), \
            Patched(panes, lifecycle=note("vm lifecycle", 0)), redirect_stdout(out):
        code = switchyard_dispatch.switchyard_main(argv)
    return code, did, out.getvalue()


def test_start_check_starts_nothing() -> None:
    code, did, _out = dispatch(["start", "otto", "--check"])
    check(code == 76 and did == ["load", "check"], f"`start <slug> --check` asks and starts nothing: {code} {did}")
    code, did, out = dispatch(["start", "otto", "--check"], moved="vm")
    check(code == 2 and did == [] and "switchyard restart otto" in out,
          f"on the host of a moved project it starts nothing in the VM either: {code} {did} {out}")
    code, did, _out = dispatch(["start", "otto"])
    check(code == 0 and "check" not in did and "launch" in did, f"a plain start is unchanged: {code} {did}")


def test_attach_that_crossed_goes_no_further_here() -> None:
    for crossed, did_here in ((1, []), (0, []), (None, ["load", "attach here"])):
        asked: list = []
        here: list[str] = []
        with Patched(panes, attach_in_vm=lambda selection, words, crossed=crossed: asked.append((selection, words))
                     or crossed):
            code, did, _out = dispatch(["attach", "otto", "designer", "--json"],
                                       switchyard_attach_command=lambda config, args: here.append("attach here") or 0)
        check(code == (crossed or 0) and did + here == did_here and asked == [("otto", ["designer", "--json"])],
              f"crossing answered {crossed}: {code} {did} {here} {asked}")


def test_a_host_tenants_restart_asks_before_its_stop() -> None:
    entry = SimpleNamespace(slug="otto")
    for checked, verbs, code in ((76, ["start --check"], 76), (0, ["start --check", "stop", "start"], 0),
                                 (2, ["start --check", "stop", "start"], 0), (1, ["start --check", "stop", "start"], 0)):
        ran: list[str] = []

        def run(argv, checked=checked):
            word = argv[1] + (" --check" if argv[-1] == "--check" else "")
            ran.append(word)
            return SimpleNamespace(returncode=checked if word == "start --check" else 0)

        out = io.StringIO()
        with Patched(launcher, _resolve_switchyard_project=lambda project: entry), \
                Patched(tenant_placement, moved_to=lambda slug, registry_dir=None: ""), redirect_stdout(out):
            got = tenant_restart.restart_command(["otto"], run=run)
        check(got == code and ran == verbs and ("could not check first" in out.getvalue()) == (checked in (1, 2)),
              f"check {checked}: a refusal stops nothing, an unanswered question is said and goes on: {got} {ran} "
              f"{out.getvalue()}")


# --- in the VM: asked before anything is detached or stopped -------------------------------------------------------------


HELPER = '''#!/bin/bash
echo "$1 $2" >> "$LIFE_TMP/helper.log"
if [ "$2" = start-check ]; then
  echo "why: the roles"
  exit "$(cat "$LIFE_TMP/check.exit" 2>/dev/null || echo 0)"
fi
echo "guest: $1 $2 done"
'''


def vm_stage(tmp: Path, check_exit: int) -> dict:
    env = life.stage(tmp)
    life.write(tmp / "helpers" / SLUG / "switchyard-tenant-control", HELPER, 0o755)
    (tmp / "check.exit").write_text(str(check_exit))
    return env


def test_the_runner_asks_before_it_detaches_or_stops_anything() -> None:
    constants = (selection.START_REFUSED, attach.START_REFUSED, panes.START_REFUSED)
    check(constants == (76, 76, 76), f"one status across the launcher, the runner and the host: {constants}")
    for verb in ("stop-panes", "restart"):
        for answer in (76, 0, 1):
            with tempfile.TemporaryDirectory(dir="/tmp") as name:
                tmp = Path(name)
                env = vm_stage(tmp, answer)
                ended: list[str] = []
                directory = tmp / "vmstate" / "vms" / SLUG
                info = json.loads((directory / "vm.json").read_text())
                seen = tmp / "stderr"
                with open(seen, "w") as handle, redirect_stderr(io.StringIO()) as local:
                    def run(argv, handle=handle, **kwargs):
                        kwargs.setdefault("stderr", handle)
                        return subprocess.run(argv, env={**os.environ, **env}, **kwargs)

                    saved = os.environ.get("PATH")
                    os.environ["PATH"] = env["PATH"]
                    try:
                        code = attach.lifecycle(directory, info, verb, run=run,
                                                end=lambda slug: ended.append(slug) or 1)
                    finally:
                        os.environ["PATH"] = saved
                log = tmp / "helper.log"
                asked = log.read_text().splitlines() if log.exists() else []
                said = seen.read_text() + local.getvalue()
                stops = ["stop"] if verb == "stop-panes" else ["stop", "start"]
                if answer == 76:
                    check(code == 76 and asked == [f"{SLUG} start-check"] and ended == []
                          and not (directory / "pane-present.at").exists() and "why: the roles" in said,
                          f"{verb} refused: nothing detached or stopped, and the reason shown: {code} {asked} {ended} "
                          f"{said}")
                else:
                    check(code == 0 and asked == [f"{SLUG} start-check", *[f"{SLUG} {s}" for s in stops]]
                          and ended == ([SLUG] if verb == "stop-panes" else []) and ("could not check first" in said) == (answer == 1)
                          and ("why: the roles" in said) == (answer == 1),
                          f"{verb}, answered {answer}: it goes on; only an unanswered question is shown: {code} "
                          f"{asked} {ended} {said}")


def test_a_question_that_did_not_reach_the_guest_does_not_hold_the_restart() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        directory = Path(name)
        scripts: list[str] = []

        def run(argv, **_kwargs):
            scripts.append(" ".join(argv))
            return SimpleNamespace(returncode=attach.SSH_LOST if len(scripts) == 1 else 0, stdout="", stderr="")

        with Patched(attach, ssh_argv=lambda directory, info, script, **_k: [script], vm_down=lambda *a, **k: False), \
                redirect_stderr(io.StringIO()):
            code = attach.lifecycle(directory, {"slug": SLUG}, "restart", run=run, end=lambda slug: 0)
        check(code == 0 and len(scripts) > 1 and "start-check" in scripts[0] and "start-check" not in scripts[1],
              f"ssh lost on the question: the restart goes on: {code} {scripts}")


def test_a_plain_stop_is_not_held_by_the_question() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        tmp = Path(name)
        env = vm_stage(tmp, 76)
        r = life.switchyard(tmp, env, "stop", SLUG, LIFE_SHOWING="1")
        check(r.exit == ["EXIT 0 []"] and r.helper == [f"{SLUG} stop"], f"`switchyard stop` stops: {r.exit} {r.helper}")


def test_restart_and_vm_restart_from_the_host_stop_nothing_and_say_why() -> None:
    for argv, showing in ((["restart", SLUG], "1"), (["restart", SLUG], "0"), (["vm-restart", SLUG], "1"),
                          (["vm-upgrade", SLUG], "1")):
        with tempfile.TemporaryDirectory(dir="/tmp") as name:
            tmp = Path(name)
            env = vm_stage(tmp, 76)
            r = life.switchyard(tmp, env, *argv, LIFE_SHOWING=showing)
            words = [call[-1] for call in r.sudo]
            expected = ["restart"] if argv[0] == "restart" and showing == "1" else ["stop-panes"]
            if argv[0].startswith("vm-"):
                expected = ["probe", *expected]  # the panes rule is asked about first, and is in place
            check(r.exit == ["EXIT 76 []"] and words == expected and r.helper == [f"{SLUG} start-check"]
                  and "WINDOW" not in r.out and "CLOSED" not in r.out and "--desktop-user" not in r.out
                  and "was not stopped: its start would be refused" in r.out
                  and ("nothing else was run, and its VM was not restarted" in r.out) == argv[0].startswith("vm-")
                  and "did not stop" not in r.out
                  and "why: the roles" in r.err,
                  f"{argv} (window {showing}): nothing stopped, restarted or opened, and the reason given: {r.exit} "
                  f"{words} {r.helper} {r.out} {r.err}")


# --- the closing message -----------------------------------------------------------------------------------------------


def test_the_missing_rule_is_named_only_when_sudo_would_ask() -> None:
    for rule, named in ((0, False), (1, True)):
        calls: list[list[str]] = []

        def run(argv, rule=rule, **_kwargs):
            calls.append(list(argv))
            return SimpleNamespace(returncode=rule if argv[-1] == "probe" else 1, stdout="", stderr=panes.SUDO_ASKS if rule else "")

        for act in (lambda say: panes._in_vm(SLUG, ME, "start", run=run, print_func=say),
                    lambda say: panes.open_windows(SLUG, run=run, print_func=say)):
            said: list[str] = []
            calls.clear()
            with Patched(launcher, untrusted_root_executable_reasons=lambda *a, **k: []), \
                    Patched(panes, vm_project=lambda slug: ME, showing=lambda slug, uid: 0), \
                    Patched(os, geteuid=lambda: 1000):
                act(said.append)
            last = said[-1]
            probe = calls[-1]
            check(probe[1:] == ["-n", "-u", ME, str(panes.RUNNER), "pane", SLUG, "probe"] and len(calls) == 2,
                  f"asks by running the pane word that does nothing, once, never the failed one again: {said} {calls}")
            if named:
                check("--desktop-user" in last and "status 1" in last,
                      f"sudo would ask: names the missing panes rule: {said} {probe}")
            else:
                check(len(said) == 1 and "--desktop-user" not in last and "status 1" not in last,
                      f"sudo runs it: leaves out the closing line so the VM's reason comes last: {said} {probe}")


# --- from the host -----------------------------------------------------------------------------------------------------


ATTACH_DRIVER = life.DRIVER.replace(
    "code = switchyard_dispatch.switchyard_main(sys.argv[1:])",
    "if os.environ.get('LIFE_STAYED'):\n"
    "    from scripts import tenant_placement\n"
    "    tenant_placement.moved_to = lambda slug, registry_dir=None: ''\n"
    "    tl._load_switchyard_project_config_for_command = lambda entry, argv: 'HERE'\n"
    "    tl.switchyard_attach_command = lambda config, args: print('LOCAL ' + config + ' ' + str(args.role)) or 0\n"
    "code = switchyard_dispatch.switchyard_main(sys.argv[1:])")


def shell(*command: str) -> list[str]:
    return ["-n", "-u", ME, str(panes.RUNNER), "pane", SLUG, "shell", "--", "sudo", "switchyard", "attach", SLUG,
            *command]


def test_attach_goes_into_the_vm() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        tmp = Path(name)
        env = life.stage(tmp)
        # The host's sudo says what this process became (its `-l` probe's output is discarded by the caller).
        life.write(tmp / "host" / "sudo", f"#!{sys.executable}\nimport json, sys\n"
                   "print('EXEC ' + json.dumps(sys.argv[1:]))\n", 0o755)
        with Patched(life, DRIVER=ATTACH_DRIVER):
            for argv, words, changes, how in (
                    (["attach", SLUG, "designer"], ["designer"], {}, "a moved project"),
                    (["Attach", SLUG, "designer"], ["designer"], {}, "any case of the verb"),
                    (["attach", SLUG], [], {}, "the role listing"),
                    (["attach", SLUG, "--json"], ["--json"], {}, "as JSON"),
                    (["attach", SLUG, "designer"], ["designer"], {"LIFE_UNKNOWN": "1"},
                     "a project created in its VM, unknown to this host")):
                r = life.switchyard(tmp, env, *argv, **changes)
                execs = [json.loads(line[5:]) for line in r.out.splitlines() if line.startswith("EXEC ")]
                check(execs == [shell(*words)] and "archived" not in r.out,
                      f"{how}: `{' '.join(argv)}` becomes the VM's own attach on this terminal: {r.out} {r.err[-800:]}")
            r = life.switchyard(tmp, env, "attach", SLUG, "designer", LIFE_STAYED="1")
            check("LOCAL HERE designer" in r.out and "EXEC " not in r.out, f"a project here attaches here: {r.out}")


def test_attach_from_a_copy_left_in_a_vm_still_refuses_and_the_wrapper_asks_no_root() -> None:
    with tempfile.TemporaryDirectory() as name:
        registry = Path(name)
        for slug, moved_to in ((SLUG, "vm"), ("back", "host")):
            (registry / f"{slug}.json").write_text(json.dumps({
                "schema": "switchyard.project-registry.v1", "slug": slug,
                "placement": {"state": "archived", "moved_to": moved_to, "at": "2026-12-07T00:00:00Z"}}))
        with Patched(panes, vm_project=lambda slug: ""):
            said = archived_copy.refusal(["attach", SLUG, "designer"], registry_dir=registry)
            check("does not act on it" in said and f"switchyard vm {SLUG} -- sudo switchyard attach" in said,
                  f"with no VM record to cross into, it refuses as before: {said}")
        with Patched(panes, vm_project=lambda slug: ME):
            check(archived_copy.refusal(["attach", SLUG, "designer"], registry_dir=registry) == "", "attach crosses")
            refused = archived_copy.refusal(["attach", "back", "designer"], registry_dir=registry)
            check("does not act on it" in refused and "switchyard attach back designer" in refused,
                  f"a copy archived in a VM refuses as before: {refused}")
            with Patched(os, environ={**os.environ, "SWITCHYARD_PROJECT_REGISTRY_DIR": str(registry)}):
                check(launcher.switchyard_invocation_requires_root(["attach", SLUG, "designer"]) is False,
                      "no password prompt before crossing")
    with Patched(archived_copy, only_in_a_vm=lambda slug, **_k: slug == "born", named=lambda argv: None,
                 refusal=lambda argv: ""):
        check(launcher.switchyard_invocation_requires_root(["attach", "born", "designer"]) is False,
              "nor for a project created in its VM")


def test_the_role_commands_of_a_project_created_in_its_vm_say_where_to_run() -> None:
    with tempfile.TemporaryDirectory() as name, \
            Patched(panes, vm_project=lambda slug: ME if slug == "born" else ""):
        registry = Path(name)
        for argv, command in (
                (["reconcile-role-models", "born", "--keep", "running"],
                 "switchyard vm born -- sudo switchyard reconcile-role-models born --keep running"),
                (["restart-role", "born", "designer"],
                 "switchyard vm born -- sudo switchyard restart-role born designer"),
                (["set-role-runtime", "born", "designer", "--cli", "codex"],
                 "run it in born's Director pane: `switchyard set-role-runtime born designer --cli codex`")):
            said = archived_copy.refusal(argv, registry_dir=registry)
            check("born runs in its own VM" in said and command in said and "Nothing was changed" in said,
                  f"{argv}: {said}")
        for argv in (["reconcile-role-models", "other"], ["reconcile-role-models"], ["upgrade", "born"],
                     ["attach", "born"], ["restart-role", "born", "--help"]):
            check(archived_copy.refusal(argv, registry_dir=registry) == "", f"{argv} is left as it was")


def test_status_does_not_read_a_moved_projects_copy_as_stopped() -> None:
    entries = [SimpleNamespace(slug="moved", name="moved", config_path=Path("/nowhere/moved.json"))]
    said: list[str] = []
    with Patched(launcher, _switchyard_entries=lambda **_k: entries,
                 load_project_config=lambda *a, **k: (_ for _ in ()).throw(AssertionError("read the archived copy"))), \
            Patched(tenant_placement, moved_to=lambda slug, registry_dir=None: "vm"):
        rows = project_status.switchyard_project_statuses()
        check([(row.slug, row.state, row.panes_display) for row in rows] == [("moved", "in-vm", "?/?")], rows)
        code = launcher.switchyard_status_command(project="moved", print_func=said.append,
                                                  runner=lambda argv, **_k: subprocess.CompletedProcess(argv, 1, "", ""))
    check(code == 0 and any("in-vm" in line for line in said)
          and any("switchyard vm moved -- sudo switchyard status moved" in line for line in said), said)


# --- over the control bridge -------------------------------------------------------------------------------------------


def test_the_bridge_has_the_question_and_no_window_half() -> None:
    check(launcher._tenant_control_operation(["start", "demo", "--check"], "demo") == "start-check",
          "the check crosses as its own verb, never as a start")
    for argv in (["start", "other", "--check"], ["start", "demo", "--discard-worktree-changes"],
                 ["stop", "demo", "--check"]):
        check(launcher._tenant_control_operation(argv, "demo") == "", argv)
    with Patched(launcher, _tenant_control_grant=lambda project, root=None: {"authorized_user": ME},
                 current_user_name=lambda: ME):
        check(launcher.switchyard_invocation_requires_root(["start", "demo", "--check"]) is False,
              "no password for the recorded human")
        check(launcher.switchyard_invocation_requires_root(["start", "demo", "--other"]) is True, "nothing wider")
    bridge = (SCRIPTS / "switchyard-tenant-control").read_text()
    table = bridge[bridge.index("OPERATIONS: dict"):bridge.index("PROJECT_SLUG = re.compile")]
    names: dict = {"PROJECT_ARGUMENT": "<project>"}
    exec(table.replace("OPERATIONS: dict[str, tuple[object, ...]]", "OPERATIONS"), names)
    check(names["OPERATIONS"].get("start-check") == ("start", "<project>", "--check"), names["OPERATIONS"])
    for code in (0, 76):
        did: list[str] = []

        def note(name, did=did):
            return lambda *a, **k: did.append(name) or 0

        calls: list[list[str]] = []

        def run(argv, code=code, **_kwargs):
            calls.append(list(argv))
            return SimpleNamespace(returncode=code)

        with Patched(launcher, current_user_name=lambda: ME, ensure_staged_role_bundle_before_crossing=lambda *a, **k: "",
                     close_desktop_presentation=note("close"), complete_desktop_presentation=note("window"),
                     present_project_board=note("board")):
            try:
                command_crossing._switchyard_exec_through_tenant_control(
                    "demo", "start-check", grant={"authorized_user": ME}, runner=run,
                    ensure_helper=lambda *a, **k: None)
            except SystemExit as done:
                got = done.code
        check(got == code and did == [] and calls[0][-2:] == ["demo", "start-check"],
              f"the answer comes back and no window is touched: {got} {did} {calls}")


def test_the_question_is_not_journalled_as_a_boundary() -> None:
    loader = importlib.machinery.SourceFileLoader("tenant_control_under_test",
                                                  str(SCRIPTS / "switchyard-tenant-control"))
    helper = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(helper)
    for operation, recorded in (("start-check", []), ("stop", ["stop"])):
        noted: list[str] = []
        with Patched(helper, load_grant=lambda project: {"authorized_user": ME, "owner": ME, "launcher": "x"},
                     calling_user=lambda: ME, pinned_launcher=lambda path: Path("/bin/true"),
                     record_privileged_boundary=lambda project, operation, **_k: noted.append(operation)), \
                Patched(os, geteuid=lambda: 0, fork=lambda: 1, waitpid=lambda pid, options: (pid, 0)):
            code = helper.main([SLUG, operation])
        check(code == 0 and noted == recorded, f"{operation}: {code} {noted}")


def main() -> int:
    for name, case in sorted(globals().items()):
        if name.startswith("test_") and callable(case):
            case()
    print(f"vm_start_check_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
