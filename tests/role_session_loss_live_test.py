#!/usr/bin/env python3
"""SYRD-1155: a role is not left without a session when its provider runs out of quota.

On syrd (2026-12-24, release 8c5fcfae) Claude's 5-hour limit ran out. Three implementers were moved to a fallback, and the
model switch for their ticket right after it ended the new pane and "exited 1": no session for up to 53 minutes. The
launcher had refused, with a reason nobody saw: the new pane had had no turn, so no conversation was recorded for the
ticket, and a fresh start "would erase" it.

Real here: the listener's own passes (`listen_once`), the switch helper as the child process it is, the launcher's start,
a private tmux server, the board and its database. Stand-ins: the CLIs (programs that wait), and the pane's own registrar.

* `declared`, `ranked`, `another_ticket`: the three roles of that day. Each ends on its fallback with one start, the
  right model for its ticket's level, and the ticket's notice once.
* `level_table_changed`, `model_unseen`, `unrecorded`: no second choice for the same level, and never a switch to a held provider.
* `no_turn`: a level's model switch on a pane that has had no turn starts the new model, fresh.
* `cannot_start`: a fallback whose program dies. The Director is told with the launcher's own words, the role is started
  again at once, and when the hold ends it comes back on its primary with its notice delivered once.
* `level_fails`: a level's model whose program dies; the role is back at once on the fallback it was on.
* `switch_retry`: a fallback that dies once; the retry is recorded as the switch it was.
* `mid_ticket`, `mid_restore`: a session lost in the middle of a ticket; started again, the role is told to go on with it.
* `fallback_dies`: a recorded fallback that stops starting; the primary is recorded again with its start.
* `earlier_first`: down with two providers out; it returns on the earlier fallback when that one is free first.
* `gives_up`: when that fails as well, the Director is told and nothing more is tried.
* `paused`, `drained`, `stopped`, `role_stopped`: no start while that stands, and none at all for a role somebody stopped.
* `person_first`: a person's own restart closes the loss.
* `board_away`, `in_flight`, `person_unregistered`: a start refused for what passes by itself uses up no try, and nobody
  is told. `refused`: what a person has to settle is told once, and the start is made when it is settled.
* `stop_before_pane`, `stop_after_pane`: `switchyard stop` during a start leaves nothing running.
* `had_turn`: a pane that has had a turn, with no conversation on record, is not ended for another model.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

import provider_fallback_live_start_test as rig  # noqa: E402  (isolates the tmux bus)
import fixture_processes  # noqa: E402

check, text = rig.check, rig.text
for name in [key for key in os.environ if key.startswith(("TICKET_BOARD_", "SWITCHYARD_"))]:
    if not name.startswith("SWITCHYARD_TEST_FIXTURE_"):  # the run's own mark: how what it starts is stopped (SYRD-1270)
        del os.environ[name]

LOW, MEDIUM = "gemini-4-neon-low", "gemini-4-neon-medium"
#: The helper as the listener starts it, but for this account's real home and lock directory.
HELPER = """import sys, time
from pathlib import Path
sys.dont_write_bytecode = True
sys.path.insert(0, {root!r})
from scripts import provider_fallback_switch as helper, role_restart, role_self_restart, team_launcher as launcher
tmp = Path({tmp!r})
launcher._owner_home_for_auth = lambda *_a, **_k: tmp / "home"
role_self_restart.lock_path = lambda _c, r: tmp / "locks" / f"{{r.role}}.lock"
role_restart.REGISTER_TIMEOUT_SECONDS = 20.0
with open(tmp / "helper.log", "a") as log:
    print(*sys.argv[1:], file=log)
answered = helper.main()
sys.stdout.flush()
time.sleep(3)  # its new pane is registered and the board has not recorded the switch: listener passes run here too
raise SystemExit(answered)
"""


class Tenant(rig.Project):
    """The rig's project, driven by whole listener passes that start the helper themselves."""

    def __init__(self, tmp: Path, cluster: Any, *, fallbacks: Any, primary: str = "claude", app: str = "") -> None:
        os.environ["SHELL"] = "/bin/sh"  # as live panes have it: the pane's process is the CLI, not a shell above it
        super().__init__(tmp, cluster, "agy")
        self.primary = primary
        for cli in rig.MODELS:  # as the real ones do when asked for their models or usage without an account
            self.program(cli, f"#!{sys.executable}\nimport sys, time\nif len(sys.argv) > 1 and sys.argv[1] in "
                              "('models', 'usage', '--version'): sys.exit(1)\ntime.sleep(600)\n")
        from assigned_implementation_queue_test import workflow

        document = workflow(ROOT)
        for role in document["roles"]:
            if role["name"] == "main":
                role.update(runtime=primary, ephemeral=True, fallbacks=fallbacks)
            if role["name"] == "app":
                role.update(runtime=app or primary)
        self.app.apply_workflow(document, expected_revision=1, dry_run=False, caller_role="director")
        entry = json.loads(self.config_path.read_text())
        entry["roles"][0].update(cli=[primary], live_commands=[primary], model=rig.MODELS[primary])
        entry["roles"][0]["env"]["TICKET_BOARD_URL"] = self.base
        (tmp / "app").mkdir()
        entry["roles"].append({**entry["roles"][0], "role": "app", "workdir": str(tmp / "app"), "slot": 1, "target": "pgu-app:0.0",
                               "tmux_session": "pgu-app"})
        self.config_path.write_text(json.dumps(entry))
        self.config = self.launcher.load_project_config("pgu", self.config_path)
        self.role = next(r for r in self.config.roles if r.role == "main")
        self.start_app()  # the project is up

        registry = tmp / "registry"
        registry.mkdir()
        (registry / "pgu.json").write_text(json.dumps({"config_path": str(self.config_path)}))
        os.environ.update(SWITCHYARD_PROJECT_REGISTRY_DIR=str(registry), TICKET_BOARD_PROCESS_AUTHORITY="1",
                          TICKET_BOARD_PANE_STATE_DIR=str(tmp / "panes"),  # the helper's own default is this account's real one
                          TICKET_BOARD_FALLBACK_SWITCH_BACKOFF_SECONDS="0")
        helper = tmp / "helper.py"
        helper.write_text(HELPER.format(root=str(ROOT), tmp=str(tmp)))
        from scripts.ticket_board import complexity_session, provider_fallback

        modules = [complexity_session, provider_fallback]
        try:
            from scripts.ticket_board import role_session_loss

            role_session_loss.RETRY_SECONDS = role_session_loss.REFUSED_RETRY_SECONDS = 0.0
            modules.append(role_session_loss)
        except ImportError:  # the release this is shown to fail on
            pass
        for module in modules:
            module.SWITCH_SCRIPT = helper
        self.listener.fallback_switcher = None
        # The live starts outlasted this: the notice was due while the switch was still unrecorded. Scaled down with it.
        self.listener.activity_gate.__self__.LAUNCHER_SEED_SETTLE_SECONDS = 1.0
        self.closing = threading.Event()
        self.lock = threading.Lock()
        self.registrar = threading.Thread(target=self.keep_registering, daemon=True)
        self.registrar.start()

    # -- the pane's own registrar -------------------------------------------------------------------------------
    def keep_registering(self) -> None:
        while not self.closing.wait(0.2):
            try:
                self.register()
            except Exception:  # a pane that is just ending
                pass

    def register(self) -> None:
        with self.__dict__.get("lock") or threading.Lock():
            super().register()

    def start_primary(self) -> None:
        rc = self.launcher.ensure_visible_role_session_for_viewer(
            self.role, mode="attach-or-start", session_dir=self.launcher.role_session_dir(self.config, self.role),
            pane_state_dir=self.tmp / "panes", bin_user="", runner=subprocess.run)
        self.wait(lambda: rc == 0 and self.running() == self.primary and self.registered(), "the primary runs")

    def registered(self) -> bool:
        row = self.aconn.execute("SELECT process_pid FROM ticket_board.role_runtime_assignments WHERE role = 'main'").fetchone()
        return bool(row) and row[0] == self.launcher.pane_pid_for_role(self.role)

    def send(self, target: str, message: str) -> dict:
        """A role given a ticket goes on working at it: an ended turn would bring reminders."""
        answer = super().send(target, message)
        if not message.startswith("/"):
            self.store.write(target, "busy", source="claude.UserPromptSubmit")
            if self.running() == "claude":  # its hook records the conversation; agy's is found at the first turn's end
                record = self.launcher.role_session_dir(self.config, self.role) / self.launcher.session_file_name(target)
                record.parent.mkdir(parents=True, exist_ok=True)
                record.write_text(json.dumps({"target": target, "session_id": "s-1", "source": "claude.SessionStart",
                                              "payload": {"hook_event_name": "SessionStart"}}))
        return answer

    # -- what the test asks --------------------------------------------------------------------------------------
    @staticmethod
    def wait(done: Any, what: str, seconds: float = 90) -> None:
        end = time.monotonic() + seconds
        while not done():
            check(time.monotonic() < end, f"in time: {what}")
            time.sleep(0.1)

    def helpers(self) -> list[str]:
        """Every start of the helper so far: its action and the setting it was given."""
        path = self.tmp / "helper.log"
        lines = path.read_text().splitlines() if path.exists() else []
        out = []
        for words in (line.split() for line in lines):
            named = {flag: words[words.index(flag) + 1] for flag in ("--runtime", "--model") if flag in words}
            out.append(" ".join([words[0], *named.values()]))
        return out

    def helper_also(self, code: str) -> None:
        """The helper runs `code` first: what a test changes in its process."""
        path = self.tmp / "helper.py"
        path.write_text(path.read_text().replace("answered = helper.main()\n", code + "\nanswered = helper.main()\n"))

    def stop_project(self) -> None:
        """`switchyard stop`, but for the project's windows, which this rig has none of."""
        from scripts import presentation_controller, project_stop

        with mock.patch.object(presentation_controller, "stop_presentation", lambda *_a, **_k: 0):
            check(project_stop.stop_project(self.config, print_func=lambda _line: None) == 0, "the stop is clean")

    def start_app(self) -> None:
        self.tmux("new-session", "-d", "-s", "pgu-app", "sleep 600")

    def children(self) -> list[Any]:
        found = [getattr(self.listener, name, None) for name in ("_provider_fallback_child", "_role_start_child")]
        found += (self.listener.session_clear.__dict__.get("_complexity_switch_children") or {}).values()
        return [child for child in found if child is not None]

    def one_pass(self, *, due: bool = True) -> None:
        if due:
            self.aconn.execute("UPDATE ticket_board.ticket_notification_queue SET next_attempt_at = clock_timestamp() "
                               "WHERE target_role = 'main'")
        self.listener.listen_once(max_notifications=100000)
        time.sleep(0.15)

    def passes(self, count: int = 6) -> None:
        """Listener passes. They go on while a helper works, as the real ones do, once the role's pane is a new one."""
        for _ in range(count):
            before = self.launcher.pane_pid_for_role(self.role)
            self.one_pass()
            for child in self.children():
                while child.poll() is None:
                    if self.launcher.pane_pid_for_role(self.role) not in (None, before) and self.registered():
                        self.one_pass()
                    time.sleep(0.1)

    def until(self, done: Any, what: str) -> None:
        end = time.monotonic() + 120
        while not done():
            check(time.monotonic() < end, f"in time: {what}: helpers={self.helpers()} told={self.told_director()} "
                                          f"running={self.running()!r}")
            self.passes(1)

    def told_main(self) -> list[str]:
        return [message for target, message in self.sent if target == self.role.target and not message.startswith("/")]

    def rate(self, ticket: str, level: int) -> None:
        self.aconn.execute("SELECT set_config('ticket_board.actor_role', 'director', false)")
        self.aconn.execute("INSERT INTO ticket_board.ticket_complexity (ticket_id, complexity) VALUES (%s, %s) "
                           "ON CONFLICT (ticket_id) DO UPDATE SET complexity = EXCLUDED.complexity", (ticket, level))

    def applied(self) -> list[str]:
        """What the board recorded about the ticket's level and the model it was given."""
        return [text(r[0]) for r in self.aconn.execute(
            "SELECT concat_ws(' ', a.complexity, a.runtime, a.model, a.applied, a.ignored_reason) "
            "FROM ticket_board.ticket_complexity_applications a ORDER BY a.id").fetchall()]

    def argv(self) -> list[str]:
        return [word for argv in self.launcher.process_tree_argvs(self.launcher.pane_pid_for_role(self.role) or 0) for word in argv]

    def loss(self) -> tuple[int, str] | None:
        row = self.aconn.execute("SELECT attempts, coalesce(end_reason, '') FROM ticket_board.role_session_losses "
                                 "WHERE role = 'main' ORDER BY id DESC LIMIT 1").fetchone()
        return (row[0], text(row[1])) if row else None

    def app_runs(self, runtime: str) -> None:
        """The project's other role, registered on its pane."""
        from scripts.ticket_board.peer_identity import read_process

        pane = read_process(int(self.tmux("display-message", "-p", "-t", "=pgu-app:0.0", "#{pane_pid}").stdout))
        self.app.register_runtime_assignment(
            role="app", runtime=runtime, target="pgu-app:0.0", worktree=str(self.tmp / "app"), session_dir=str(self.tmp),
            process_pid=pane.pid, process_start_time=pane.start_time, process_uid=os.getuid(), expected_generation=0)

    def quota(self, runtime: str, role: str = "main", limit: str = "five_hour", session: str = "s-1",
              resets: float | None = 3 * 86400) -> int:
        """`runtime` refuses the role's turn, as `out_of_quota` has Claude do, and says when it resets (in seconds), or not."""
        self.store.write(f"pgu-{role}:0.0", "idle", source=f"{runtime}.StopFailure")
        row = self.aconn.execute("SELECT generation, process_pid, process_start_time FROM "
                                 "ticket_board.role_runtime_assignments WHERE role = %s", (role,)).fetchone()
        now = rig.datetime.now(rig.timezone.utc)
        noted = self.conn.execute("SELECT ticket_board.note_provider_quota(%s, %s::jsonb)", (role, json.dumps({
            "runtime": runtime, "generation": row[0], "pid": row[1], "start_time": row[2], "session": session,
            "target": f"pgu-{role}:0.0", "source": f"{runtime}.StopFailure", "observed_at": now.isoformat(),
            "turn": f"stopfailure:{now.timestamp()}", "message": "You've hit your limit", "limit": limit,
            "account": rig.ACCOUNT if runtime == "claude" else "b" * 32,
            "reset_at": resets and (now + rig.timedelta(seconds=resets)).isoformat()}),)).fetchone()[0]
        noted = json.loads(text(noted)) if not isinstance(noted, dict) else noted
        check(noted.get("began") or noted.get("renewed"), f"the hold began: {noted}")
        return noted["hold"]

    def hold_ends(self, runtime: str = "") -> None:
        """The provider's limit resets: every hold on it (or on all), ended or not, is past its deadline."""
        self.aconn.execute("UPDATE ticket_board.provider_quota_holds SET deadline = clock_timestamp() - interval '1 second', "
                           "reset_at = clock_timestamp() - interval '1 minute' WHERE %s IN ('', runtime)", (runtime,))

    def close(self) -> None:
        self.closing.set()
        self.registrar.join()
        for child in self.children():
            child.kill()
            child.wait()
        super().close()


def settled(p: Tenant, ticket: str, model: str, starts: list[str], cli: str = "agy") -> None:
    """The role runs, on `model`, after exactly those starts, and was given its ticket once."""
    p.until(lambda: p.told_main(), "the ticket reaches the role")
    p.passes(3)
    check(p.alive() and p.running() == cli, f"the role has its session: running={p.running()!r} helpers={p.helpers()} "
                                            f"told={p.told_director()}")
    check(model in p.argv(), f"on {model}: {p.argv()} {p.helpers()} {p.applied()}")
    check(p.helpers() == starts, f"with these starts and no other: {p.helpers()}")
    check(len(p.told_main()) == 1 and ticket in p.told_main()[0], f"the ticket's notice reached it once: {p.told_main()}")


def declared(p: Tenant) -> None:
    """main: on its first fallback (claude) when that ran out too. The second switch went back to claude."""
    ticket = p.ticket()
    p.rate(ticket, 3)
    p.start_primary()
    p.quota("codex")
    p.until(lambda: p.told_main(), "the first fallback has the ticket")
    check(p.running() == "claude", f"on the first fallback: {p.running()!r} {p.helpers()}")
    # Submitted, and back from Audit as claude's limit is reached: that notice waits for the switch.
    for operation, actor, said in (("submit_to_audit_without_commit", "main", {"reason": "finished"}),
                                   ("audit_kick_back", "audit", {"reason": "not yet"})):
        p.fixture.post_json(p.base, f"/api/tickets/{ticket}/actions/{operation}", said, caller=actor)
    before = p.helpers()
    p.sent.clear()
    p.quota("claude")
    settled(p, ticket, MEDIUM, [*before, f"switch agy {MEDIUM}"])
    check(not p.told_director(), f"nothing failed: {p.told_director()}")


def ranked(p: Tenant) -> None:
    """app: a level 2 ticket on a ranked fallback. The second switch chose from the primary's model, still on record."""
    ticket = p.ticket()
    p.rate(ticket, 2)
    p.start_primary()
    p.quota("claude")
    settled(p, ticket, LOW, [f"switch agy {LOW}"])
    check(p.fallback_state()["fallback_level"] == 2 and not p.told_director(), f"{p.fallback_state()} {p.told_director()}")


def level_table_changed(p: Tenant) -> None:
    """The model comes with the fallback: the level's table is not asked a second time when the notice is due."""
    ticket = p.ticket()
    p.rate(ticket, 2)
    p.start_primary()
    p.quota("claude")
    p.one_pass()
    p.fixture.post_json(p.base, "/api/tickets/actions/set_complexity_config",
                        {"mappings": {"agy:gemini": {"2": {"model": MEDIUM}}}, "reason": "a test"}, caller="director")
    settled(p, ticket, LOW, [f"switch agy {LOW}"])


def model_unseen(p: Tenant) -> None:
    """A pane whose process does not show its model (a shell above it, say) is not started on the same model again."""
    from scripts.ticket_board import listener_health

    ticket = p.ticket()
    p.rate(ticket, 2)
    p.start_primary()
    p.quota("claude")
    with mock.patch.object(listener_health, "model_of", lambda *_a, **_k: None):
        settled(p, ticket, LOW, [f"switch agy {LOW}"])


def unrecorded(p: Tenant) -> None:
    """A listener restarted while the switch ran never records it, so the ticket's model is chosen as on the primary: a
    Claude one, whose allowance on agy is used up as well. No switch goes there."""
    ticket = p.ticket()
    p.rate(ticket, 2)
    p.app_runs("agy")
    p.quota("agy", "app", limit="claude")
    p.start_primary()
    p.quota("claude")
    p.one_pass()
    child = p.listener._provider_fallback_child
    p.wait(lambda: child.poll() is not None and p.running() == "agy" and p.registered(), "the switch is done")
    p.listener._provider_fallback_child = None
    p.until(lambda: p.told_main(), "the ticket reaches the role")
    p.passes(2)
    check(p.running() == "agy" and p.helpers() == [f"switch agy {LOW}"], f"nothing goes to claude: {p.helpers()} {p.running()!r}")
    check([line for line in p.applied() if "is held" in line], f"and the ticket says why: {p.applied()}")


def another_ticket(p: Tenant) -> None:
    """ops: the fallback's level came from a lower-numbered ticket it was not on, and the second switch put it right."""
    other, ticket = p.ticket(), p.ticket()
    p.rate(other, 2)
    p.rate(ticket, 3)
    from scripts.ticket_board import provider_fallback

    # The role is on the higher-numbered one: the other was put off, and came back when that was already its active ticket.
    p.fixture.post_json(p.base, f"/api/tickets/{other}/actions/defer", {}, caller="director")
    p.fixture.post_json(p.base, f"/api/tickets/{other}/actions/route", {"assignee": "main"}, caller="director")
    active = [text(r[0]) for r in p.conn.execute("SELECT ticket_id FROM ticket_board.serial_queue() WHERE implementer = 'main' AND active")]
    check(active == [ticket] == provider_fallback._in_flight_tickets_for_role(p.conn, "main"),
          f"main is on {ticket}, and {other} only waits (SYRD-1167): {active}")
    p.start_primary()
    p.quota("claude")
    p.until(lambda: any(ticket in message for message in p.told_main()), "the active ticket reaches the role")
    check(p.fallback_state()["fallback_level"] == 3 and MEDIUM in p.argv(), f"the active ticket's level: {p.fallback_state()} {p.argv()}")
    check(p.helpers()[0] == f"switch agy {MEDIUM}" and p.alive() and not p.told_director(),
          f"right at the first start: {p.helpers()} {p.told_director()}")


def no_turn(p: Tenant) -> None:
    """The start itself: another level's ticket reaches the fallback pane before it has had a turn."""
    ticket = p.ticket()
    p.rate(ticket, 2)
    p.start_primary()
    p.quota("claude")
    p.one_pass()
    check(len(p.children()) == 1 and not p.told_main(), f"the switch is under way: {p.children()} {p.told_main()}")
    p.rate(ticket, 3)  # Audit, or the Director, raises it meanwhile
    settled(p, ticket, MEDIUM, [f"switch agy {LOW}", f"apply-model agy {MEDIUM}"])
    check(not p.told_director(), f"nothing failed: {p.told_director()}")


def broken(p: Tenant) -> str:
    """The fallback's program dies at its start, twice: the role is down and waits for the hold."""
    ticket = p.ticket()
    p.rate(ticket, 2)
    p.start_primary()
    p.quota("claude")
    p.program("agy", "#!/bin/sh\necho no display >&2\nexit 3\n")
    return ticket


def cannot_start(p: Tenant) -> None:
    ticket = broken(p)
    p.until(lambda: len(p.told_director()) == 2, "both failed starts are told")
    first, second = p.told_director()
    check("exited 1: main is configured for fresh sessions per ticket" in first and ("no such session" in first or "did not leave a live" in first),
          f"the launcher's own words, to the last: {first}")
    check("starts main again by itself" in first and "restart-role pgu main --while-holding" in first, f"and what is next: {first}")
    check("could not start it again" in second and "exited 1: " in second and "hold ends" in second, second)
    p.passes(4)
    check(p.helpers() == [f"switch agy {LOW}", f"start agy {LOW}"] and not p.alive() and p.loss() == (1, ""),
          f"nothing more while the hold stands: {p.helpers()} {p.loss()}")
    # A listener that was restarted meanwhile knows it too.
    p.listener.__dict__.pop("_role_start_next_ask", None)
    p.listener.session_clear.__dict__.pop("_complexity_failed_switches", None)
    p.hold_ends()
    p.until(lambda: p.told_main(), "the role has its ticket")
    p.passes(3)
    # One start on its primary; the level's own model then follows as at any hand-off.
    check(p.running() == "claude" and p.helpers()[2] == "start" and p.loss()[1] == "started"
          and all(line.startswith("apply-model claude ") for line in p.helpers()[3:]) and len(p.helpers()) <= 4,
          f"back on its primary: {p.running()!r} {p.helpers()} {p.loss()}")
    check(len(p.told_main()) == 1 and ticket in p.told_main()[0], f"its ticket's notice, once: {p.told_main()}")
    check(p.fallback_state()["mode"] == "primary" and len(p.told_director()) == 2, f"{p.fallback_state()} {p.told_director()}")


def earlier_first(p: Tenant) -> None:
    """main that day: its primary and its first fallback both out, the second cannot start, and the first resets first."""
    ticket = p.ticket()
    p.rate(ticket, 3)
    p.start_primary()
    p.quota("codex")
    p.until(lambda: p.told_main(), "the first fallback has the ticket")
    p.quota("claude")
    p.program("agy", "#!/bin/sh\nexit 3\n")
    p.until(lambda: p.loss() == (1, ""), "down until a hold ends")
    p.passes(3)
    before = p.helpers()
    p.hold_ends("claude")
    p.until(lambda: p.running() == "claude" and p.loss()[1] == "started", "back on the first fallback")
    p.passes(2)
    state = p.fallback_state()
    check(p.helpers()[len(before):] == [f"start claude {rig.MODELS['claude']}"], f"one start: {p.helpers()}")
    check((state["mode"], state["active_runtime"], state["fallback_index"], state["primary_runtime"]) ==
          ("fallback", "claude", 1, "codex"), f"recorded as that fallback: {state}")


def level_fails(p: Tenant) -> None:
    """A level's model whose program dies: the role is back at once on the fallback it was on, with its ticket."""
    ticket = p.ticket()
    p.rate(ticket, 2)
    p.start_primary()
    p.program("agy", f"#!{sys.executable}\nimport sys, time\nif {MEDIUM!r} in sys.argv: sys.exit(3)\ntime.sleep(600)\n")
    p.quota("claude")
    p.one_pass()
    p.rate(ticket, 3)
    settled(p, ticket, LOW, [f"switch agy {LOW}", f"apply-model agy {MEDIUM}", f"start agy {LOW}"])
    said = p.told_director()
    check(len(said) == 1 and "so no conversation of it exists" in said[0] and "starts main again by itself" in said[0], said)
    check(p.loss() == (0, "started") and p.fallback_state()["active_model"] == LOW, f"{p.loss()} {p.fallback_state()}")


def switch_retry(p: Tenant) -> None:
    """A fallback that dies once: started again at once, and recorded as the switch it was."""
    ticket = p.ticket()
    p.rate(ticket, 2)
    p.start_primary()
    p.quota("claude")
    p.program("agy", DIES_ONCE % str(p.tmp / "once"))
    settled(p, ticket, LOW, [f"switch agy {LOW}", f"start agy {LOW}"])
    state = p.fallback_state()
    check((state["mode"], state["active_model"], state["fallback_level"]) == ("fallback", LOW, 2) and p.loss() == (0, "started")
          and len(p.told_director()) == 1, f"{state} {p.loss()} {p.told_director()}")


DIES_ONCE = (f"#!{sys.executable}\nimport os, sys, time\nonce = %r\n"
             "if '--model' in sys.argv and not os.path.exists(once):\n    open(once, 'w').close()\n    sys.exit(3)\n"
             "time.sleep(600)\n")


def mid_ticket(p: Tenant) -> None:
    """The limit comes in the middle of a ticket, and no fallback starts: when the hold ends the role is told to go on."""
    ticket = p.ticket()
    p.rate(ticket, 3)
    p.start_primary()
    p.until(lambda: p.told_main(), "it has its ticket")
    p.sent.clear()
    p.quota("claude")
    p.program("agy", "#!/bin/sh\nexit 3\n")
    p.until(lambda: p.loss() == (1, ""), "down until the hold ends")
    p.hold_ends()
    p.until(lambda: p.loss()[1] == "started" and p.told_main(), "back, and told")
    p.passes(3)
    check(p.running() == "claude" and len(p.told_main()) == 1 and ticket in p.told_main()[0], f"told once: {p.told_main()}")


def mid_restore(p: Tenant) -> None:
    """The return to the primary fails once in the middle of a ticket: recorded there with the retry, and told to go on."""
    ticket = p.ticket()
    p.rate(ticket, 3)
    p.start_primary()
    p.quota("claude")
    p.until(lambda: p.told_main(), "the fallback has the ticket")
    p.sent.clear()
    p.program("claude", DIES_ONCE % str(p.tmp / "once"))
    p.quota("agy", limit="gemini")
    p.hold_ends("claude")
    p.until(lambda: p.loss() is not None and p.loss()[1] == "started" and p.told_main(), "back, and told")
    p.passes(3)
    check(p.running() == "claude" and p.fallback_state()["mode"] == "primary" and "start" in p.helpers(),
          f"on its primary: {p.running()!r} {p.helpers()} {p.fallback_state()}")
    check(len(p.told_main()) == 1 and ticket in p.told_main()[0], f"told once: {p.told_main()}")
    said = [text(r[0]) for r in p.aconn.execute("SELECT message FROM ticket_board.ticket_notification_queue WHERE dedupe_key "
                                                "LIKE 'provider-fallback-return:%'").fetchall()]
    check(len(said) == 1 and "returned from fallback 1" in said[0], f"and the Director knows it is back: {said}")


def fallback_dies(p: Tenant) -> None:
    """On a recorded fallback whose program stops starting: back on the primary when that is free, and recorded so."""
    ticket = p.ticket()
    p.rate(ticket, 2)
    p.start_primary()
    p.quota("claude")
    p.one_pass()
    p.rate(ticket, 3)
    child = p.listener._provider_fallback_child
    p.wait(lambda: child.poll() is not None and p.registered(), "the switch is done")
    p.program("agy", "#!/bin/sh\nexit 3\n")
    p.until(lambda: p.loss() == (1, ""), "down until the hold ends")
    p.passes(3)
    check(p.fallback_state()["mode"] == "fallback" and not p.alive(), f"still recorded on it: {p.fallback_state()}")
    before = p.helpers()
    p.hold_ends()
    p.until(lambda: p.told_main(), "the role has its ticket")
    p.passes(2)
    check(p.running() == "claude" and p.fallback_state()["mode"] == "primary" and p.loss()[1] == "started",
          f"on its primary, and recorded there: {p.running()!r} {p.fallback_state()} {p.loss()}")
    check(len(p.told_main()) == 1, f"its ticket's notice, once: {p.told_main()}")
    after = p.helpers()[len(before):]
    check(after[:1] == ["start"] and all(line.startswith("apply-model claude ") for line in after[1:]), f"with one start: {after}")


def gives_up(p: Tenant) -> None:
    broken(p)
    p.until(lambda: p.loss() == (1, ""), "down until the hold ends")
    p.program("claude", "#!/bin/sh\nexit 4\n")
    p.hold_ends()
    p.until(lambda: len(p.told_director()) == 3, "the last failure is told")
    p.passes(4)
    check(p.helpers()[2:] == ["start"] and p.loss() == (2, "gave_up"), f"no more starts: {p.helpers()} {p.loss()}")
    said = p.told_director()[-1]
    check("does not try again" in said and "restart-role pgu main --while-holding" in said, f"a person's turn: {said}")


def held_back(p: Tenant, stop: Any, resume: Any) -> None:
    """Down with the hold over, and `stop` in force: no start until `resume`."""
    broken(p)
    p.until(lambda: p.loss() == (1, ""), "down until the hold ends")
    before = p.helpers()
    stop()
    p.hold_ends()
    p.passes(5)
    check(not p.alive() and p.running() == "" and p.loss()[0] == 1 and not p.told_main(), f"not started: {p.helpers()} {p.loss()}")
    if resume is None:
        check(p.loss()[1] == "stopped", f"stopped for good: {p.loss()}")
        return
    check(p.loss() == (1, ""), f"still to be started: {p.loss()}")
    resume()
    p.until(lambda: p.running() == "claude" and p.loss()[1] == "started", "started once it may be")
    check(len(p.helpers()) > len(before), p.helpers())


def pause(p: Tenant, mode: str) -> None:
    def act(operation: str, **payload: Any) -> None:
        p.fixture.post_json(p.base, f"/api/tickets/actions/{operation}", payload, caller="director")

    held_back(p, lambda: act("pause_work", mode=mode, reason="a release"), lambda: act("resume_work"))


def paused(p: Tenant) -> None:
    pause(p, "stop")


def drained(p: Tenant) -> None:
    pause(p, "drain")


def stopped(p: Tenant) -> None:
    held_back(p, lambda: p.tmux("kill-session", "-t", "=pgu-app"),
              p.start_app)


def role_stopped(p: Tenant) -> None:
    from scripts import worker_admission

    held_back(p, lambda: worker_admission.record_operator_stop(p.config.session_dir, ["main"], True), None)


def person_first(p: Tenant) -> None:
    broken(p)
    p.until(lambda: p.loss() == (1, ""), "down until the hold ends")
    before = p.helpers()
    p.start_primary()
    p.passes(3)
    p.hold_ends()
    p.passes(3)
    # The level's own model may follow, as at any hand-off; the board starts nothing.
    check(p.loss() == (1, "running") and not [line for line in p.helpers()[len(before):] if not line.startswith("apply-model claude ")]
          and p.running() == "claude", f"the person's session stands: {p.loss()} {p.helpers()}")


def down_until_hold_ends(p: Tenant) -> int:
    """Down, with the at-once try used; how many notices the Director has."""
    broken(p)
    p.until(lambda: p.loss() == (1, ""), "down until the hold ends")
    return len(p.told_director())


def quiet_then_started(p: Tenant, told: int, over: Any, why: str) -> None:
    """Refusals that pass by themselves: asked again and again, no try used, nobody told; and then it starts."""
    before = len(p.helpers())
    p.hold_ends()
    p.passes(5)
    check(len(p.helpers()) >= before + 2 and p.loss() == (1, "") and len(p.told_director()) == told,
          f"{why}: asked again, nothing used up: {p.helpers()} {p.loss()} {p.told_director()[told:]}")
    over()
    p.until(lambda: p.loss()[1] == "started" and p.told_main(), "started once it can be")
    check(p.running() == "claude" and len(p.told_director()) == told, f"{why}: {p.running()!r} {p.told_director()[told:]}")


def board_away(p: Tenant) -> None:
    """The board does not answer the helper for a while: a deploy."""
    told, back = down_until_hold_ends(p), p.tmp / "board-back"
    p.helper_also(f"""facts = role_restart.board_facts
def gone(*_a, **_k): raise OSError("Connection refused")
if not Path({str(back)!r}).exists():
    role_restart.board_facts = lambda config, role, opener=None: facts(config, role, opener=gone)""")
    quiet_then_started(p, told, back.touch, "the board is away")


def in_flight(p: Tenant) -> None:
    """Another restart of the role holds its lock."""
    from scripts import role_restart

    told = down_until_hold_ends(p)
    quiet_then_started(p, told, role_restart._lock(p.config, p.role).close, "another restart is in flight")


def person_unregistered(p: Tenant) -> None:
    """A person has just started the role, and its pane has not registered yet."""
    told = down_until_hold_ends(p)
    before = len(p.helpers())
    with p.lock:
        rc = p.launcher.ensure_visible_role_session_for_viewer(
            p.role, mode="attach-or-start", session_dir=p.launcher.role_session_dir(p.config, p.role),
            pane_state_dir=p.tmp / "panes", bin_user="", runner=subprocess.run)
        pane = p.launcher.pane_pid_for_role(p.role)
        p.hold_ends()
        p.until(lambda: len(p.helpers()) >= before + 2, "the board asks")
        check(rc == 0 and p.loss() == (1, ""), f"no try used: {rc} {p.loss()}")
    p.until(lambda: p.loss() == (1, "running"), "it registers")
    check(p.launcher.pane_pid_for_role(p.role) == pane or p.helpers()[-1].startswith("apply-model claude "),
          f"the person's session: {p.helpers()}")
    check(len(p.told_director()) == told, f"nobody hears it has none: {p.told_director()[told:]}")


def refused(p: Tenant) -> None:
    """A CLI nobody has told to trust the worktree: a person is told once, and the board starts the role once it is."""
    flag = p.tmp / "untrusted"
    flag.touch()
    p.helper_also(f"""if sys.argv[1] == "start" and Path({str(flag)!r}).exists():
    role_restart.launch_preflight = lambda *_a, **_k: ["the CLI has not been told to trust this worktree"]""")
    told = down_until_hold_ends(p)
    check(told == 2 and "not been told to trust" in p.told_director()[1] and "hold ends" in p.told_director()[1],
          f"the at-once try is passed over, and told: {p.told_director()}")
    p.hold_ends()
    p.until(lambda: len(p.told_director()) == 3, "told that it cannot be started")
    p.passes(4)
    said = p.told_director()
    check(len(said) == 3 and p.loss() == (1, "") and "asks again" in said[2] and "not been told to trust" in said[2]
          and "does not try again" not in said[2], f"told once, no try used: {p.loss()} {said}")
    flag.unlink()
    p.until(lambda: p.loss()[1] == "started" and p.told_main(), "started once it is trusted")
    check(p.running() == "claude" and len(p.told_director()) == 3, f"{p.running()!r} {p.told_director()}")


def stays_stopped(p: Tenant, told: int) -> None:
    """The project is down and the role with it, nobody is told a start failed, and the next start of the project counts."""
    p.passes(4)
    check(not p.alive() and p.loss() == (1, "") and len(p.told_director()) == told and not p.told_main(),
          f"nothing runs in a stopped project: {p.running()!r} {p.loss()} {p.told_director()[told:]}")
    check(all(line == "start" for line in p.helpers()[2:]), f"and nothing is switched there: {p.helpers()}")
    p.start_app()
    p.until(lambda: p.loss()[1] == "started" and p.running() == "claude", "started with the project")


def stop_before_pane(p: Tenant) -> None:
    """`switchyard stop` sweeps while a start has looked but has no pane yet, in a project whose stop takes no lock."""
    told, inside, swept = down_until_hold_ends(p), p.tmp / "inside", p.tmp / "swept"
    p.helper_also(f"""ensure = launcher.ensure_visible_role_session_for_viewer
def slow(*a, **k):
    Path({str(inside)!r}).touch()
    while not Path({str(swept)!r}).exists(): time.sleep(0.05)
    return ensure(*a, **k)
launcher.ensure_visible_role_session_for_viewer = slow""")
    p.hold_ends()
    p.one_pass()
    p.wait(inside.exists, "the start is under way")
    p.stop_project()
    swept.touch()
    stays_stopped(p, told)


def stop_after_pane(p: Tenant) -> None:
    """The same once the pane is there, before it registers: the stop ends it, and that is no failed start."""
    told = down_until_hold_ends(p)
    with p.lock:
        p.hold_ends()
        p.one_pass()
        p.wait(lambda: p.running() == "claude", "its pane is up")
        p.stop_project()
        for child in p.children():
            p.wait(lambda: child.poll() is not None, "the helper answers")
    stays_stopped(p, told)


def had_turn(p: Tenant) -> None:
    """A pane that has had a turn, whose conversation is on no record: a level's new model must not end it."""
    ticket = p.ticket()
    p.rate(ticket, 2)
    p.start_primary()
    p.quota("claude")
    p.until(lambda: p.told_main(), "the fallback has the ticket")
    pane = p.launcher.pane_pid_for_role(p.role)
    p.store.write(p.role.target, "idle", source="gemini.Stop")
    p.rate(ticket, 3)
    for operation, actor, said in (("submit_to_audit_without_commit", "main", {"reason": "finished"}),
                                   ("audit_kick_back", "audit", {"reason": "not yet"})):
        p.fixture.post_json(p.base, f"/api/tickets/{ticket}/actions/{operation}", said, caller=actor)
    p.sent.clear()
    p.until(lambda: p.told_main(), "the ticket comes back to it")
    p.passes(3)
    check(p.launcher.pane_pid_for_role(p.role) == pane, f"the same pane goes on: {p.helpers()} {p.argv()}")
    check(p.helpers()[1:] == [f"apply-model agy {MEDIUM}"] and len(p.told_main()) == 1, f"asked once: {p.helpers()} {p.told_main()}")
    check([line for line in p.applied() if "would erase" in line] and p.loss() is None, f"the reason is on record: {p.applied()}")


RANKED = {"mode": "ranked", "exclude": ["codex"]}
DECLARED = {"primary": "codex", "fallbacks": [{"runtime": "claude", "model": rig.MODELS["claude"], "effort": "high"},
                                             {"runtime": "agy", "model": MEDIUM}]}
CASES = {declared: DECLARED, earlier_first: DECLARED, unrecorded: {"fallbacks": {**RANKED, "exclude": ["codex"]}, "app": "agy"},
         **{case: {"fallbacks": RANKED} for case in (ranked, level_table_changed, model_unseen, another_ticket, no_turn, level_fails, switch_retry, mid_ticket, mid_restore, fallback_dies, cannot_start, gives_up, paused, drained,
                                                     stopped, role_stopped, person_first, board_away, in_flight,
                                                     person_unregistered, refused, stop_before_pane, stop_after_pane, had_turn)}}


def copied_board(fixture: Any, cluster: Any, _root: Path, dbname: str) -> str:
    """The board built once by `main`, copied for this case."""
    fixture.run(["createdb", "-h", str(cluster.socket_dir), "-p", str(cluster.port), "-U", "postgres", "-T", "built",
                 f"{dbname}_{os.getpid()}"])
    return fixture.conninfo(cluster.socket_dir, cluster.port, dbname)


def only_the_listener(fixture: Any, admin: str) -> None:
    """What is recorded about a lost session decides a start: no other account may write it, or read it by hand."""
    for call in ("note_role_session_lost(text, jsonb)", "open_role_session_losses()", "note_role_session_start(bigint, text)",
                 "end_role_session_loss(bigint, text)"):
        may = fixture.psql(admin, "SELECT string_agg(rolname, ',' ORDER BY rolname) FROM pg_roles WHERE rolname LIKE 'ticket_board%' "
                                  f"AND has_function_privilege(rolname, 'ticket_board.{call}', 'EXECUTE');").strip().split(",")
        check(may and all(name in ("ticket_board_listener", "ticket_board_owner") for name in may) and "ticket_board_listener" in may,
              f"{call}: {may}")
    check(fixture.psql(admin, "SELECT count(*) FROM pg_roles WHERE rolname LIKE 'ticket_board%' AND NOT rolsuper AND rolname <> "
                              "'ticket_board_owner' AND has_table_privilege(rolname, 'ticket_board.role_session_losses', "
                              "'INSERT, UPDATE, DELETE');").strip() == "0", "nobody writes the table itself")


def run_case(name: str, cluster: Any) -> None:
    import assigned_implementation_queue_test as board
    import ticket_board_write_api_test as fixture
    from scripts import role_self_restart, team_launcher as launcher

    os.environ["SYRD1126_PATH"] = os.environ["PATH"]
    case, setting = next((case, setting) for case, setting in CASES.items() if case.__name__ == name)
    with tempfile.TemporaryDirectory(prefix="s1155.") as raw:
        tmp = Path(raw)
        cluster = SimpleNamespace(socket_dir=cluster.socket_dir, port=cluster.port, root=tmp)
        conninfo = fixture.conninfo
        mine = lambda socket, port, dbname, *rest: conninfo(socket, port, f"{dbname}_{os.getpid()}", *rest)  # noqa: E731
        with mock.patch.object(board, "build_board", copied_board), mock.patch.object(fixture, "conninfo", mine), \
                mock.patch.object(role_self_restart, "lock_path", lambda _c, r: tmp / "locks" / f"{r.role}.lock"), \
                mock.patch.object(launcher, "_owner_home_for_auth", lambda *_a, **_k: tmp / "home"):
            p = Tenant(tmp, cluster, **setting)
            try:
                case(p)
            finally:
                p.close()
    print(f"{name}: {rig.CHECKS} checks ok")


def main(script: str = __file__, at_once: int = 6) -> int:
    if sys.argv[1:2] == ["--in"]:  # one case, in the cluster `main` built
        run_case(sys.argv[4], SimpleNamespace(socket_dir=Path(sys.argv[2]), port=int(sys.argv[3])))
        return 0
    # Every case, and what it starts, ends with this run, however it ends (SYRD-1270).
    return fixture_processes.owned_main(lambda: all_cases(script, at_once))


def all_cases(script: str, at_once: int) -> int:
    import ticket_board_write_api_test as fixture
    from assigned_implementation_queue_test import build_board
    from temporary_cluster import temporary_cluster

    names = sys.argv[1:] or [case.__name__ for case in CASES]
    # The cases share the database server alone: each has its own process, board, tmux server and home.
    with temporary_cluster(prefix="s1155", shutdown="immediate") as cluster, ThreadPoolExecutor(max_workers=at_once) as pool:
        admin = build_board(fixture, cluster, ROOT, "built")
        if (ROOT / "scripts/ticket_board/role_session_loss.py").exists():
            only_the_listener(fixture, admin)
        failed = []
        for name, run in pool.map(lambda name: (name, subprocess.run(
                [sys.executable, script, "--in", str(cluster.socket_dir), str(cluster.port), name],
                capture_output=True, text=True, stdin=subprocess.DEVNULL)), names):
            if run.returncode == 0:
                print(run.stdout.strip().splitlines()[-1], flush=True)
            else:
                failed.append(name)
                print(f"{name}: FAILED\n{run.stdout[-1500:]}{run.stderr[-3000:]}", flush=True)
    print(f"{Path(script).stem}: {'ok' if not failed else 'FAILED'}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
