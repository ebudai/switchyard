#!/usr/bin/env python3
"""SYRD-1136: `restart-role` says which picked model its replacement drops, and the command it prints keeps it.

A restart starts the configured model, so a `/model` pick was replaced without a word, and the next project start
allowed it (the pane had then been started on its configuration). The command and its `--dry-run` now say it in one
line: the old, the new, the command that keeps the old. The restart is the real `restart_role_command` in the rig of
`role_restart_test`, over transcripts and launch records shaped as Claude and the launcher write them; each printed
command is then run through the code it names.
"""

from __future__ import annotations

import functools
import io
import json
import re
import shlex
import sys
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)
sys.dont_write_bytecode = True

import role_restart_test as restart  # noqa: E402
import role_runtime_consistency_test as switching  # noqa: E402
from scripts import board_applied_models, resume_history, role_runtime, stopped_project_model_repair  # noqa: E402
from scripts import switchyard_dispatch, vm_placement  # noqa: E402
from scripts import role_model_selection as selection  # noqa: E402
from scripts import team_launcher as launcher  # noqa: E402
from scripts.ticket_board import runtime_catalog  # noqa: E402
import fixture_processes  # noqa: E402

CHECKS = 0
CONFIGURED, PICKED, LATER = "claude-sonnet-5", "claude-opus-5-5", "claude-opus-5-6"
PICK = {"type": "user", "message": {"role": "user", "content": "<command-name>/model</command-name>"}}


def check(condition: object, detail: object) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


def turn(model: str, effort: str = "high", at: str = "2026-10-10T10:30:00.000Z") -> dict:
    return {"type": "assistant", "isSidechain": False, "effort": effort, "timestamp": at,
            "message": {"role": "assistant", "model": model, "content": []}}


class Tenant:
    """A project on disk: `app` on the configured model, its recorded conversation, its launch records."""

    def __init__(self, base: Path, name: str = "app", **app: object) -> None:
        home = base / "home"
        self.path = home / "Projects" / "p750" / ".switchyard" / "provision" / "p750.json"
        self.path.parent.mkdir(parents=True)
        other = "director" if name == "app" else "app"
        roles = [{"role": name, "slot": 0, "workdir": str(base / name), "cli": ["claude"], "model": CONFIGURED,
                  "effort": "high", **app},
                 {"role": other, "slot": 1, "workdir": str(base / other), "cli": ["codex"]}]
        self.path.write_text(json.dumps({
            "project": "p750", "board_url": "http://127.0.0.1:1", "roles": roles,
            "run_as_user": launcher.current_user_name(), "role_state_isolation": True,
            "desktop_access": {"mode": "headless"},
            "session_dir": str(home / ".local" / "state" / "switchyard" / "projects" / "p750" / "pane-sessions"),
        }))
        (base / "proc").mkdir()
        for name in ("app", "director"):
            (base / name).mkdir()
        self.kernel = restart.Kernel(base / "proc")
        self.role = self.config.roles[0]
        self.store = launcher.role_session_dir(self.config, self.role)
        self.store.mkdir(parents=True)
        self.transcript = home / ".claude" / "projects" / "app" / "s1.jsonl"
        self.transcript.parent.mkdir(parents=True)
        (self.store / launcher.session_file_name(self.role.target)).write_text(json.dumps({
            "target": self.role.target, "session_id": "s1", "source": "claude.SessionStart",
            "payload": {"session_id": "s1", "transcript_path": str(self.transcript)}}))
        self.complexity: dict | None = {"config": {}}
        self.model_timeouts: list[float] = []

    @property
    def config(self):
        return launcher.load_project_config("p750", self.path)

    def said_in_pane(self, *records: dict) -> None:
        self.transcript.write_text("".join(json.dumps(record) + "\n" for record in records))

    def entry(self) -> dict:
        return json.loads(self.path.read_text())["roles"][0]

    def rig(self) -> restart.Rig:
        rig = restart.Rig(self.config, self.path, self.kernel, self.path.parents[4], role=self.role.role)
        restart.registered(rig)
        answer = rig.board.opener

        def opener(url: str, timeout: float = 0):
            if url.endswith(("/api/provider-fallbacks", "/api/complexity-report")):
                self.model_timeouts.append(timeout)
            if url.endswith("/api/provider-fallbacks"):
                return io.BytesIO(b'{"roles": [], "active": [], "history": []}')
            if url.endswith("/api/complexity-report"):
                if self.complexity is None:
                    raise OSError("not answering")
                return io.BytesIO(json.dumps(self.complexity).encode())
            return answer(url, timeout)

        rig.board.opener = opener
        #: The start's own launch record, as the launcher writes it: from then on a start sees no drift.
        rig.ensure_then = lambda: resume_history.record_resume_decision(rig.config.roles[0], self.store, "resumed")
        #: What had been said when the launcher was first asked to end the old pane.
        rig.said_before_launch = None
        launch = rig.ensure

        def ensure(role, **kwargs):
            if rig.said_before_launch is None:
                rig.said_before_launch = list(rig.said)
            return launch(role, **kwargs)

        rig.ensure = ensure
        return rig

    def reconcile(self, command: str, *, live: str) -> tuple[int, list[str], list[str]]:
        """Run a printed `switchyard reconcile-role-models` line through the command's own dispatch and code, with the
        pane on `live`; (exit, what it said, the models it restarted the pane on)."""
        words = shlex.split(command)
        check(words[:2] == ["switchyard", "reconcile-role-models"], f"a reconcile command: {command}")
        said: list[str] = []
        running, started = [live], []

        def ensure(role, **_kwargs):
            running[0] = role.model
            started.append(role.model)
            return 0

        entry = mock.Mock(config_path=self.path)
        with mock.patch.object(launcher, "_resolve_switchyard_project", lambda name: entry), \
                mock.patch.object(launcher, "_load_switchyard_project_config_for_command",
                                  lambda *_a: self.config), \
                mock.patch.object(launcher, "live_model_for_role", lambda *_a, **_k: running[0]), \
                mock.patch.object(launcher, "ensure_visible_role_session_for_viewer", ensure), \
                mock.patch.object(role_runtime, "_is_busy", lambda *_a, **_k: False), \
                mock.patch.object(launcher, "reconcile_role_models_command", functools.partial(
                    launcher.reconcile_role_models_command, print_func=said.append,
                    runner=lambda argv, **_k: mock.Mock(returncode=0))):
            code = switchyard_dispatch.switchyard_main(words[1:])
        return code, said, started

    def held(self) -> list[str]:
        return [drift.role for drift in selection.role_model_drift(self.config, config_path=self.path)]


@contextmanager
def tenant(name: str = "app", **app: object):
    with restart.tempfile.TemporaryDirectory(prefix="syrd1136-") as raw:
        yield Tenant(Path(raw), name, **app)


def notes(rig: restart.Rig) -> list[str]:
    return [line for line in rig.said if "replacement starts on" in line or "model picked in its pane" in line
            or "could not say which models" in line]


def command_in(line: str) -> str:
    found = re.findall(r"`([^`]*)`", line)
    check(len(found) == 1, f"one command in the line: {line}")
    return found[0]


def test_a_pick_is_named_with_the_command_that_keeps_it() -> None:
    with tenant() as t:
        t.said_in_pane(turn(CONFIGURED, at="2026-10-10T10:00:00.000Z"), PICK, turn(PICKED))
        check(t.held() == ["app"], "a start would refuse over this pick")
        before = t.path.read_bytes()
        rig = t.rig()
        check(rig.run(dry_run=True) == 0, f"the dry run goes on: {rig.said}")
        expected = (f"switchyard: app's replacement starts on model {CONFIGURED}, not the {PICKED} its session last "
                    f"ran; to keep {PICKED}: `switchyard reconcile-role-models p750 --role app --model {PICKED}` "
                    "(a model picked since that turn goes in --model instead)")
        check(notes(rig) == [expected], f"the dry run names both models and the command, once: {rig.said}")
        check(rig.reloads == [] and t.path.read_bytes() == before, "and changes nothing")

        rig = t.rig()
        check(rig.run() == 0 and rig.reloads == [("app", "reload")], f"the restart is not refused: {rig.said}")
        check(notes(rig) == [expected], f"the restart says the same line: {rig.said}")
        check(rig.said_before_launch is not None and expected in rig.said_before_launch,
              f"before the old pane is ended: {rig.said_before_launch}")

        check(t.held() == [], "after it a start says nothing: the replacement ran on its configuration")
        code, said, started = t.reconcile("switchyard reconcile-role-models p750 --role app --keep running",
                                          live=CONFIGURED)
        check(code == 0 and started == [] and t.entry()["model"] == CONFIGURED,
              f"nor would --keep running keep it, which is why the line names the model: {said}")

        code, said, started = t.reconcile(command_in(expected), live=CONFIGURED)
        check(code == 0 and t.entry()["model"] == PICKED and started == [PICKED],
              f"the printed command records the pick and restarts the pane on it: {code} {said} {started}")


def test_a_pick_with_no_turn_is_kept_by_naming_it() -> None:
    with tenant() as t:
        # Held for an earlier turn, then picked again without a turn: neither --keep choice is the newest pick.
        t.said_in_pane(turn(PICKED), PICK)
        out: list[str] = []
        check(selection.check_start_command(t.config, config_path=t.path, print_func=out.append)
              == selection.START_REFUSED, f"held: {out}")
        remedy = [line for line in out if "picked since a role's last turn" in line]
        check(len(remedy) == 1 and remedy[0].endswith(
            ": switchyard reconcile-role-models p750 --role app --model <model>"), f"the refusal names it: {out}")

        rig = t.rig()
        rig.run(dry_run=True)
        line = notes(rig)[0]
        check("(a model picked since that turn goes in --model instead)" in line, f"so does the restart's: {line}")
        for command in (command_in(line).replace(PICKED, LATER),
                        remedy[0].split(": ", 2)[-1].replace("<model>", LATER)):
            original = t.path.read_bytes()
            code, said, _started = t.reconcile(command, live=CONFIGURED)
            check(code == 0 and t.entry()["model"] == LATER and t.held() == [],
                  f"{command} keeps the pick, and the role is held no longer: {said} {t.entry()}")
            t.path.write_bytes(original)


def test_the_refusal_names_no_role_when_several_are_held() -> None:
    drift = selection.RoleDrift("app", CONFIGURED, "high", selection.LastTurn(PICKED, "high", ""), True, False)
    lines = selection._remedy("p750", "x:", [drift, drift])
    check(any(line.endswith("--role <role> --model <model>") for line in lines), lines)


def test_nothing_is_said_when_nothing_is_dropped() -> None:
    with tenant() as t:
        t.said_in_pane(turn(CONFIGURED))
        rig = t.rig()
        check(rig.run(dry_run=True) == 0 and notes(rig) == [], f"the models match: {rig.said}")
    with tenant() as t:
        # The pane was started on the configured model after that turn: it runs it now (SYRD-1094).
        t.said_in_pane(turn(PICKED))
        resume_history.record_resume_decision(t.role, t.store, "resumed")
        rig = t.rig()
        check(rig.run(dry_run=True) == 0 and notes(rig) == [], f"already on its configuration: {rig.said}")
    with tenant(ephemeral=True) as t:
        # The board started this pane on a ticket's model, and it has had a turn there.
        resume_history.append_resume_history(resume_history.resume_history_path(t.role.target, t.store), {
            "by": "launcher", "event": "fresh_started", "cli": "claude", "model": PICKED, "effort": "high",
            "time": 1_700_000_000.0, "saved": {}})
        t.said_in_pane(turn(PICKED))
        rig = t.rig()
        rig.board.workflow["document"]["roles"][0].update({"ephemeral": True, "kind": "implementer"})
        check(rig.run(dry_run=True) == 0 and notes(rig) == [], f"the board's own model is no pick: {rig.said}")
        # The same pane with a pick on top is one.
        t.said_in_pane(turn(PICKED), {**PICK, "timestamp": "2026-10-10T11:00:00.000Z"},
                       turn(LATER, at="2026-10-10T11:01:00.000Z"))
        rig = t.rig()
        rig.board.workflow["document"]["roles"][0].update({"ephemeral": True, "kind": "implementer"})
        check(rig.run(dry_run=True) == 0 and len(notes(rig)) == 1 and LATER in notes(rig)[0], f"{rig.said}")
    with tenant() as t:
        t.said_in_pane(turn(PICKED))
        rig = t.rig()
        rig.busy = True
        check(rig.run() == 1 and notes(rig) == [], f"a refused restart replaces nothing: {rig.said}")


def test_the_line_is_said_however_the_role_is_restarted() -> None:
    with tenant("director") as t:
        t.said_in_pane(turn(PICKED))
        rig = t.rig()
        restart.in_own_pane(rig)
        check(rig.run() == 0 and rig.armed == ["director"] and rig.reloads == [], f"through a successor: {rig.said}")
        check(len(notes(rig)) == 1 and PICKED in notes(rig)[0], f"and it names the pick first: {rig.said}")
        check(t.model_timeouts and set(t.model_timeouts) == {board_applied_models.BOARD_TIMEOUT_SECONDS},
              f"the board is asked with a bound, so a silent one stalls no restart: {t.model_timeouts}")
    with tenant() as t:
        t.said_in_pane(turn(PICKED))
        rig = t.rig()
        rig.alive = False
        t.kernel.kill(rig.pane_pid)  # gone, its registration with it left behind
        check(rig.run() == 0 and rig.reloads == [("app", "attach-or-start")], f"a role that is down: {rig.said}")
        check(len(notes(rig)) == 1 and PICKED in notes(rig)[0], f"starts on its configuration too: {rig.said}")


def test_an_effort_is_kept_by_the_command_that_sets_one() -> None:
    cases = {
        (CONFIGURED, "medium"): ("effort high, not the medium", "to keep medium",
                                 "switchyard set-role-runtime p750 app --cli claude --effort medium"),
        (PICKED, "medium"): (f"model {CONFIGURED} and effort high, not the {PICKED} and medium",
                             f"to keep {PICKED} and medium",
                             f"switchyard set-role-runtime p750 app --cli claude --model {PICKED} --effort medium"),
    }
    for (model, effort), (named, keep, command) in cases.items():
        for placed in (False, True):
            with tenant() as t:
                t.said_in_pane(turn(model, effort))
                rig = t.rig()
                with mock.patch.object(vm_placement, "on_the_host", lambda _p: " on the host" if placed else ""):
                    rig.run(dry_run=True)
                check(len(notes(rig)) == 1, f"one line for both: {rig.said}")
                line = notes(rig)[0]
                check(named in line and f"{keep}, the Director runs from its own pane: `{command}`" in line,
                      f"the Director's own command, as its pane types it (in a VM: {placed}): {line}")
                check(("goes in --model" in line) == (model == PICKED), f"--model is offered only where named: {line}")
        run_set_role_runtime(command_in(line), model if model == PICKED else CONFIGURED, effort)


def run_set_role_runtime(command: str, model: str, effort: str) -> None:
    """The printed line's arguments, parsed by the command's own parser, run by its switch as the Director, whom the
    line names: the role keeps both and its restarted pane is given them. Root, which the line does not name, is
    refused an effort."""
    words = shlex.split(command)
    check(words[:2] == ["switchyard", "set-role-runtime"], f"typed as it stands: {command}")
    args = launcher._build_switchyard_set_role_runtime_parser().parse_args(words[2:])

    @switching._sandbox
    def case(tmp: Path) -> None:
        config_path = switching._tenant(tmp)
        raw = json.loads(config_path.read_text())
        for entry in raw["roles"]:
            if entry["role"] == "audit":
                entry.update({"model": CONFIGURED, "effort": "high"})
        config_path.write_text(json.dumps(raw))
        board = switching.StrictBoard(switching.base._workflow_document())
        board.revision = 8
        host = switching.Host(tmp, config_path, live=("audit",))
        try:
            kwargs = {"effort": args.effort, **({"model": args.model} if args.model is not None else {})}
            before = config_path.read_bytes()
            with mock.patch.object(stopped_project_model_repair.os, "geteuid", lambda: 0):
                as_root = switching.role_runtime.switch_role_runtime
                try:
                    as_root(launcher.load_project_config("porter", config_path), config_path=config_path,
                            role_name="audit", runtime=args.cli, environ={}, runner=host, client=board,
                            workflow_reader=board.reader, pane_state_dir=config_path.parent / "pane-state",
                            print_func=lambda _l: None, **kwargs)
                    refusal = ""
                except SystemExit as exc:
                    refusal = str(exc)
            check("effort or arguments, which only the Director may do" in refusal
                  and config_path.read_bytes() == before, f"root is refused it: {refusal!r}")
            result, refused, said = switching._switch(config_path, host, board, args.cli, **kwargs)
            kept = switching._entry(config_path)
            check(result is not None and result.live_session_changed and kept.get("model") == model
                  and kept.get("effort") == effort, f"{command}: {refused} {said} {kept}")
            started = [call for call in host.calls if call[:2] == ["tmux", "new-session"]
                       and call[call.index("-s") + 1] == "porter-audit"]
            check(bool(started) and f"--model {model}" in started[-1][-1] and f"--effort {effort}" in started[-1][-1],
                  f"the restarted pane runs them: {started[-1][-1] if started else None}")
        finally:
            host.close()

    case()


def test_a_retired_model_is_said_to_be_gone() -> None:
    # No Claude model is retired today; on the day one is, the printed command would be refused.
    retired = "claude-old-4"
    with mock.patch.dict(runtime_catalog.RETIRED_MODELS, {"claude": {retired: CONFIGURED}}):
        with tenant() as t:
            t.said_in_pane(turn(retired))
            rig = t.rig()
            rig.run(dry_run=True)
            line = notes(rig)[0]
            check(f"{retired} is retired, so it cannot be kept" in line and "`" not in line, f"no command: {line}")
        with tenant() as t:
            t.said_in_pane(turn(retired, "medium"))
            rig = t.rig()
            rig.run(dry_run=True)
            line = notes(rig)[0]
            check(command_in(line) == "switchyard set-role-runtime p750 app --cli claude --effort medium"
                  and "goes in --model" not in line, f"the effort still can be: {line}")


def test_the_line_for_a_role_that_starts_each_ticket_afresh() -> None:
    with tenant(fresh_session_per_ticket=True) as t:
        t.said_in_pane(turn(PICKED))
        check(t.held() == [], "a start does not hold it")
        rig = t.rig()
        rig.run(dry_run=True)
        check(len(notes(rig)) == 1 and PICKED in notes(rig)[0], f"its restart resumes mid-ticket: {rig.said}")


def test_a_changed_saved_default_is_said_as_the_start_says_it() -> None:
    with tenant() as t:
        t.said_in_pane(turn(PICKED))
        resume_history.record_resume_decision(t.role, t.store, "resumed")
        settings = t.path.parents[4] / ".claude" / "settings.json"
        settings.parent.mkdir(exist_ok=True)
        settings.write_text(json.dumps({"model": LATER}))
        rig = t.rig()
        rig.run(dry_run=True)
        check(len(notes(rig)) == 1 and notes(rig)[0].endswith("another role's pick can be the reason"), f"{rig.said}")


def test_the_command_is_typed_on_the_host_for_a_project_in_its_vm() -> None:
    with tenant() as t:
        t.said_in_pane(turn(PICKED))
        rig = t.rig()
        with mock.patch.object(vm_placement, "on_the_host", lambda _project: " on the host"):
            rig.run(dry_run=True)
        line = notes(rig)[0]
        check(f"to keep {PICKED} on the host: `switchyard vm p750 -- sudo switchyard reconcile-role-models p750 "
              f"--role app --model {PICKED}`" in line, line)


def test_what_cannot_be_told_stops_no_restart() -> None:
    with tenant() as t:
        t.said_in_pane(turn(PICKED))
        rig = t.rig()

        def broken(*_a, **_k):
            raise SystemExit("unreadable")

        with mock.patch.object(selection, "role_model_drift", broken):
            try:
                code: object = rig.run()
            except SystemExit as exc:
                code = f"ended the restart: {exc}"
        check(code == 0 and rig.reloads == [("app", "reload")], f"the restart goes on: {rig.said}")
        check(any("could not be checked (SystemExit: unreadable)" in line for line in rig.said), rig.said)
    with tenant(ephemeral=True) as t:
        t.said_in_pane(turn(PICKED))
        t.complexity = None
        rig = t.rig()
        rig.board.workflow["document"]["roles"][0].update({"ephemeral": True, "kind": "implementer"})
        rig.run(dry_run=True)
        check(len(notes(rig)) == 1 and "board could not say which models it applies" in notes(rig)[0], f"{rig.said}")


def main() -> int:
    for name, case in list(globals().items()):
        if name.startswith("test_") and callable(case):
            case()
    print(f"restart_role_picked_model_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(fixture_processes.owned_main(main))  # SYRD-1270: nothing it starts outlives it
