#!/usr/bin/env python3
"""SYRD-1086: a cut-off `set-role-runtime` is finished from its journal, a role switches itself only when nothing else
runs in its pane, and a new model on the same runtime keeps the role's conversation.

The switch is the real one, over `role_runtime_test`'s board, configuration and recorded tmux. What happens in a role's
own pane, with a real successor, is `set_role_runtime_own_pane_live_test`'s.
"""

from __future__ import annotations

import json
import os
import subprocess
import fixture_processes  # SYRD-1252: the stand-ins are started through it
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

import role_runtime_test as rig  # noqa: E402
from scripts import interrupted_switch, role_restart, role_runtime, role_runtime_own_pane, role_self_restart  # noqa: E402
from scripts import runtime_projection, runtime_return_records, team_launcher  # noqa: E402

CHECKS = 0
CONVERSATION = "11111111-2222-4333-8444-555555555555"


def check(condition: object, detail: object) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


class Project:
    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.path = rig._write_config(tmp)
        rig._idle_state(self.path)
        raw = json.loads(self.path.read_text())
        for entry in raw["roles"]:
            if entry["role"] == "audit":
                entry.update(model="claude-opus-5-5", effort="high", resume_mode="flag", resume_flag="--resume")
        self.path.write_text(json.dumps(raw))
        self.board, self.runner, self.said = rig.FakeBoard(), rig.RuntimeRunner(), []

    @property
    def config(self):
        return team_launcher.load_project_config("porter", self.path)

    def role(self, name: str = "audit"):
        return team_launcher._role_by_name(self.config, name)

    def entry(self, name: str = "audit") -> dict:
        return next(item for item in json.loads(self.path.read_text())["roles"] if item["role"] == name)

    @property
    def journal_path(self) -> Path:
        return role_runtime.journal_path_for(self.config, config_path=self.path, role_name="audit")

    def store(self, name: str = "audit") -> Path:
        return team_launcher.role_session_dir(self.config, self.role(name))

    def record(self, conversation: str = CONVERSATION, runtime: str = "claude") -> Path:
        path = self.store() / team_launcher.session_file_name(self.role().target)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"target": self.role().target, "session_id": conversation,
                                    "source": f"{runtime}.SessionStart"}))
        return path

    def recorded(self) -> str:
        return team_launcher.session_id_for_role(self.role(), self.store())

    def switch(self, *, runtime: str = "claude", model: str | None = "claude-opus-5-6", **kwargs):
        """The command, its words kept; a refusal is returned as its text."""
        self.said = []
        try:
            return role_runtime.switch_role_runtime(
                self.config, config_path=self.path, role_name="audit", runtime=runtime, model=model,
                environ=rig.DIRECTOR_ENV, runner=self.runner, client=self.board, workflow_reader=self.board.reader,
                pane_state_dir=self.path.parent / "pane-state", print_func=self.said.append,
                start=kwargs.pop("start", rig._fake_start), busy_check=kwargs.pop("busy_check", lambda *a, **k: False),
                **kwargs)
        except role_runtime.RoleRuntimeRefusal as refusal:
            return str(refusal)

    def cut_off(self, *steps: str, runtime: str = "claude", model: str | None = "claude-opus-5-6",
                previous: str = "claude", writer: tuple[int, int] = (2 ** 22 + 7, 1)) -> bytes:
        """The state a switch killed after `steps` leaves; the configuration's bytes before it."""
        before = self.path.read_bytes()
        document, revision = self.board.reader()
        journal = role_runtime.RuntimeJournal(
            project="porter", role="audit", previous_runtime=previous, requested_runtime=runtime,
            previous_workflow_revision=revision, previous_workflow_document=document, config_path=str(self.path),
            previous_config_bytes=before.decode(), requested_model=model, writer=writer)
        proposed = role_runtime.document_with_runtime(document, role="audit", runtime=runtime)
        for step in steps:
            if step == "workflow":
                self.board.configure_workflow(proposed, expected_revision=revision)
            if step == "projection":
                runtime_projection.write_runtime_projection(
                    self.config, config_path=self.path, role_name="audit", runtime=runtime, runner=self.runner,
                    model=model, document=proposed, journal=journal, journal_path=self.journal_path)
            if step == "worker_stopped":
                self.runner.live.discard("porter-audit")
            journal.record(step)
        journal.write(self.journal_path)
        return before

    def launch(self, *, comes_up: bool = True):
        """`switchyard start`'s part of it, round a launch that starts what is down."""
        self.said = []
        config, pending = interrupted_switch.before_launch(
            self.config, config_path=self.path, runner=self.runner, workflow_reader=self.board.reader,
            print_func=self.said.append)
        if comes_up:
            self.runner.live.add("porter-audit")
        interrupted_switch.after_launch(config, pending, config_path=self.path, runner=self.runner,
                                        print_func=self.said.append)
        return config


def stored():
    """The recorded conversation is one the runtime still has."""
    return mock.patch.object(team_launcher, "_resume_preflight_allows_attempt", lambda *a, **k: (True, ""))


@contextmanager
def project():
    with tempfile.TemporaryDirectory(prefix="s1086-") as tmp, \
            mock.patch.object(role_runtime, "_readiness_blockers", rig._ready):
        yield Project(Path(tmp))


def test_a_start_finishes_what_the_report_left() -> None:
    with project() as p:
        p.cut_off("workflow", "projection", "worker_stopped")  # sapi's journal, 2026-12-23
        config = p.launch()
        check(not p.journal_path.exists() and any("finished the interrupted switch of audit to claude, model claude-opus-5-6:" in s for s in p.said),
              f"the start brings the role up on what was chosen, and the journal ends: {p.said}")
        check(team_launcher._role_by_name(config, "audit").model == "claude-opus-5-6", "it starts on the new model")
    with project() as p:
        p.cut_off("workflow", "projection", "worker_stopped")
        p.launch(comes_up=False)
        check(p.journal_path.exists() and p.said == [], f"a role that did not come up keeps its journal: {p.said}")


def test_a_start_goes_forward_or_back_with_the_board() -> None:
    with project() as p:  # the board moved, the tenant's files did not
        p.cut_off("workflow", runtime="codex", model="gpt-6-luna")
        config = p.launch()
        role = team_launcher._role_by_name(config, "audit")
        check((team_launcher._role_cli_name(role), role.model) == ("codex", "gpt-6-luna"),
              f"forward: the launch gets the configuration the board declares, model included: {role.cli} {role.model}")
        check(p.journal_path.exists() and set(json.loads(p.journal_path.read_text())["role_change"]) >= {"cli", "model"},
              "and its journal says what was changed, so a later undo or finish can tell")
        check(p.journal_path.exists() and any("still runs what it ran before" in s
              and "`switchyard set-role-runtime porter audit --cli codex --model gpt-6-luna`" in s for s in p.said),
              f"a role still running what it ran keeps its journal, and the command that finishes it is named: {p.said}")
    with project() as p:  # the tenant's files moved, the board did not: a role's own switch, cut off between the two
        before = p.cut_off("projection", runtime="codex", model="gpt-6-luna")
        check(p.path.read_bytes() != before, "the premise: the configuration already names the other runtime")
        p.launch()
        check(p.path.read_bytes() == before and not p.journal_path.exists() and any("undid" in s for s in p.said),
              f"back: a switch the board never heard of is undone byte for byte: {p.said}")
    with project() as p:  # somebody decided since
        p.cut_off("workflow", runtime="codex", model="gpt-6-luna")
        p.board.document = role_runtime.document_with_runtime(p.board.document, role="audit", runtime="agy")
        config_now = p.path.read_bytes()
        p.launch()
        check(p.path.read_bytes() == config_now and not p.journal_path.exists()
              and any("has since declared audit as agy" in s for s in p.said), f"a third runtime drops it: {p.said}")
    with project() as p:
        before = p.cut_off()
        p.launch()
        check(p.path.read_bytes() == before and not p.journal_path.exists() and any("had changed nothing" in s for s in p.said),
              f"one that changed nothing is dropped: {p.said}")


def test_the_compaction_limit_asked_for_goes_with_the_switch() -> None:
    with project() as p:
        p.cut_off("workflow", runtime="agy", model=None)
        raw = json.loads(p.journal_path.read_text())
        p.journal_path.write_text(json.dumps({**raw, "requested_compact_at": "300K"}))
        p.launch()
        check(p.entry().get("compact_at") == "300K" and any("--cli agy --compact-at 300K`" in s for s in p.said),
              f"a start that goes forward records it, and the command it names asks for it: {p.entry()} {p.said}")
    with project() as p, own_pane(p):
        p.switch(runtime="agy", model=None, compact_at="300K")
        check(p.entry().get("compact_at") == "300K"
              and json.loads(p.journal_path.read_text())["requested_compact_at"] == "300K",
              f"and so does a role's own switch: {p.entry()}")


def test_what_is_not_an_interrupted_switch_is_left_alone() -> None:
    other = fixture_processes.standin(["sleep", "600"])
    try:
        with project() as p:
            p.cut_off("workflow", "projection", "worker_stopped", writer=interrupted_switch.writer_identity(other.pid))
            p.launch()
            refused = p.switch()
            check(p.journal_path.exists() and p.said == [] and isinstance(refused, str) and "is in flight" in refused,
                  f"a switch whose process lives is in flight: no start touches it, and another is refused: {refused}")
    finally:
        other.kill()
        other.wait()
    with project() as p:  # `rebind-director`'s journal: no writer; its undo must never start the held runtime
        p.cut_off("workflow", "projection", writer=(0, 0))
        p.launch()
        check(p.journal_path.exists() and p.said == [], f"a journal no switch wrote is not ours to finish: {p.said}")
    with project() as p:
        p.cut_off("projection", runtime="codex", model="gpt-6-luna")
        now = p.path.read_bytes()
        with mock.patch.object(interrupted_switch.os, "geteuid", lambda: 0):
            p.launch()
        check(p.path.read_bytes() == now and p.journal_path.exists() and len(p.said) == 1 and "was not looked at" in p.said[0]
              and str(p.journal_path) in p.said[0] and "set-role-runtime" in p.said[0],
              f"root never acts on the tenant's own journal, and says so when the project's account could not: {p.said}")
    with project() as p:
        p.cut_off("projection", runtime="codex", model="gpt-6-luna")
        raw = json.loads(p.journal_path.read_text())
        p.journal_path.write_text(json.dumps({**raw, "config_path": "/elsewhere/porter.json"}))
        now = p.path.read_bytes()
        p.launch()
        check(p.path.read_bytes() == now and p.said == [], "nor does anybody act on one that names other files")


def test_the_same_command_again_finishes_it() -> None:
    with project() as p:
        p.cut_off("workflow", "projection")  # the role still runs the old model, and everything written says the new
        result = p.switch()
        check(getattr(result, "live_session_changed", False) and "porter-audit" in p.runner.sessions_killed()
              and not p.journal_path.exists(),
              f"a role still on the old model is restarted, not called done: {result}")
    with project() as p:
        p.cut_off("workflow", "projection", "worker_stopped")
        result = p.switch()
        check(getattr(result, "live_session_changed", False) and "porter-audit" in p.runner.sessions_started()
              and not p.journal_path.exists(), f"one the switch had stopped is started: {result}")
    with project() as p:
        p.runner.live.discard("porter-audit")
        result = p.switch()
        check(result.live_session_changed is False and p.runner.sessions_started() == [],
              f"and one nobody was running stays stopped, as ever: {result}")


def test_a_restart_or_a_recovery_ends_the_journal() -> None:
    for steps, restarted, ends in ((("workflow", "projection"), True, True), (("workflow", "projection"), False, False),
                                   (("workflow", "projection", "worker_stopped"), False, True),
                                   (("workflow",), True, False)):
        with project() as p:
            p.cut_off(*steps)
            interrupted_switch.settled(p.config, config_path=p.path, role_name="audit", restarted=restarted,
                                       print_func=p.said.append)
            check(p.journal_path.exists() is not ends,
                  f"after {steps}, a session {'newly started' if restarted else 'attached to'}: ends {ends}: {p.said}")


def test_an_undone_switch_is_never_called_finished() -> None:
    """Audit, round 1: the files said the old effort, and the journal was ended as a switch its session runs."""
    with project() as p:
        before = p.cut_off("projection", "workflow", "worker_stopped")
        undo = role_runtime_own_pane.Switch(str(p.journal_path))
        check(undo.begin() == "" and undo.put_back(p.said.append) and p.path.read_bytes() == before, "the premise: undone")
        undo.left("start 6 exited 1", "switchyard recover-display porter", p.said.append)
        kept = p.journal_path.read_bytes()
        interrupted_switch.settled(p.config, config_path=p.path, role_name="audit", restarted=False, print_func=p.said.append)
        check(not p.journal_path.exists() and "finished" not in " ".join(p.said)
              and "to claude, model claude-opus-5-6 is over: it was undone, and audit runs what it ran before" in p.said[-1],
              f"recovering the role says it was undone: {p.said}")
        p.journal_path.write_bytes(kept)
        p.launch()
        check(not p.journal_path.exists() and "finished" not in " ".join(p.said) and "it was undone when it failed" in p.said[0]
              and p.entry().get("model") == "claude-opus-5-5", f"and so does a start, which does not carry it out again: {p.said}")
    with project() as p:  # a real rollback that puts everything back and then cannot start the old runtime either
        refused = p.switch(runtime="codex", model="gpt-6-luna", start=lambda *a, **k: 1)
        check(isinstance(refused, str) and "is left between runtimes" in refused and p.journal_path.exists()
              and team_launcher._role_cli_name(p.role()) == "claude", f"the premise: undone, its journal left: {refused}")
        raw = json.loads(p.journal_path.read_text())
        p.journal_path.write_text(json.dumps({**raw, "writer": [2 ** 22 + 7, 1]}))
        p.said = []
        interrupted_switch.settled(p.config, config_path=p.path, role_name="audit", restarted=True, print_func=p.said.append)
        check(len(p.said) == 1 and "it was undone, and audit runs what it ran before" in p.said[0], f"nor there: {p.said}")
    with project() as p:  # the same choice made again later is still that choice
        p.cut_off("projection", "workflow", "worker_stopped")
        raw = json.loads(p.path.read_text())
        next(e for e in raw["roles"] if e["role"] == "audit")["model_selected_at"] = "2027-01-01T00:00:00+00:00"
        p.path.write_text(json.dumps(raw))
        interrupted_switch.settled(p.config, config_path=p.path, role_name="audit", restarted=True, print_func=p.said.append)
        check(len(p.said) == 1 and "finished the interrupted switch" in p.said[0], f"when it was made does not count: {p.said}")
    with project() as p:  # chosen again since
        p.cut_off("projection", "workflow", "worker_stopped")
        raw = json.loads(p.path.read_text())
        next(e for e in raw["roles"] if e["role"] == "audit")["model"] = "claude-haiku-5-5"
        p.path.write_text(json.dumps(raw))
        kept = p.journal_path.read_bytes()
        interrupted_switch.settled(p.config, config_path=p.path, role_name="audit", restarted=True, print_func=p.said.append)
        check(len(p.said) == 1 and "configured otherwise since" in p.said[0], f"nor one that was overtaken: {p.said}")
        p.journal_path.write_bytes(kept)
        p.launch()
        check(p.entry()["model"] == "claude-haiku-5-5" and not p.journal_path.exists() and "configured otherwise since" in p.said[0],
              f"whose later choice a start leaves alone: {p.said}")


def test_an_undone_switch_is_no_switch_to_take_up() -> None:
    with project() as p:
        p.cut_off("projection", "workflow")
        role_runtime_own_pane.Switch(str(p.journal_path)).path  # the journal as the command left it
        journal = interrupted_switch.load(p.journal_path)
        runtime_projection.put_back(journal, p.board.document)
        result = p.switch(model="claude-opus-5-5")
        check(getattr(result, "live_session_changed", None) is False and p.runner.sessions_killed() == [],
              f"asking for what the role runs restarts nothing: {result}")


def test_an_undo_leaves_what_was_written_since() -> None:
    """Audit, round 1: whole files put back at a later start took the Director's new model with them."""
    def choose(p: Project, name: str, model: str) -> None:
        raw = json.loads(p.path.read_text())
        next(e for e in raw["roles"] if e["role"] == name)["model"] = model
        p.path.write_text(json.dumps(raw, indent=2, sort_keys=True) + "\n")

    with project() as p:  # the switch never reached the board, and the director was given another model after it
        artifact = p.path.parent.parent / "porter.project.json"
        artifact.write_text(json.dumps({"project": {"role_clis": {"audit": "claude", "director": "claude"}}}))
        p.cut_off("projection", runtime="codex", model="gpt-6-luna")
        check(json.loads(artifact.read_text())["project"]["role_clis"]["audit"] == "codex", "the premise: the artifact says so too")
        choose(p, "director", "claude-opus-5-6")
        p.launch()
        check(json.loads(artifact.read_text())["project"]["role_clis"] == {"audit": "claude", "director": "claude"},
              f"the project artifact names the old runtime again: {artifact.read_text()}")
        check((p.entry()["cli"], p.entry().get("model")) == (["claude"], "claude-opus-5-5") and not p.journal_path.exists()
              and p.entry("director").get("model") == "claude-opus-5-6" and any("undid" in s for s in p.said),
              f"audit's part is undone, the director's choice stays: {p.entry()} {p.entry('director')} {p.said}")
    with project() as p:  # the role itself was given another model since: that key is no longer the switch's
        p.cut_off("projection")
        raw = json.loads(p.path.read_text())
        next(e for e in raw["roles"] if e["role"] == "audit")["model"] = "claude-haiku-5-5"
        p.path.write_text(json.dumps(raw))
        runtime_projection.put_back(interrupted_switch.load(p.journal_path), p.board.document)
        check(p.entry().get("model") == "claude-haiku-5-5", f"a key chosen again since is not taken back: {p.entry()}")
    with project() as p:  # rolled back already, all but its journal
        p.cut_off("projection", runtime="codex", model="gpt-6-luna")
        runtime_projection.put_back(interrupted_switch.load(p.journal_path), p.board.document)
        choose(p, "director", "claude-opus-5-6")
        now = p.path.read_bytes()
        p.launch()
        check(p.path.read_bytes() == now and not p.journal_path.exists() and not any("undid" in s for s in p.said),
              f"an undo already made writes nothing: {p.said}")


def test_every_copy_of_the_declaration_goes_back_with_it() -> None:
    """A workflow-driven tenant names the role's runtime in four files more; a change to one of them since stays."""
    import role_runtime_projection_test as workflow_rig

    for changed_since in (False, True):
        with tempfile.TemporaryDirectory(prefix="s1086-") as tmp:
            tenant = workflow_rig.Tenant(Path(tmp))
            before = tenant.files()
            document, _revision = tenant.board.reader()
            config = team_launcher.load_project_config("porter", tenant.config_path)
            journal = role_runtime.RuntimeJournal(project="porter", role="audit", previous_runtime="claude",
                                                  requested_runtime="codex", config_path=str(tenant.config_path))
            runtime_projection.write_runtime_projection(
                config, config_path=tenant.config_path, role_name="audit", runtime="codex", runner=rig.RuntimeRunner(),
                document=role_runtime.document_with_runtime(document, role="audit", runtime="codex"), journal=journal)
            check(set(tenant.runtimes().values()) == {"codex", "claude"} and tenant.board.runtime_of("audit") == "claude",
                  f"the premise: every file names the new runtime, the board the old: {tenant.runtimes()}")
            if changed_since:
                artifact = json.loads(tenant.artifact.read_text())
                tenant.artifact.write_text(json.dumps({**artifact, "written": "since"}))
            check(runtime_projection.put_back(journal, document) is True and set(tenant.runtimes().values()) == {"claude"}
                  and tenant.preparable(), f"each names the old one again: {tenant.runtimes()}")
            if changed_since:
                check(json.loads(tenant.artifact.read_text()).get("written") == "since", "and what was written since stays")
            else:
                check(tenant.files() == before, "byte for byte, when nothing was written since")
            check(runtime_projection.put_back(journal, document) is False, "a second undo finds nothing to do")


def test_a_reused_pid_and_a_live_switch() -> None:
    with project() as p:  # the pid lives, and is another process than the one that wrote the journal
        pid, start = interrupted_switch.writer_identity(os.getppid())
        p.cut_off("projection", "workflow", "worker_stopped", writer=(pid, start - 1))
        p.launch()
        check(not p.journal_path.exists(), f"a reused pid does not keep a dead switch in flight: {p.said}")
    with project() as p:
        p.cut_off("projection", "workflow", "worker_stopped", writer=interrupted_switch.writer_identity(os.getppid()))
        interrupted_switch.settled(p.config, config_path=p.path, role_name="audit", restarted=True, print_func=p.said.append)
        check(p.journal_path.exists() and p.said == [], f"a switch in flight ends its own journal: {p.said}")


def test_root_has_the_projects_account_do_it() -> None:
    """Root's start skipped the journal without a word (Audit, round 1). Here the process is told it is root, and what
    it runs for the project's account is the real module, in a real process that is not."""
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import threading

    as_root = mock.patch.object(interrupted_switch.os, "geteuid", lambda: 0)
    with project() as p:
        declared = role_runtime.document_with_runtime(p.board.document, role="audit", runtime="codex")

        class Board(BaseHTTPRequestHandler):
            def log_message(self, *_args) -> None: ...

            def do_GET(self) -> None:  # noqa: N802
                raw = json.dumps({"document": declared, "revision": 8}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        server = HTTPServer(("127.0.0.1", 0), Board)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            raw = json.loads(p.path.read_text())
            p.path.write_text(json.dumps({**raw, "board_url": f"http://127.0.0.1:{server.server_port}/"}))
            ran = []

            def runner(argv, **kwargs):
                ran.append(list(argv))
                return subprocess.run(argv, **kwargs)

            with as_root:
                check(interrupted_switch.before_launch(p.config, config_path=p.path, runner=runner, print_func=p.said.append)[1]
                      == [] and ran == [], f"with no journal, nothing is run: {ran}")
            p.cut_off("workflow", runtime="codex", model="gpt-6-luna")
            failing = subprocess.CompletedProcess([], 3, '{"pending": [{"role": "audit", "was_live": false}]}\n', "no such account")
            with as_root:
                _config, none = interrupted_switch.before_launch(p.config, config_path=p.path, runner=lambda *a, **k: failing,
                                                                 print_func=p.said.append)
            check(none == [] and "was not looked at" in p.said[-1] and "exit 3: no such account" in p.said[-1],
                  f"one that failed is said, whatever it answered: {none} {p.said}")
            with as_root:
                config, pending = interrupted_switch.before_launch(p.config, config_path=p.path, runner=runner,
                                                                   print_func=p.said.append)
            role = team_launcher._role_by_name(config, "audit")
            check(len(ran) == 1 and (team_launcher._role_cli_name(role), role.model) == ("codex", "gpt-6-luna")
                  and [item.role for item in pending] == ["audit"] and any("finished recording" in s for s in p.said),
                  f"the configuration follows the board, and root launches from it: {ran} {pending} {p.said}")
            p.said = []
            with as_root:
                interrupted_switch.after_launch(config, pending, config_path=p.path, runner=runner, print_func=p.said.append)
            check(len(ran) == 2 and ran[-1][4] == "after" and p.journal_path.exists() and p.said == [],
                  f"its session is not up on this host, so the journal stays: {ran} {p.said}")
            with as_root:
                interrupted_switch.settled(config, config_path=p.path, role_name="audit", restarted=True, runner=runner,
                                           print_func=p.said.append)
            check(not p.journal_path.exists() and any("finished the interrupted switch of audit to codex" in s for s in p.said),
                  f"and a role root brought back ends it: {p.said}")
        finally:
            server.shutdown()
            server.server_close()


def test_a_new_model_keeps_the_conversation() -> None:
    with project() as p:
        p.record()
        gone = p.switch(dry_run=True)
        check(gone.configured_changed and any(f"starts a fresh conversation: {CONVERSATION}, recorded for it, cannot be resumed"
                                              in s for s in p.said), f"one with nothing stored for it is not promised: {p.said}")
        with stored():
            dry = p.switch(dry_run=True)
        check(dry.configured_changed and any(f"keeps its conversation, {CONVERSATION}" in s for s in p.said),
              f"the dry run says which conversation goes on: {p.said}")
        p.switch()
        check(p.recorded() == CONVERSATION and p.entry()["model"] == "claude-opus-5-6",
              f"a new model on the same runtime leaves the role its conversation: {sorted(x.name for x in p.store().iterdir())}")
        p.switch(model=None, effort="medium")
        check(p.recorded() == CONVERSATION and p.entry()["effort"] == "medium", "and so does a new effort")
        # The conversation's last turn ran the old model: chosen away from since, so no start refuses the role for it.
        from scripts import provider_resume, role_model_selection

        transcript = p.tmp / "transcript.jsonl"
        transcript.write_text(json.dumps({"type": "assistant", "timestamp": "2026-12-01T00:00:00Z", "effort": "high",
                                          "message": {"model": "claude-opus-5-5"}}) + "\n")
        found = mock.patch.object(provider_resume, "claude_session_store_exists", lambda *a, **k: (True, str(transcript)))
        with found:
            check(role_model_selection.role_model_drift(p.config, config_path=p.path) == [],
                  "what the conversation ran before the choice is no drift from it")
            raw = json.loads(p.path.read_text())
            next(e for e in raw["roles"] if e["role"] == "audit").pop("model_selected_at", None)
            p.path.write_text(json.dumps(raw))
            check([d.role for d in role_model_selection.role_model_drift(p.config, config_path=p.path)] == ["audit"],
                  "the premise: without the time of the choice it is")


def test_root_keeps_the_conversation_too() -> None:
    """As root for the owner the record is read and set aside by descriptor; whose it is decides the same way."""
    from scripts import owner_writes, stopped_project_model_repair, tenant_paths

    for recorded_by, kept in (("claude", True), ("codex", False)):
        with project() as p:
            p.record(runtime=recorded_by)
            read, aside = [], []
            with mock.patch.object(owner_writes, "root_writes_for", lambda _owner: True), \
                    mock.patch.object(owner_writes, "within_owner_root", lambda *_a: True), \
                    mock.patch.object(owner_writes, "owner_root", lambda *_a: p.tmp), \
                    mock.patch.object(owner_writes, "supersede_owner_record", lambda _account, path: aside.append(path.name)), \
                    mock.patch.object(runtime_return_records, "keep_left_record", lambda *_a, **_k: None), \
                    mock.patch.object(tenant_paths, "remove_file", lambda *_a: None), \
                    mock.patch.object(tenant_paths, "read_file",
                                      lambda _root, path: read.append(path) or Path(path).read_bytes()):
                stopped_project_model_repair.clear_role_records(
                    p.config, p.role(), pane_state_dir=p.path.parent / "pane-state", keep_own=True)
            check(read and (aside == []) is kept,
                  f"a {recorded_by} record of a claude role is {'kept' if kept else 'set aside'}, read by descriptor: {aside}")


def test_another_runtime_says_what_becomes_of_the_conversation() -> None:
    with project() as p:
        p.record()
        p.switch(runtime="codex", model="gpt-6-luna")
        check(p.recorded() == "" and any("starts a fresh conversation on codex" in s and CONVERSATION in s
              and "resumes if it returns to claude" in s for s in p.said), f"away: said, by id, and set aside: {p.said}")
        p.switch(runtime="claude", model="claude-opus-5-6")
        check(any(f"returns to {CONVERSATION}" in s for s in p.said), f"and back: {p.said}")
    with project() as p:
        p.switch()
        check(any("none is recorded for it" in s for s in p.said), f"a role with none is not told of one: {p.said}")


def test_an_undone_switch_resumes_the_conversation() -> None:
    with project() as p:
        p.record()

        def start(role, *, config, pane_state_dir, runner):
            """A CLI that exits on the new model: the start reads a failed resume and sets the conversation aside."""
            if role.model == "claude-opus-5-6":
                team_launcher.clear_session_record_for_role(role, team_launcher.role_session_dir(config, role))
                return 1
            return rig._fake_start(role, config=config, pane_state_dir=pane_state_dir, runner=runner)

        before = p.path.read_bytes()
        refused = p.switch(start=start)
        check(isinstance(refused, str) and "the switch was undone" in refused and p.path.read_bytes() == before
              and p.recorded() == CONVERSATION, f"the undone role is back in the conversation it was in: {refused}")


@contextmanager
def own_pane(p: Project, *, others: tuple[int, ...] = (), arms: str = "", start_problem: tuple[str, ...] = (),
             resumable: str = ""):
    """`audit`'s own pane runs the command; its successor and the checks of its pane are stood in."""
    seen = SimpleNamespace(armed=[], released=[], order=[])
    child = SimpleNamespace(pid=os.getppid())

    def arm(config, role, **kwargs):
        if not arms:
            seen.armed.append(kwargs)
            role_self_restart._ARMED[(config.project, role.role)] = SimpleNamespace(
                role=role.role, transaction="t1086", child=child, log=p.tmp / "log", record=p.tmp / "record")
        return arms

    def release(config, restart, **_kwargs):
        role_self_restart._ARMED.clear()
        seen.released.append(restart.role if restart is not None else None)
        return ""

    with mock.patch.object(role_self_restart, "own_pane_role", lambda c, roles, **k: roles[0]), \
            mock.patch.object(role_restart, "other_work", lambda pane, root: list(others)), \
            mock.patch.object(role_restart, "_name", lambda pid, root: "pytest"), \
            mock.patch.object(role_restart, "launch_preflight", lambda *a, **k: list(start_problem)), \
            mock.patch.object(role_self_restart, "arm_successor", arm), \
            mock.patch.object(team_launcher, "_resume_preflight_allows_attempt", lambda *a, **k: (not resumable, resumable)), \
            mock.patch.object(role_self_restart, "release_armed", release):
        yield seen


def test_its_own_pane_is_handed_over_never_ended_here() -> None:
    def busy(*_a, **_k):
        return True

    with project() as p:
        p.record()
        with own_pane(p) as seen:
            dry = p.switch(dry_run=True, busy_check=busy)
            check(getattr(dry, "configured_changed", False) and seen.armed == []
                  and any("this command's own pane" in s for s in p.said),
                  f"the turn running the command is not the pane being busy, and the dry run says how: {dry} {p.said}")
            result = p.switch(busy_check=busy)
        check(getattr(result, "handed_over", "") == "t1086" and seen.released == ["audit"] and seen.armed[0]["resume"] is True
              and p.runner.sessions_killed() == [] and p.runner.sessions_started() == [],
              f"handed to a successor on its conversation, nothing ended or started here: {result} {seen}")
        journal = json.loads(p.journal_path.read_text())
        check(journal["steps_applied"] == ["projection", "workflow"] and journal["writer"][0] == os.getppid(),
              f"the board last, and the journal is the successor's from there: {journal['steps_applied']} {journal['writer']}")
        check("its pane ends once this command exits" in result.describe(), result.describe())
    with project() as p:
        p.record()
        with own_pane(p) as seen:
            p.switch(runtime="codex", model="gpt-6-luna")
        check(seen.armed and seen.armed[0]["resume"] is False, "another runtime is handed over without a conversation")


def test_other_work_in_its_own_pane_refuses_even_forced() -> None:
    with project() as p, own_pane(p, others=(4110,)) as seen:
        for forced in ({}, {"force": True, "reason": "the refusal offered it"}):
            refused = p.switch(**forced)
            check(isinstance(refused, str) and "runs work besides it (pid 4110 pytest)" in refused
                  and "--force" not in refused and seen.armed == [], f"refused, and --force not offered: {refused}")
    with project() as p:
        refused = p.switch(busy_check=lambda *a, **k: True)
        check(isinstance(refused, str) and "pass --force with" in refused, f"another role's turn still offers it: {refused}")


def test_the_dry_run_refuses_what_the_switch_would() -> None:
    """Audit, round 1: "every check passed", and then a conversation with nothing stored for it refused the switch."""
    with project() as p:
        p.record()
        with own_pane(p, resumable="its transcript is gone") as seen:
            answers = [p.switch(dry_run=dry) for dry in (True, False)]
            check(all(isinstance(a, str) and "cannot be restarted on its own conversation (its transcript is gone)" in a
                      for a in answers) and seen.armed == [], f"the same refusal, dry run or not: {answers}")
            other = p.switch(runtime="codex", model="gpt-6-luna", dry_run=True)
            check(getattr(other, "configured_changed", False), f"another runtime does not resume it, so it does not refuse: {other}")


def test_nothing_is_left_changed_when_it_cannot_be_handed_over() -> None:
    cases = (("no successor", dict(arms="the successor executor for audit did not arm"), "", "did not arm"),
             ("a start that would fail", dict(start_problem=("codex is not on the PATH",)), "", "not on the PATH"),
             ("a refusing board", {}, "revision moved", "revision moved"),
             ("a board refusing a new model alone", {}, "revision moved", "revision moved"))
    for name, stand, board_refuses, why in cases:
        with project() as p:
            p.record()
            p.board.fail_apply = board_refuses
            before = p.path.read_bytes()
            with own_pane(p, **stand) as seen:
                refused = p.switch() if "alone" in name else p.switch(runtime="codex", model="gpt-6-luna")
            check(isinstance(refused, str) and why in refused and "its pane was not ended" in refused
                  and p.path.read_bytes() == before and p.board.revision == 7 and not p.journal_path.exists()
                  and p.recorded() == CONVERSATION and seen.released == ([] if name == "no successor" else [None]),
                  f"{name}: undone whole, its successor cancelled, its conversation untouched: {refused} {seen.released}")


def test_a_board_write_that_lands_after_its_answer_was_lost_is_a_switch() -> None:
    for late, words in ((0, "the write is there at the first read"), (2, "the write lands while it is waited for")):
        with project() as p, own_pane(p) as seen, mock.patch.object(role_runtime_own_pane, "LANDING_POLL_SECONDS", 0.01):
            take, read, reads = p.board.configure_workflow, p.board.reader, []

            def lost(document, *, expected_revision, dry_run=False):
                if dry_run:
                    return take(document, expected_revision=expected_revision, dry_run=True)
                p.waiting = (document, expected_revision)
                raise RuntimeError("board write failed") from TimeoutError("timed out")

            def answer(**_kwargs):
                reads.append(1)
                if len(reads) == late + 1:
                    take(p.waiting[0], expected_revision=p.waiting[1])
                return read()

            p.board.configure_workflow = lost
            with mock.patch.object(p.board, "reader", lambda **k: answer(**k) if hasattr(p, "waiting") else read()):
                result = p.switch(runtime="codex", model="gpt-6-luna")
            check(getattr(result, "handed_over", "") and seen.released == ["audit"] and p.entry()["model"] == "gpt-6-luna",
                  f"{words}, so the role is handed over and its files stay: {result}")
    with project() as p, own_pane(p) as seen, mock.patch.object(role_runtime_own_pane, "LANDING_POLL_SECONDS", 0.01), \
            mock.patch.object(role_runtime_own_pane, "LANDING_SECONDS", 0.1):
        before = p.path.read_bytes()
        take = p.board.configure_workflow

        def never(document, *, expected_revision, dry_run=False):
            if dry_run:
                return take(document, expected_revision=expected_revision, dry_run=True)
            raise TimeoutError("timed out")

        p.board.configure_workflow = never
        refused = p.switch(runtime="codex", model="gpt-6-luna")
        check(isinstance(refused, str) and "timed out" in refused and p.path.read_bytes() == before
              and seen.released == [None], f"one that never lands is undone: {refused}")


def test_a_successor_puts_back_only_what_the_files_alone_say() -> None:
    with project() as p:
        p.record()
        before = p.cut_off("projection", "workflow")
        same = role_runtime_own_pane.Switch(str(p.journal_path))
        check(same.begin() == "" and same.put_back(p.said.append) and p.path.read_bytes() == before,
              "a new model is put back byte for byte")
    with project() as p:
        p.cut_off("projection", "workflow", runtime="codex", model="gpt-6-luna")
        now = p.path.read_bytes()
        other = role_runtime_own_pane.Switch(str(p.journal_path))
        check(other.begin() == "" and not other.put_back(p.said.append) and p.path.read_bytes() == now,
              "another runtime is not: the board declares it, and only the ended Director could say otherwise")
        other.left("start 3 exited 1", "switchyard recover-display porter", p.said.append)
        journal = json.loads(p.journal_path.read_text())
        check(journal["rollback_problems"] == ["start 3 exited 1"] and "recover-display porter" in journal["recovery"],
              f"and its journal says what brings the role back: {journal['recovery']}")
    with project() as p:
        p.cut_off("projection")
        half = role_runtime_own_pane.Switch(str(p.journal_path))
        check("does not say it was recorded" in half.begin(), "a journal the command never finished ends no pane")


def test_a_successor_that_gave_up_no_longer_holds_the_journal() -> None:
    """SYRD-1144: it said "stopped, run this" while still in flight, and a start run then skipped the journal."""
    other = fixture_processes.standin(["sleep", "600"])
    try:
        with project() as p:
            p.cut_off("projection", "workflow", runtime="codex", model="gpt-6-luna",
                      writer=interrupted_switch.writer_identity(other.pid))
            successor = role_runtime_own_pane.Switch(str(p.journal_path))
            check(successor.begin() == "", "the premise: the journal the successor was handed")
            successor.ended(p.said.append)
            p.launch()
            check(p.journal_path.exists() and p.said == [], f"while it is still trying, a start leaves it: {p.said}")
            successor.left("start 3 exited 1", "switchyard recover-display porter", p.said.append)
            p.launch()
            check(other.poll() is None and not p.journal_path.exists()
                  and any("finished the interrupted switch of audit to codex" in s for s in p.said),
                  f"once it has given up, a start finishes the switch, though its process has not exited: {p.said}")
    finally:
        other.kill()
        other.wait()


def main() -> int:
    for name, case in sorted(globals().items()):
        if name.startswith("test_") and callable(case):
            case()
    print(f"interrupted_switch_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
