#!/usr/bin/env python3
"""SYRD-1132: a second ticket does not clear an ephemeral role's conversation while one it was handed is still open.

Live on syrd (2026-12-24): Audit ended its turn on SYRD-1090 with its VM check still running and no verdict; SYRD-1095
entered Audit in the same second, and eleven seconds later the listener cleared Audit's conversation for it.

Production-built boards (schema.sql, the real migrations, rbac.sql), the real HTTP server, and one long-lived real
notify listener with the real PaneActivityGate and hook-state store, reading the real /proc. Every role is a registered
live process; Audit's starts commands in sessions of their own, as a provider's tool does. Only tmux's answers and the
typing are stood in for: a pane handed a notice is busy until the test ends its turn, and `/clear` is what the pane
was typed. A pass asks every waiting notice again; how long one would have waited is checked on its own.

* the incident, with Audit's own command still running, and with none;
* each way the open ticket can leave the reviewer lets the next go out, after one clear, once;
* it goes out in the next round, not when its delay is over, the earlier deadline first, whoever else still waits;
* a review held back before its hand-off, and let go in each way it can be, holds the next one;
* a reviewer that went quiet is prompted, and the Director told, about the open ticket only;
* two auditors work side by side;
* a ticket whose wait ended while another was handed over waits its turn, and then holds the next one;
* Librarian, Router and an implementer asked about somebody else's ticket.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import fixture_processes  # SYRD-1252: the stand-ins are started through it
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

from tmux_bus_isolation import isolate_tmux_bus  # noqa: E402

isolate_tmux_bus()

from background_child_lease_test import PROVIDER, RULE, alive  # noqa: E402
import router_role_board_test as rig_board  # noqa: E402
from router_role_board_test import Board, example, fixture  # noqa: E402
from scripts.ticket_board import notify_listener as nl  # noqa: E402
from scripts.ticket_board.documentation_gate import with_documentation_gate  # noqa: E402
from scripts.ticket_board.peer_identity import read_process  # noqa: E402
from scripts.ticket_board.router_setup import with_router  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402
from tmux_target_fakes import plain_tmux_target  # noqa: E402

CHECKS = 0


def check(condition: object, detail: str) -> None:
    global CHECKS
    assert condition, detail
    CHECKS += 1


def document(*, auditors: int = 1, ephemeral: tuple[str, ...] = ("audit",)) -> dict:
    cfg = example(router=False)
    audit = next(r for r in cfg["roles"] if r["name"] == "audit")
    for number in range(2, auditors + 1):
        cfg["roles"].append({**audit, "name": f"audit-{number}", "label": f"Audit {number}",
                             "target": f"pgu-audit-{number}:0.0", "slot": None, "template_role": "audit"})
    names = [r["name"] for r in cfg["roles"] if r["name"].startswith("audit")]
    for stage in cfg["stages"]:
        if stage["name"] == "audit":
            stage["owners"] = names
    for transition in cfg["transitions"]:
        if transition["from"] == "audit" and "audit" in transition["actors"]:
            transition["actors"] = sorted({*transition["actors"], *names})
    for role in cfg["roles"]:
        if role["active"] and role["runtime"]:
            role["runtime"] = "claude"
        if role["name"] in {*ephemeral, *names}:
            role["ephemeral"] = True
    return cfg


class Rig(Board):
    """A board whose listener reads real hook states and processes."""

    def __init__(self, cluster, name: str, cfg: dict, tmp: Path):
        super().__init__(cluster, name, cfg)
        self.targets = {r["name"]: r["target"] for r in cfg["roles"] if r.get("active") and r.get("runtime")}
        self.ctl = tmp / name / "ctl"
        self.ctl.mkdir(parents=True)
        (tmp / "provider.py").write_text(PROVIDER)
        self.jobs: list[int] = []
        provider = subprocess.Popen([sys.executable, str(tmp / "provider.py"), str(self.ctl)], preexec_fn=fixture_processes.child_dies_with_this_process(), stdin=subprocess.DEVNULL)
        self.sleepers.append(provider)
        self.sql(f"UPDATE ticket_board.role_runtime_assignments SET process_pid = {provider.pid}, "
                 f"process_start_time = {read_process(provider.pid).start_time} WHERE role = 'audit';")
        self.pids = json.loads(self.sql("SELECT json_object_agg(actual_target, process_pid)::text "
                                        "FROM ticket_board.role_runtime_assignments;"))
        self.store = nl.PaneHookStateStore(tmp / name / "state")
        for role in self.targets:
            self.turn_ends(role)
        self.gate = nl.PaneActivityGate(
            state_store=self.store, client_activity_runner=self.tmux, cursor_position_runner=self.tmux,
            capture_pane_runner=self.tmux, pane_pid_runner=self.tmux, sleeper=lambda seconds: time.sleep(seconds) if self.jobs else None,
            role_runtimes={role: "claude" for role in self.targets}, director_startup_hold_seconds=0)
        self.typed: list[tuple[str, str]] = []
        self.listener = nl.TicketBoardNotifyListener(
            conninfo=self.listener_url, project="pgu", sender=self.type_into, activity_gate=self.gate.is_working,
            target_exists=lambda _target: True, submission_witness=lambda *_a: True, poll_seconds=0,
            session_clear_settle_seconds=0, pre_send_recheck_delay_seconds=0)
        self.listener._wait_for_notification = lambda _conn: False
        self.listener.unresolved_turn_grace_seconds = 3600

    def tmux(self, argv, **_kwargs):
        target = plain_tmux_target(argv[argv.index("-t") + 1]) if "-t" in argv else ""
        answer = "0\n"
        if argv[:2] == ["tmux", "capture-pane"]:
            lines = ["", "  the last answer, finished", "", RULE, "❯\xa0", RULE, "  ⏵⏵ status"] + [""] * 13
            answer = "".join(line + "\n" for line in lines)
        elif "cursor_x" in argv[-1]:
            answer = "2 4 20\n"
        elif argv[-1] == "#{pane_pid}":
            answer = f"{self.pids[target]}\n"
        return subprocess.CompletedProcess(argv, 0, answer, "")

    def type_into(self, target: str, message: str) -> dict:
        role = next(name for name, at in self.targets.items() if at == target)
        self.typed.append((role, message))
        if not message.startswith("/"):
            self.store.write(target, "busy", source="claude.UserPromptSubmit")
        return {}

    def turn_ends(self, role: str) -> None:
        self.store.write(self.targets[role], "idle", source="claude.Stop")

    def spawn(self, command: str) -> int:
        """Audit's provider starts a command, in a session of its own."""
        request = self.ctl / f"spawn-{len(list(self.ctl.iterdir())):03d}.json"
        request.write_text(json.dumps({"cwd": "/", "command": command}))
        deadline = time.time() + 20
        while not request.with_suffix(".pid").exists():
            assert time.time() < deadline, "the provider did not start the command"
            time.sleep(0.05)
        time.sleep(0.2)
        self.jobs.append(int(request.with_suffix(".pid").read_text()))
        return self.jobs[-1]

    def passes(self, count: int = 1, *, elapsed: bool = True) -> None:
        """`count` listener iterations; the requeue delays over before each unless `elapsed` is false."""
        for _ in range(count):
            if elapsed:
                self.sql("UPDATE ticket_board.ticket_notification_queue SET next_attempt_at = clock_timestamp() "
                         "WHERE dead_lettered_at IS NULL AND last_error IS NOT NULL;")
            self.listener.listen_once(max_notifications=self.listener.delivered_count + 20)

    def seed(self, ticket: str, state: str, assignee: str) -> None:
        fixture.seed_postgres_ticket(self.admin, ticket, title=ticket, state=state, assignee=assignee, commit_exempt=True)

    def do(self, ticket: str, operation: str, actor: str, **payload) -> None:
        answer = self.act(ticket, operation, actor, **payload)
        assert "ok" in answer, f"{operation} on {ticket} by {actor}: {answer}"

    def since(self, mark: int, role: str) -> list[str]:
        """What was typed into `role`'s pane since `mark`, each notice by its first words."""
        return [m if m.startswith("/") else m.split(" -- ")[0] for r, m in self.typed[mark:] if r == role]

    def about(self, mark: int, role: str, ticket: str) -> list[str]:
        """Of what was typed into `role`'s pane since `mark`: each clear, and each hand-off of `ticket`."""
        return [m for m in self.since(mark, role) if m.startswith("/") or m == ticket]

    def in_a_turn(self, role: str) -> None:
        self.store.write(self.targets[role], "busy", source="claude.UserPromptSubmit")

    def waiting(self, ticket: str, role: str) -> list[str]:
        return json.loads(self.sql("SELECT coalesce(json_agg(coalesce(last_error, '') ORDER BY id), '[]')::text FROM "
                                   f"ticket_board.ticket_notification_queue WHERE ticket_id = '{ticket}' AND "
                                   f"target_role = '{role}' AND kind IN ('transition', 'awaiting_role');"))

    def handed(self, ticket: str, role: str) -> None:
        """`role` was handed `ticket` on a cleared conversation, and its turn ended."""
        mark = len(self.typed)
        self.passes()
        typed = [m for r, m in self.typed[mark:] if r == role]
        check(len(typed) == 2 and typed[0] == "/clear" and ticket in typed[1], f"{ticket} is handed to {role}: {typed}")
        self.turn_ends(role)

    def stop(self) -> None:
        for pid in self.jobs:
            try:
                os.killpg(pid, signal.SIGKILL)
            except OSError:
                pass
        self.close()

    def close(self) -> None:
        for process in self.sleepers:
            process.kill()
            process.wait()
        self.server.shutdown()
        self.server.server_close()


def incident(rig: Rig, first: str, second: str, *, child: bool) -> None:
    """The live order: a turn on `first` ends with no verdict, and `second` enters Audit."""
    what = "with its own command running" if child else "with nothing running"
    rig.in_a_turn("audit-2")  # no idle owner for the board to give the second review to
    rig.seed(first, "audit", "audit")
    rig.handed(first, "audit")
    if child:
        rig.in_a_turn("audit")
        pid = rig.spawn("sleep 600; : vm check")
        time.sleep(1.5)  # start times are whole ticks from a boot time in whole seconds: tell the turn's end apart
        rig.turn_ends("audit")
        time.sleep(1.5)
    mark = len(rig.typed)
    rig.seed(second, "audit", "audit")
    rig.passes(2)
    # Long into a review: the ledger's own doubling delay would be at its five-minute cap by now.
    rig.sql(f"UPDATE ticket_board.ticket_notification_queue SET attempts = 40 WHERE ticket_id = '{second}';")
    rig.passes()
    if not child:
        rig.in_a_turn("audit")
        rig.passes()
        check(rig.waiting(second, "audit") == [f"open_ticket: {first} is still open with audit"],
              f"the open ticket is the reason, whatever its pane is doing: {rig.waiting(second, 'audit')}")
        rig.turn_ends("audit")
    if child:
        check(alive(pid), "Audit's command still runs, younger than any execution lease")
    check(rig.about(mark, "audit", second) == [], f"{what}, Audit's conversation is not cleared and {second} is not sent: "
                                          f"{rig.typed[mark:]}")
    check(rig.waiting(second, "audit") == [f"open_ticket: {first} is still open with audit"],
          f"{second} waits, and says for what: {rig.waiting(second, 'audit')}")
    wait = float(rig.sql("SELECT extract(epoch FROM next_attempt_at - clock_timestamp()) FROM "
                         f"ticket_board.ticket_notification_queue WHERE ticket_id = '{second}' AND target_role = 'audit';"))
    check(15 < wait <= 30, f"it is looked at again within half a minute, however long the review takes: {wait}")
    if child:
        os.killpg(pid, signal.SIGKILL)
    # The review took an hour, all of it with the second ticket waiting.
    rig.sql("UPDATE ticket_board.ticket_notification_state SET entered_current_state_at = entered_current_state_at - "
            "interval '1 hour', current_assignment_at = current_assignment_at - interval '1 hour', "
            f"last_activity_at = last_activity_at - interval '1 hour' WHERE ticket_id = '{second}'; "
            "UPDATE ticket_board.ticket_notification_queue SET created_at = created_at - interval '1 hour' "
            f"WHERE ticket_id = '{second}';")
    rig.passes(2)
    check(not any(second in m for _role, m in rig.typed[mark:]),
          f"nobody is reminded of a ticket that only waits its turn: {rig.typed[mark:]}")
    rig.do(first, "audit_sign_off", "audit", text="Audited.")
    rig.turn_ends("audit")
    rig.passes(3)
    check(rig.about(mark, "audit", second) == ["/clear", second],
          f"after the verdict {second} arrives in a fresh conversation, once: {rig.typed[mark:]}")
    check("(held " not in next(m for r, m in rig.typed[mark:] if r == "audit" and m.startswith(second)),
          "it waited its turn, so it is not marked as an old notice")
    rig.turn_ends("audit")
    rig.do(second, "audit_sign_off", "audit", text="Audited.")


def due_at(rig: Rig, ticket: str, role: str) -> str:
    return rig.sql("SELECT coalesce(string_agg(next_attempt_at::text, ' '), '') FROM ticket_board.ticket_notification_queue "
                   f"WHERE ticket_id = '{ticket}' AND target_role = '{role}';")


def freed_at_once(rig: Rig) -> None:
    """A freed reviewer does not sit out the rest of the delay (SYRD-1173). No pass here lets a delay run out."""
    first, second, third = "PGU-700", "PGU-701", "PGU-702"
    rig.in_a_turn("audit-2")
    rig.seed(first, "audit", "audit")
    rig.handed(first, "audit")
    rig.seed(second, "audit", "audit")
    rig.seed(third, "audit", "audit")
    rig.passes(2)
    # A notice held for something else, of a role with nothing open.
    rig.sql("INSERT INTO ticket_board.ticket_notification_queue (ticket_id, target_role, kind, message, payload, "
            f"dedupe_key, next_attempt_at, last_error) VALUES ('{first}', 'app', 'ticket_update', 'other', '{{}}', "
            "'other', clock_timestamp() + interval '1 hour', 'owner background work');")
    # The third has the earlier deadline of the two that wait.
    for ticket, seconds in ((second, 25), (third, 20)):
        rig.sql(f"UPDATE ticket_board.ticket_notification_queue SET next_attempt_at = clock_timestamp() + interval "
                f"'{seconds} seconds' WHERE ticket_id = '{ticket}' AND target_role = 'audit';")
    before = [due_at(rig, second, "audit"), due_at(rig, third, "audit"), due_at(rig, first, "app")]
    mark = len(rig.typed)
    rig.passes(2, elapsed=False)
    check([due_at(rig, second, "audit"), due_at(rig, third, "audit"), due_at(rig, first, "app")] == before
          and rig.since(mark, "audit") == [], f"while {first} is open nothing is moved or typed: {rig.typed[mark:]}")
    rig.do(first, "audit_sign_off", "audit", text="Audited.")
    rig.turn_ends("audit")
    rig.passes(elapsed=False)
    check(rig.about(mark, "audit", third) == ["/clear", third],
          f"the next round hands the freed reviewer {third}, whose deadline came first: {rig.typed[mark:]}")
    check(rig.waiting(second, "audit") == [f"open_ticket: {third} is still open with audit"]
          and rig.about(mark, "audit", second) == ["/clear"],
          f"{second} waits again, for {third}: {rig.waiting(second, 'audit')} {rig.typed[mark:]}")
    check(due_at(rig, first, "app") == before[2], "a notice held for something else keeps its deadline")
    # The same wait, as the shared allowance records it for a ticket update that hands the ticket over.
    rig.sql(f"UPDATE ticket_board.ticket_notification_queue SET last_error = 'shared_allowance: waits for open ticket', "
            f"next_attempt_at = clock_timestamp() + interval '1 hour' WHERE ticket_id = '{second}' AND target_role = 'audit';")
    rig.turn_ends("audit")
    mark = len(rig.typed)
    rig.do(third, "audit_sign_off", "audit", text="Audited.")
    rig.turn_ends("audit")
    rig.passes(elapsed=False)
    check(rig.about(mark, "audit", second) == ["/clear", second],
          f"and a shared-allowance wait for the open ticket ends the same way: {rig.typed[mark:]}")


def freed_beside_a_held_one(rig: Rig) -> None:
    """One auditor's open review does not keep the other, freed, waiting (SYRD-1174): each held notice is asked about."""
    held, waits_for_held = "PGU-700", "PGU-701"
    done, next_up = "PGU-702", "PGU-703"
    for role, ticket in (("audit", held), ("audit-2", done)):
        rig.seed(ticket, "audit", role)
        rig.handed(ticket, role)
        rig.in_a_turn(role)  # so that the board gives the later reviews to nobody else
    for role, ticket in (("audit", waits_for_held), ("audit-2", next_up)):
        rig.seed(ticket, "audit", role)
    for role in ("audit", "audit-2"):
        rig.turn_ends(role)
    rig.passes(2)
    check([rig.waiting(waits_for_held, "audit"), rig.waiting(next_up, "audit-2")]
          == [[f"open_ticket: {held} is still open with audit"], [f"open_ticket: {done} is still open with audit-2"]],
          f"each waits for its own auditor's review: {rig.waiting(waits_for_held, 'audit')} {rig.waiting(next_up, 'audit-2')}")
    # The one that goes on waiting is looked at first.
    for ticket, role, seconds in ((waits_for_held, "audit", 20), (next_up, "audit-2", 25)):
        rig.sql(f"UPDATE ticket_board.ticket_notification_queue SET next_attempt_at = clock_timestamp() + interval "
                f"'{seconds} seconds' WHERE ticket_id = '{ticket}' AND target_role = '{role}';")
    before = due_at(rig, waits_for_held, "audit")
    mark = len(rig.typed)
    rig.do(done, "audit_sign_off", "audit-2", text="Audited.")
    rig.turn_ends("audit-2")
    rig.passes(elapsed=False)
    check(rig.about(mark, "audit-2", next_up) == ["/clear", next_up],
          f"the freed auditor is handed {next_up} in the next round: {rig.typed[mark:]}")
    check(rig.since(mark, "audit") == [] and due_at(rig, waits_for_held, "audit") == before,
          f"and {waits_for_held} goes on waiting for {held}: {rig.typed[mark:]}")


def ways_out(rig: Rig, third: int) -> None:
    """Each way the open ticket can leave the reviewer, or stop being the reviewer's to act on: every third of them."""
    def finished(t):
        """Done, still assigned to the reviewer, and it was told so."""
        rig.sql("UPDATE ticket_board.ticket_notification_queue SET next_attempt_at = clock_timestamp() + interval '1 hour', "
                "last_error = NULL WHERE target_role = 'audit';")
        mark = len(rig.typed)
        rig.do(t, "force_move", "director", state="done", assignee="audit")
        rig.turn_ends("audit")
        rig.passes()
        check(rig.since(mark, "audit") == [t], f"the reviewer is told {t} is done: {rig.typed[mark:]}")
        rig.sql("UPDATE ticket_board.ticket_notification_queue SET last_error = 'held' WHERE target_role = 'audit';")

    def blocked(t):
        rig.seed("PGU-900", "analysis", "director")
        rig.do(t, "set_blockers", "director", blocked_by=["PGU-900"], blocked_reason="needs PGU-900")

    def second_round(t):
        """Back in Audit, its new hand-off not sent: the earlier round's is over, and holds nothing."""
        rig.do(t, "audit_kick_back", "audit", reason="One thing to fix.")
        rig.sql("SET ticket_board.caller_role = 'director'; UPDATE ticket_board.tickets SET commit_exempt = true "
                f"WHERE id = '{t}';")
        rig.do(t, "submit_to_audit", "app")
        if rig.where(t) != ["audit", "audit"]:
            rig.do(t, "reassign", "director", assignee="audit", reason="Fixture.")
        rig.sql(f"DELETE FROM ticket_board.ticket_notification_queue WHERE ticket_id = '{t}';")

    def away_and_back(t):
        for auditor in ("audit-2", "audit"):
            rig.do(t, "reassign", "director", assignee=auditor, reason="Fixture.")
        rig.sql(f"DELETE FROM ticket_board.ticket_notification_queue WHERE ticket_id = '{t}';")

    def through_another_stage(t):
        """Out of Audit and back with the same owner throughout: a new round all the same."""
        for state in ("analysis", "audit"):
            rig.do(t, "force_move", "director", state=state, assignee="audit")
        rig.sql(f"DELETE FROM ticket_board.ticket_notification_queue WHERE ticket_id = '{t}';")
        # Somebody else was told of the new round. That hands the reviewer nothing.
        rig.sql("INSERT INTO ticket_board.notification_trace (ticket_id, target_role, kind, event) "
                f"VALUES ('{t}', 'director', 'transition', 'send');")

    ways = {
        "sign-off": lambda t: rig.do(t, "audit_sign_off", "audit", text="Audited."),
        "kick-back": lambda t: rig.do(t, "audit_kick_back", "audit", reason="One thing to fix."),
        "reassignment": lambda t: rig.do(t, "reassign", "director", assignee="audit-2", reason="Yours."),
        "cancel": lambda t: rig.do(t, "force_move", "director", state="cancelled", assignee="unassigned"),
        "Director move": lambda t: rig.do(t, "force_move", "director", state="analysis", assignee="director"),
        "blocker": blocked,
        "recorded wait": lambda t: rig.do(t, "request_dependency", "audit", role="ops", reason="Which image?"),
        "manual control": lambda t: rig.do(t, "set_manually_controlled", "director", manually_controlled=True),
        "deferral": lambda t: rig.do(t, "defer", "director"),
        "finish, still assigned": finished,
        "return for a second round": second_round,
        "move away and back": away_and_back,
        "trip through another stage": through_another_stage,
    }
    for number, (way, leave) in enumerate(ways.items()):
        if number % 3 != third:
            continue
        first, second = f"PGU-{200 + 2 * number}", f"PGU-{201 + 2 * number}"
        rig.sql("DELETE FROM ticket_board.ticket_notification_queue;")
        rig.in_a_turn("audit-2")
        # As a ticket gets there: from an implementer, who a kick-back returns it to.
        rig.seed(first, "in_progress", "app")
        rig.do(first, "submit_to_audit", "app")
        assert rig.where(first)[0] == "audit", rig.where(first)
        rig.do(first, "reassign", "director", assignee="audit", reason="Fixture.") if rig.where(first)[1] != "audit" else None
        rig.handed(first, "audit")
        mark = len(rig.typed)
        rig.seed(second, "audit", "audit")
        rig.passes()
        check(rig.about(mark, "audit", second) == [] and rig.waiting(second, "audit") == [f"open_ticket: {first} is still open with audit"],
              f"before the {way}, {second} waits: {rig.typed[mark:]} {rig.waiting(second, 'audit')}")
        leave(first)
        rig.turn_ends("audit")
        rig.passes()
        rig.turn_ends("audit")  # some ways tell the reviewer of the change first: that turn ends too
        rig.passes(2)
        got = rig.about(mark, "audit", second)
        check(got == ["/clear", second], f"after the {way}, {second} goes out after one clear, once: {rig.typed[mark:]}")
        for role in rig.targets:
            rig.turn_ends(role)
        for ticket in (first, second):
            rig.do(ticket, "force_move", "director", state="done", assignee="unassigned")


def released(rig: Rig, half: int) -> None:
    """A review held back before its hand-off was sent, and then let go, is open however the reviewer is told of it."""
    rig.in_a_turn("audit-2")
    person = "operator:someone"
    holds = {
        "blocking ticket done": (
            lambda t: rig.do(t, "set_blockers", "director", blocked_by=["PGU-900"], blocked_reason="needs PGU-900"),
            lambda t: rig.do("PGU-900", "force_move", "director", state="done", assignee="unassigned")),
        "blocker cleared": (
            lambda t: rig.do(t, "set_blockers", "director", blocked_by=["PGU-901"], blocked_reason="needs PGU-901"),
            lambda t: rig.do(t, "set_blockers", "director", blocked_by=[], blocked_reason="")),
        "person's blocker released": (
            lambda t: rig.do(t, "set_blockers", "director", blocked_by=[person], blocked_reason="needs a person"),
            lambda t: rig.do(t, "release_external_blocker", "director", ref=person, reason="Done.")),
        "wait cleared": (
            lambda t: rig.do(t, "await_role", "director", role="ops"),
            lambda t: rig.do(t, "clear_awaiting_role", "director")),
        "manual control ended": (
            lambda t: rig.do(t, "set_manually_controlled", "director", manually_controlled=True),
            lambda t: rig.do(t, "set_manually_controlled", "director", manually_controlled=False)),
        "hand-off given up on, then a comment": (
            lambda t: rig.sql("UPDATE ticket_board.ticket_notification_queue SET dead_lettered_at = clock_timestamp() "
                              f"WHERE ticket_id = '{t}' AND kind = 'transition';"),
            lambda t: rig.do(t, "add_comment", "director", text="Look at the second file first.")),
    }
    for blocker in ("PGU-900", "PGU-901"):
        rig.seed(blocker, "analysis", "director")
    for number, (way, (hold, release)) in enumerate(holds.items()):
        if number % 2 != half:
            continue
        first, second = f"PGU-{230 + 2 * number}", f"PGU-{231 + 2 * number}"
        rig.seed(first, "audit", "audit")
        hold(first)
        for _ in range(2):
            rig.passes()
            rig.turn_ends("audit")
        mark = len(rig.typed)
        release(first)
        # A cleared wait's hand-off waits half a minute for the comment that follows it (SYRD-1150).
        rig.sql("UPDATE ticket_board.ticket_notification_queue SET next_attempt_at = clock_timestamp() WHERE payload ? 'moment';")
        rig.passes(2)
        rig.turn_ends("audit")
        # An earlier owner's own notice may still wait for its busy pane. It says nothing about this reviewer.
        rig.sql("INSERT INTO ticket_board.ticket_notification_queue (ticket_id, target_role, kind, message, payload, "
                f"dedupe_key, next_attempt_at) VALUES ('{first}', 'audit-2', 'transition', 'earlier', '{{}}', 'earlier:{first}', "
                "clock_timestamp() + interval '1 hour');")
        check(any(first in m for m in rig.since(mark, "audit")), f"{way}: the reviewer is told of {first}: {rig.typed[mark:]}")
        mark = len(rig.typed)
        rig.seed(second, "audit", "audit")
        rig.passes(2)
        check(rig.about(mark, "audit", second) == []
              and rig.waiting(second, "audit") == [f"open_ticket: {first} is still open with audit"],
              f"{way}: {second} waits for {first}: {rig.typed[mark:]} {rig.waiting(second, 'audit')}")
        rig.do(first, "audit_sign_off", "audit", text="Audited.")
        rig.turn_ends("audit")
        rig.passes(2)
        check(rig.about(mark, "audit", second) == ["/clear", second],
              f"{way}: then {second} goes out after one clear, once: {rig.typed[mark:]}")
        rig.do(second, "audit_sign_off", "audit", text="Audited.")
        rig.turn_ends("audit")


def released_1(rig: Rig) -> None:
    released(rig, 0)


def released_2(rig: Rig) -> None:
    released(rig, 1)


def news_of_the_other(rig: Rig) -> None:
    """Two reviews are open, one only ever told of by updates: a further update about it does not make it the later one."""
    rig.in_a_turn("audit-2")

    def held(on: bool) -> None:
        rig.do("PGU-360", "set_blockers", "director", blocked_by=["PGU-900"] if on else [],
               blocked_reason="needs PGU-900" if on else "")
        for _ in range(2):
            rig.passes()
            rig.turn_ends("audit")

    rig.seed("PGU-900", "analysis", "director")
    rig.seed("PGU-360", "audit", "audit")
    held(True)
    held(False)
    held(True)
    rig.seed("PGU-361", "audit", "audit")
    rig.handed("PGU-361", "audit")
    held(False)
    rig.sql("DELETE FROM ticket_board.ticket_notification_queue;")
    mark = len(rig.typed)
    rig.sql("SELECT ticket_board.enqueue_transition_notification(t.id, t.title, 'inspection', t.state, t.assignee, "
            "t.updated_at, t.ticket_number, t.id || ' -- again') FROM ticket_board.tickets t WHERE t.id = 'PGU-361';",
            rig.admin)
    rig.passes(2)
    check("PGU-361" in rig.since(mark, "audit"), f"PGU-361 is the work under way, and does not wait: {rig.typed[mark:]} "
                                                 f"{rig.waiting('PGU-361', 'audit')}")


def blocked_while_it_waits(rig: Rig) -> None:
    """The second review is blocked and released behind the open one, then is the only one, and a third enters."""
    rig.in_a_turn("audit-2")
    rig.seed("PGU-350", "audit", "audit")
    rig.handed("PGU-350", "audit")
    rig.seed("PGU-351", "audit", "audit")
    rig.passes()
    rig.turn_ends("audit")
    mark = len(rig.typed)
    rig.do("PGU-351", "add_comment", "director", text="Look at the second file first.")
    for _ in range(2):
        rig.passes()
        rig.turn_ends("audit")
    check(any("PGU-351" in m for m in rig.since(mark, "audit")), f"the comment is passed on: {rig.typed[mark:]}")
    check("/clear" not in rig.since(mark, "audit")
          and "open_ticket: PGU-350 is still open with audit" in rig.waiting("PGU-351", "audit"),
          f"news of a review that waits its turn does not hand it over: {rig.typed[mark:]} {rig.waiting('PGU-351', 'audit')}")
    rig.do("PGU-351", "set_blockers", "director", blocked_by=["operator:someone"], blocked_reason="needs a person")
    for _ in range(2):
        rig.passes()
        rig.turn_ends("audit")
    rig.do("PGU-351", "release_external_blocker", "director", ref="operator:someone", reason="Done.")
    for _ in range(2):
        rig.passes()
        rig.turn_ends("audit")
    check("/clear" not in rig.since(mark, "audit"), f"PGU-350's review is still there: {rig.typed[mark:]}")
    rig.do("PGU-350", "audit_sign_off", "audit", text="Audited.")
    rig.turn_ends("audit")
    rig.passes(2)
    rig.turn_ends("audit")
    mark = len(rig.typed)
    rig.seed("PGU-352", "audit", "audit")
    rig.passes(2)
    check(rig.about(mark, "audit", "PGU-352") == []
          and rig.waiting("PGU-352", "audit") == ["open_ticket: PGU-351 is still open with audit"],
          f"PGU-352 waits for PGU-351: {rig.typed[mark:]} {rig.waiting('PGU-352', 'audit')}")


def quiet_reviewer(rig: Rig) -> None:
    rig.in_a_turn("audit-2")
    rig.seed("PGU-300", "audit", "audit")
    rig.passes()
    mark = len(rig.typed)
    rig.seed("PGU-301", "audit", "audit")
    rig.turn_ends("audit")
    rig.passes(2)
    prompts = [m for r, m in rig.typed[mark:] if r == "audit"]
    check(len(prompts) == 1 and prompts[0].startswith("PGU-300 is still yours and this turn ended without resolving it"),
          f"the quiet reviewer is prompted, once, about the open ticket: {prompts}")
    rig.turn_ends("audit")
    rig.listener.unresolved_turn_grace_seconds = 1
    time.sleep(2)
    rig.passes()
    told = json.loads(rig.sql("SELECT coalesce(json_agg(ticket_id ORDER BY id), '[]')::text FROM ticket_board.notification_trace "
                              "WHERE target_role = 'director' AND kind = 'unresolved_turn' AND event = 'enqueue';"))
    check(told == ["PGU-300"], f"after the grace the Director is told of it: {told}")
    check(not any("PGU-301" in m for _r, m in rig.typed[mark:]) and "/clear" not in rig.since(mark, "audit"),
          f"and nobody is asked about the ticket that waits: {rig.typed[mark:]}")


def two_auditors(rig: Rig) -> None:
    rig.seed("PGU-400", "audit", "audit")
    rig.handed("PGU-400", "audit")
    mark = len(rig.typed)
    rig.seed("PGU-401", "audit", "audit-2")
    rig.passes(elapsed=False)
    check(rig.since(mark, "audit-2") == ["/clear", "PGU-401"] and rig.about(mark, "audit", "PGU-401") == [],
          f"the free auditor is handed its ticket on the next pass: {rig.typed[mark:]}")
    # Typed, but the turn it should have started was never seen: it may be under way all the same.
    rig.sql("UPDATE ticket_board.notification_trace SET event = 'send_unconfirmed' WHERE event = 'send' AND ticket_id = 'PGU-401';")
    rig.seed("PGU-402", "audit", "audit-2")
    rig.turn_ends("audit-2")
    rig.passes(2)
    check(rig.waiting("PGU-402", "audit-2") == ["open_ticket: PGU-401 is still open with audit-2"],
          f"each auditor's own open review holds its own next one: {rig.waiting('PGU-402', 'audit-2')}")


def wait_ends_meanwhile(rig: Rig) -> None:
    """A review that waited comes back while its reviewer has the next one: the work under way is the later hand-off."""
    rig.in_a_turn("audit-2")
    rig.seed("PGU-500", "audit", "audit")
    rig.handed("PGU-500", "audit")
    rig.do("PGU-500", "request_dependency", "audit", role="ops", reason="Which image?")
    # A wait older than the four hours it counts as fresh is still a recorded wait.
    rig.sql("UPDATE ticket_board.ticket_notification_state SET awaiting_since_at = clock_timestamp() - interval '5 hours' "
            "WHERE ticket_id = 'PGU-500';")
    rig.seed("PGU-501", "audit", "audit")
    rig.handed("PGU-501", "audit")
    rig.do("PGU-500", "clear_awaiting_role", "director")
    rig.sql("DELETE FROM ticket_board.ticket_notification_queue;")
    mark = len(rig.typed)
    rig.seed("PGU-502", "audit", "audit")
    for ticket in ("PGU-500", "PGU-501"):  # both are told of again
        rig.sql(f"SELECT ticket_board.enqueue_transition_notification(t.id, t.title, 'inspection', t.state, t.assignee, "
                f"t.updated_at, t.ticket_number, t.id || ' -- again') FROM ticket_board.tickets t WHERE t.id = '{ticket}';",
                rig.admin)
    rig.passes(2)
    check(rig.waiting("PGU-500", "audit") == ["open_ticket: PGU-501 is still open with audit"]
          and "PGU-501" in rig.since(mark, "audit") and rig.about(mark, "audit", "PGU-500") == [],
          f"of two handed over, the later is under way and the other waits for it: {rig.typed[mark:]} "
          f"{rig.waiting('PGU-500', 'audit')}")
    rig.sql("DELETE FROM ticket_board.ticket_notification_queue WHERE ticket_id = 'PGU-500';")
    rig.do("PGU-501", "audit_sign_off", "audit", text="Audited.")
    rig.turn_ends("audit")
    rig.passes()
    check(rig.waiting("PGU-502", "audit") == ["open_ticket: PGU-500 is still open with audit"],
          f"the one that waited is open again, and holds the next: {rig.waiting('PGU-502', 'audit')}")
    rig.seed("PGU-503", "analysis", "director")
    rig.do("PGU-500", "set_blockers", "director", blocked_by=["PGU-503"], blocked_reason="needs PGU-503")
    rig.do("PGU-503", "force_move", "director", state="done", assignee="unassigned")
    check(rig.sql("SELECT resolved FROM ticket_board.ticket_blockers WHERE ticket_id = 'PGU-500';") == "t",
          "the blocker is met, and still recorded")
    rig.passes()
    check(rig.waiting("PGU-502", "audit") == ["open_ticket: PGU-500 is still open with audit"],
          f"a blocker that was met holds the reviewer up no more: {rig.waiting('PGU-502', 'audit')}")
    rig.do("PGU-500", "await_role", "director", role="audit")
    rig.passes()
    check(rig.waiting("PGU-502", "audit") == ["open_ticket: PGU-500 is still open with audit"],
          f"a wait on the reviewer itself is the reviewer's to act on: {rig.waiting('PGU-502', 'audit')}")


def wait_ends_before_the_send(rig: Rig) -> None:
    """The open ticket's wait ends between the claim and the send: the last look, before a clear, sees it."""
    rig.in_a_turn("audit-2")
    rig.seed("PGU-510", "audit", "audit")
    rig.handed("PGU-510", "audit")
    rig.do("PGU-510", "request_dependency", "audit", role="ops", reason="Which image?")
    mark, cleared = len(rig.typed), []

    def recheck_delay(_seconds: float) -> None:
        if not cleared and rig.sql("SELECT count(*) FROM ticket_board.ticket_notification_queue WHERE ticket_id = 'PGU-511' "
                                   "AND claimed_at IS NOT NULL;") == "1":
            cleared.append(rig.do("PGU-510", "clear_awaiting_role", "director"))

    rig.listener.pre_send_recheck_delay_seconds, rig.listener.sleeper = 1, recheck_delay
    rig.seed("PGU-511", "audit", "audit")
    rig.passes()
    check(cleared and rig.about(mark, "audit", "PGU-511") == []
          and rig.waiting("PGU-511", "audit") == ["open_ticket: PGU-510 is still open with audit"],
          f"nothing is cleared for PGU-511: {cleared} {rig.typed[mark:]} {rig.waiting('PGU-511', 'audit')}")


def asked_mid_ticket(rig: Rig) -> None:
    """An ephemeral implementer: a question about another role's ticket waits for its own; the board moves its slot."""
    rig.seed("PGU-600", "in_progress", "main")
    rig.handed("PGU-600", "main")
    rig.seed("PGU-601", "in_progress", "ops")
    rig.passes()
    rig.turn_ends("main")  # its pane is free: a background command is all it waits for
    mark = len(rig.typed)
    rig.do("PGU-601", "request_dependency", "ops", role="main", reason="Which schema?")
    rig.passes(2)
    check(rig.about(mark, "main", "PGU-601") == []
          and rig.waiting("PGU-601", "main")[:1] == ["open_ticket: PGU-600 is still open with main"],
          f"a question about another ticket does not clear main in the middle of its own: {rig.typed[mark:]} "
          f"{rig.waiting('PGU-601', 'main')}")
    # main records that its own ticket waits too: it is free to answer, so two roles never wait on each other.
    rig.do("PGU-600", "request_dependency", "main", role="ops", reason="Which image?")
    rig.turn_ends("main")
    rig.passes(2)
    check(rig.since(mark, "main")[:1] == ["/clear"] and "PGU-601" in rig.typed[-1][1] + rig.typed[-2][1],
          f"once its own ticket waits, the question reaches it: {rig.typed[mark:]}")
    rig.do("PGU-600", "clear_awaiting_role", "director")
    # The board gives the slot to PGU-602 and back, with both handed over and neither blocked: PGU-600's turn again.
    rig.seed("PGU-901", "analysis", "director")
    rig.turn_ends("main")
    rig.do("PGU-600", "set_blockers", "director", blocked_by=["PGU-901"], blocked_reason="needs PGU-901")
    rig.passes()
    rig.turn_ends("main")
    rig.seed("PGU-602", "in_progress", "main")
    rig.handed("PGU-602", "main")
    rig.do("PGU-600", "set_blockers", "director", blocked_by=[], blocked_reason="")
    rig.do("PGU-602", "set_blockers", "director", blocked_by=["PGU-901"], blocked_reason="needs PGU-901")
    rig.do("PGU-602", "set_blockers", "director", blocked_by=[], blocked_reason="")
    focus = rig.sql("SELECT ticket_id FROM ticket_board.serial_focus WHERE implementer = 'main';")
    check(focus == "PGU-600", f"the slot is PGU-600's again: {focus}")
    mark = len(rig.typed)
    # Its wait was cleared after the question had come in between: that hand-off waits half a minute (SYRD-1210).
    rig.sql("UPDATE ticket_board.ticket_notification_queue SET next_attempt_at = clock_timestamp() WHERE payload ? 'moment';")
    rig.passes(2)
    check(any(m.startswith("PGU-600") for m in rig.since(mark, "main")),
          f"the ticket the board made active is never held by one that only waits for the slot: {rig.typed[mark:]} "
          f"{rig.waiting('PGU-600', 'main')}")


def other_role(rig: Rig, role: str, state: str, first: str, second: str, decide) -> None:
    rig.seed(first, state, role)
    rig.handed(first, role)
    mark = len(rig.typed)
    rig.seed(second, state, role)
    rig.passes(2)
    typed = [m for r, m in rig.typed[mark:] if r == role]
    check("/clear" not in typed and not any(second in m for m in typed)
          and rig.waiting(second, role) == [f"open_ticket: {first} is still open with {role}"],
          f"{role} is not cleared before it decided {first}: {typed} {rig.waiting(second, role)}")
    decide(first)
    rig.turn_ends(role)
    rig.passes(2)
    typed = [m for r, m in rig.typed[mark:] if r == role]
    check(typed.count("/clear") == 1 and sum(second in m for m in typed) == 1 and second in typed[typed.index("/clear") + 1],
          f"{role} takes {second} next, after a clear, once: {typed}")


def librarian(rig: Rig) -> None:
    other_role(rig, "librarian", "documentation", "PGU-700", "PGU-701",
               lambda t: rig.do(t, "documentation_no_change", "librarian", reason="No page describes this."))


def router(rig: Rig) -> None:
    other_role(rig, "router", "in_progress", "PGU-710", "PGU-711",
               lambda t: rig.do(t, "router_assign", "router", assignee="app", revision=rig.revision(t)))


def ended_notice(rig: Rig) -> None:
    """News that a ticket ended is not a hand-off: nothing is cleared for it, and it is not kept for later."""
    rig.in_a_turn("audit-2")
    rig.seed("PGU-520", "audit", "audit")
    rig.handed("PGU-520", "audit")
    rig.do("PGU-520", "request_dependency", "audit", role="ops", reason="Which image?")
    rig.turn_ends("audit")
    rig.seed("PGU-521", "audit", "audit")
    rig.passes()
    rig.turn_ends("audit")
    check(rig.about(0, "audit", "PGU-521") == ["/clear", "/clear", "PGU-521"], f"{rig.typed}")
    rig.do("PGU-520", "force_move", "director", state="done", assignee="audit")
    mark = len(rig.typed)
    rig.passes(2)
    check(rig.about(mark, "audit", "PGU-520") == ["PGU-520"], f"told while PGU-521 is open: {rig.typed[mark:]} "
                                                              f"{rig.waiting('PGU-520', 'audit')}")


def persistent_role(rig: Rig) -> None:
    """A reviewer that keeps one conversation is not held: nothing of its is cleared."""
    rig.seed("PGU-800", "audit", "audit")
    rig.passes()
    rig.turn_ends("audit")
    rig.seed("PGU-801", "audit", "audit")
    rig.passes()
    handed = [m for m in rig.since(0, "audit") if m in ("/clear", "PGU-800", "PGU-801")]
    check(handed == ["PGU-800", "PGU-801"], f"as before: {rig.typed}")


def incident_with_child(rig: Rig) -> None:
    incident(rig, "PGU-100", "PGU-101", child=True)


def incident_idle(rig: Rig) -> None:
    incident(rig, "PGU-110", "PGU-111", child=False)


def ways_out_1(rig: Rig) -> None:
    ways_out(rig, 0)


def ways_out_2(rig: Rig) -> None:
    ways_out(rig, 1)


def ways_out_3(rig: Rig) -> None:
    ways_out(rig, 2)


def persistent() -> dict:
    cfg = document()
    next(r for r in cfg["roles"] if r["name"] == "audit")["ephemeral"] = False
    return cfg


def gated() -> dict:
    cfg = with_router(with_documentation_gate(document(), librarian={"runtime": "claude"}), runtime="claude")
    for role in cfg["roles"]:
        if role["name"] in ("librarian", "router"):
            role["ephemeral"] = True
    return cfg


#: Every case, and the workflow its board runs.
CASES = {case.__name__: (case, workflow) for case, workflow in (
    (incident_with_child, lambda: document(auditors=2)), (incident_idle, lambda: document(auditors=2)),
    (ways_out_1, lambda: document(auditors=2)), (ways_out_2, lambda: document(auditors=2)),
    (ways_out_3, lambda: document(auditors=2)), (quiet_reviewer, lambda: document(auditors=2)),
    (freed_at_once, lambda: document(auditors=2)), (freed_beside_a_held_one, lambda: document(auditors=2)),
    (released_1, lambda: document(auditors=2)), (released_2, lambda: document(auditors=2)),
    (blocked_while_it_waits, lambda: document(auditors=2)), (news_of_the_other, lambda: document(auditors=2)),
    (two_auditors, lambda: document(auditors=2)), (wait_ends_meanwhile, lambda: document(auditors=2)),
    (wait_ends_before_the_send, lambda: document(auditors=2)), (ended_notice, lambda: document(auditors=2)),
    (asked_mid_ticket, lambda: document(ephemeral=("audit", "main"))), (librarian, gated), (router, gated),
    (persistent_role, persistent))}


def run_case(name: str, socket_dir: str, port: str, root: str) -> int:
    case, workflow = CASES[name]
    with tempfile.TemporaryDirectory(prefix="syrd1132.") as tmp:
        rig = Rig(SimpleNamespace(socket_dir=Path(socket_dir), port=int(port), root=Path(root)), name, workflow(), Path(tmp))
        try:
            case(rig)
        finally:
            rig.stop()
    print(f"{name}: {CHECKS} checks passed")
    return 0


def main(names: list[str]) -> int:
    with tempfile.TemporaryDirectory(prefix="syrd-ticket-own.") as own:
        with fixture_processes.owned(own) as run:
            code = _main(names)
        left = run.sentinel()
    check(left == [], f"every fixture process this suite started is gone, by pid and start time: {left}")
    return code


def _main(names: list[str]) -> int:
    """Each case in a process of its own, on its own copy of one board as production builds it: a pass is mostly waiting."""
    names = names or list(CASES)
    with temporary_cluster(prefix="s1132", shutdown="immediate") as cluster:
        rig_board.build_board(cluster, "built")
        for name in names:
            fixture.run(["createdb", "-h", str(cluster.socket_dir), "-p", str(cluster.port), "-U", "postgres", "-T", "built", name])
        at = ["--case", str(cluster.socket_dir), str(cluster.port), str(cluster.root)]
        with ThreadPoolExecutor(8) as pool:
            runs = list(pool.map(lambda name: subprocess.run([sys.executable, "-B", __file__, *at, name], text=True,
                                                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT), names))
    for name, run in zip(names, runs):
        print(run.stdout.strip().splitlines()[-1] if run.returncode == 0 else f"FAILED {name}\n{run.stdout}")
    failed = [name for name, run in zip(names, runs) if run.returncode]
    assert not failed, f"failed: {failed}"
    print(f"open_ticket_hold_test: {len(names)} cases passed")
    return 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["--case"]:
        # The board is already built: this case's database is a copy of it.
        rig_board.build_board = lambda cluster, dbname, before=None: fixture.conninfo(cluster.socket_dir, cluster.port, dbname)
        raise SystemExit(run_case(sys.argv[5], *sys.argv[2:5]))
    raise SystemExit(main(sys.argv[1:]))
