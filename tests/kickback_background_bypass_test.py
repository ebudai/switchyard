#!/usr/bin/env python3
"""SYRD-1247: a role's active kick-back is delivered past another ticket's background command."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(ROOT / "tests"))

from scripts.ticket_board import background_child, kickback_background_bypass, notify_listener
from scripts.ticket_board.notification_activity_hold import (
    ActivityTrace,
    ChildHoldTrace,
    PRIOR_TURN_CHILD_WORK,
)
from scripts.ticket_board.notification_dispatch import ComposerSnapshot
from scripts.ticket_board.notify_listener import (
    PaneActivityGate,
    PaneHookStateStore,
    TicketBoardNotifyListener,
)
from standalone_test_runner import run_module_tests
from ticket_board_notify_listener_test import (
    FakeConnection,
    constant_cursor_runner,
    targeted_capture_runner,
)

QUIET_PANE = "─" * 60 + "\n❯ \n" + "─" * 60 + "\n"
COMPOSING_PANE = "─" * 60 + "\n❯ half-typed draft\n" + "─" * 60 + "\n"
WORKFLOW = json.loads((ROOT / "examples/workflows/inspection.json").read_text(encoding="utf-8"))


class _FakeResult:
    description = None

    def __init__(self, rows: list[Any]):
        self._rows = list(rows)

    def fetchone(self) -> Any:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[Any]:
        return list(self._rows)


class FakeBoardConn(FakeConnection):
    """`FakeConnection` extended with `serial_focus`, `ticket_notification_state`, and `execution_leases`."""

    def __init__(
        self,
        *,
        tickets: dict[str, dict[str, Any]],
        serial_focus: dict[str, str],
        leases: list[dict[str, Any]] | None = None,
        queue_rows: list[tuple[Any, ...]] | None = None,
    ) -> None:
        super().__init__(queue_rows or [])
        self.tickets = tickets
        self.serial_focus = serial_focus
        self.leases = list(leases or [])

    def execute(self, sql: Any, params: Any = None) -> Any:
        q = " ".join(str(sql).split())
        if "SELECT to_regclass('ticket_board.serial_focus')" in q or (
            "SELECT to_regclass(%s)" in q and params and params[0] == "ticket_board.serial_focus"
        ):
            return _FakeResult([(True,)])
        if "SELECT to_regclass('ticket_board.execution_leases')" in q or (
            "SELECT to_regclass(%s)" in q and params and params[0] == "ticket_board.execution_leases"
        ):
            return _FakeResult([(True,)])
        if "FROM ticket_board.serial_focus WHERE implementer = %s" in q:
            active = self.serial_focus.get(str(params[0]))
            return _FakeResult([(active,)] if active else [])
        if "JOIN ticket_board.ticket_notification_state ns ON ns.ticket_id = t.id WHERE t.id = %s" in q:
            tid = str(params[0])
            t = self.tickets.get(tid)
            if not t:
                return _FakeResult([])
            return _FakeResult([(
                t["state"],
                t["assignee"],
                bool(t.get("manually_controlled", False)),
                t.get("previous_state", ""),
                bool(t.get("has_blocker", False)),
                bool(t.get("already_handed_over", False)),
            )])
        if "FROM ticket_board.execution_leases l JOIN ticket_board.tickets t ON t.id = l.ticket_id" in q:
            role, children = str(params[0]), set(params[1])
            out = []
            for lease in self.leases:
                if lease.get("role") == role and lease.get("ended_at") is None and lease.get("child") in children:
                    t = self.tickets.get(lease["ticket_id"])
                    if t:
                        out.append((lease["ticket_id"], t["state"], t["assignee"]))
            return _FakeResult(out)
        if "SELECT child, ticket_id FROM ticket_board.execution_leases WHERE child = ANY" in q:
            children = set(params[0])
            return _FakeResult([
                (lease["child"], lease["ticket_id"])
                for lease in self.leases
                if lease.get("child") in children and lease.get("ticket_id")
            ])
        if "SELECT child, ticket_id, pid, start_ticks, evidence, ended_at FROM ticket_board.execution_leases" in q:
            role, children = str(params[0]), set(params[1])
            return _FakeResult([
                lease for lease in self.leases
                if lease.get("role") == role and (lease.get("ended_at") is None or lease.get("child") in children)
            ])
        if "SELECT id, state, assignee FROM ticket_board.tickets WHERE id = ANY" in q:
            wanted = set(params[0])
            return _FakeResult([
                (tid, t["state"], t["assignee"])
                for tid, t in self.tickets.items()
                if tid in wanted
            ])
        return super().execute(sql, params)


def _queue_row(
    notification_id: int,
    ticket_id: str,
    *,
    target_role: str = "main",
    kind: str = "transition",
    state: str = "in_progress",
    old_state: str = "audit",
    message: str | None = None,
    extra_payload: dict[str, Any] | None = None,
) -> tuple[Any, ...]:
    msg = message or f"{ticket_id} -- Test ticket entered Implementation"
    payload_dict: dict[str, Any] = {
        "kind": kind,
        "id": ticket_id,
        "title": "Test ticket",
        "old_state": old_state,
        "new_state": state,
        "assignee": target_role,
        "target_role": target_role,
        "message": msg,
    }
    if extra_payload:
        payload_dict.update(extra_payload)
    return (notification_id, ticket_id, target_role, msg, json.dumps(payload_dict), 0)


def _run_listener_case(
    *,
    tickets: dict[str, dict[str, Any]],
    serial_focus: dict[str, str],
    holders: tuple[background_child.Holder, ...],
    trace_reason: str = PRIOR_TURN_CHILD_WORK,
    hook_state: str = "idle",
    hook_source: str = "claude.Stop",
    pane_text: str = QUIET_PANE,
    leases: list[dict[str, Any]] | None = None,
    ticket_id: str = "RLG-372",
    target_role: str = "main",
    kind: str = "transition",
    old_state: str = "audit",
    extra_payload: dict[str, Any] | None = None,
    process_table: tuple[tuple[Any, ...], ...] = (),
    proc_root: Path = Path("/proc"),
    workflow: dict[str, Any] = WORKFLOW,
) -> tuple[list[tuple[str, str]], FakeBoardConn]:
    target = notify_listener.ROLE_TO_TARGET.get(target_role, f"syrd-{target_role}:0.0")
    now = [1_800_000_000.0]
    with tempfile.TemporaryDirectory() as tmp:
        state_store = PaneHookStateStore(Path(tmp))
        state_store.write(target, hook_state, source=hook_source, now=now[0] - 5.0)

        class _StubGate:
            def __init__(self) -> None:
                self.state_store = state_store
                self.role_targets = {target_role: target}
                self.role_identities: dict[str, Any] = {}
                self.proc_root = proc_root
                self._trace = (
                    ChildHoldTrace(True, trace_reason, "", holders)
                    if trace_reason in ("pane_child_work", "prior_turn_child_work", "orphaned_prior_turn_waiter")
                    else ActivityTrace(True, trace_reason)
                )

            def is_working(self, _t: str) -> bool:
                return False

            def pre_send_busy(self, _t: str) -> bool:
                return True

            def last_trace(self, _t: str) -> ActivityTrace:
                return self._trace

            def child_holders(self, _t: str) -> tuple[background_child.Holder, ...]:
                return holders

            def _pane_pid(self, _t: str) -> int:
                return 100

            def process_table_reader(self) -> tuple[tuple[Any, ...], ...]:
                return process_table

            def composer_snapshot(self, _t: str) -> ComposerSnapshot:
                return notify_listener.composer_snapshot_from_pane_text(pane_text)

        gate = _StubGate()
        conn = FakeBoardConn(
            tickets=tickets,
            serial_focus=serial_focus,
            leases=leases,
            queue_rows=[_queue_row(1001, ticket_id, target_role=target_role, kind=kind, old_state=old_state, extra_payload=extra_payload)],
        )
        sent: list[tuple[str, str]] = []
        listener = TicketBoardNotifyListener(
            conninfo="dbname=test",
            sender=lambda t, m: sent.append((t, m)),
            activity_gate=gate.is_working,
            connector=lambda *a, **k: conn,
            poll_seconds=0,
            pre_send_recheck_delay_seconds=0,
            prior_turn_hold_max_seconds=900.0,
            submission_confirm_seconds=0.0,
            monotonic=lambda: now[0],
        )
        listener.role_targets = {target_role: target}
        listener.workflow = workflow
        listener.refresh_workflow = lambda _conn: None  # type: ignore[method-assign]
        listener.eligibility.drop_if_stale = lambda *a, **k: False  # type: ignore[method-assign]
        listener.listen_once(max_notifications=1)
        return sent, conn


def test_kickback_delivered_past_leased_other_ticket_command() -> None:
    holder = background_child.Holder(
        session=500, pgid=500, pid=500, started_at=1_799_999_000.0,
        command="switchyard-bounded --expect 90m --deadline 3h -- pytest",
        cwd="/tmp/clean-clone-rlg-333", finished_turn=True,
    )
    sent, conn = _run_listener_case(
        tickets={
            "RLG-333": {"state": "in_progress", "assignee": "main", "previous_state": "analysis"},
            "RLG-372": {"state": "in_progress", "assignee": "main", "previous_state": "audit"},
        },
        serial_focus={"main": "RLG-372"},
        holders=(holder,),
        leases=[{"child": holder.key, "ticket_id": "RLG-333", "role": "main", "ended_at": None}],
    )
    assert len(sent) == 1, f"active kick-back must be delivered past another ticket's leased command: {sent}"
    msg = sent[0][1]
    assert "RLG-333" in msg and "pid 500" in msg, f"notice must name other ticket and pid: {msg}"
    assert "Do not work in its worktree" in msg, f"notice must warn against working in other worktree: {msg}"
    assert "not stopped" in msg and "waiting in your queue behind RLG-372" in msg, f"notice must explain queue & continuation: {msg}"
    assert "can be submitted once it is the active ticket again" in msg, msg
    assert any(t and "gate_bypass" in str(t) for t in conn.traces), f"gate_bypass trace expected: {conn.traces}"


def test_kickback_delivered_past_nested_session_of_leased_command() -> None:
    """Clean clone + nested child session (`pane_child_work`) folded into A's lease."""
    nested = background_child.Holder(
        session=600, pgid=600, pid=600, started_at=1_799_999_500.0,
        command="pytest tests/slow_test.py", cwd="/tmp/clean-clone-rlg-333", finished_turn=False,
    )
    table = (
        (100, 1, 0, 100, 1_799_990_000.0),
        (500, 100, 10, 500, 1_799_999_000.0),
        (600, 500, 20, 600, 1_799_999_500.0),
    )
    with tempfile.TemporaryDirectory() as proc_tmp:
        p500 = Path(proc_tmp) / "500"
        p500.mkdir()
        # /proc/<pid>/stat: fields[19] after ') ' is start_ticks
        fields = ["S", "100", "500", "500"] + ["0"] * 15 + ["12345"]
        (p500 / "stat").write_text(f"500 (python3) {' '.join(fields)}\n", encoding="utf-8")
        sent, _ = _run_listener_case(
            tickets={
                "RLG-333": {"state": "in_progress", "assignee": "main", "previous_state": "analysis"},
                "RLG-372": {"state": "in_progress", "assignee": "main", "previous_state": "audit"},
            },
            serial_focus={"main": "RLG-372"},
            holders=(nested,),
            trace_reason="pane_child_work",
            leases=[{
                "child": "500@1799999000", "ticket_id": "RLG-333", "role": "main",
                "pid": 500, "start_ticks": 12345, "evidence": {"sessions": [500]}, "ended_at": None,
            }],
            process_table=table,
            proc_root=Path(proc_tmp),
        )
    assert len(sent) == 1, f"nested session under A's lease must resolve to A and allow kick-back: {sent}"
    assert "RLG-333" in sent[0][1] and "pid 600" in sent[0][1]


def test_kickback_delivered_past_worktree_command_without_lease() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = Path(tmp) / "repo"
        wt = Path(tmp) / "rlg-333-main"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
        (repo / "README").write_text("hi\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "README"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)
        subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", "-b", "rlg-333", str(wt)], check=True)

        holder = background_child.Holder(
            session=501, pgid=501, pid=501, started_at=1_799_999_000.0,
            command="pytest", cwd=str(wt), finished_turn=True,
        )
        sent, _ = _run_listener_case(
            tickets={
                "RLG-333": {"state": "in_progress", "assignee": "main", "previous_state": "analysis"},
                "RLG-372": {"state": "in_progress", "assignee": "main", "previous_state": "audit"},
            },
            serial_focus={"main": "RLG-372"},
            holders=(holder,),
            leases=[],
        )
        assert len(sent) == 1, f"worktree-attributed command of A must allow active kick-back B: {sent}"
        assert "RLG-333" in sent[0][1] and str(wt) in sent[0][1]


def test_second_order_returned_active_first_then_other_run_started_and_turn_ends() -> None:
    """Director 2026-12-28 order: B is already active & held while in turn; role starts A's run; turn ends -> B delivers."""
    holder_a = background_child.Holder(
        session=700, pgid=700, pid=700, started_at=1_799_999_800.0,
        command="switchyard-bounded --deadline 170m -- pytest", cwd="/tmp/rlg-367", finished_turn=True,
    )
    tickets = {
        "RLG-367": {"state": "in_progress", "assignee": "main", "previous_state": "analysis"},
        "RLG-331": {"state": "in_progress", "assignee": "main", "previous_state": "audit"},
    }
    # Step 1: while role is still in a turn, B waits.
    sent_busy, _ = _run_listener_case(
        tickets=tickets, serial_focus={"main": "RLG-331"}, holders=(holder_a,),
        trace_reason="hook_busy", hook_state="busy", hook_source="claude.UserPromptSubmit",
        leases=[{"child": holder_a.key, "ticket_id": "RLG-367", "role": "main", "ended_at": None}],
        ticket_id="RLG-331",
    )
    assert sent_busy == [], f"must still wait while in a turn: {sent_busy}"

    # Step 2: turn ends (claude.Stop), A's command still running -> B is delivered immediately.
    sent_idle, _ = _run_listener_case(
        tickets=tickets, serial_focus={"main": "RLG-331"}, holders=(holder_a,),
        trace_reason=PRIOR_TURN_CHILD_WORK, hook_state="idle", hook_source="claude.Stop",
        leases=[{"child": holder_a.key, "ticket_id": "RLG-367", "role": "main", "ended_at": None}],
        ticket_id="RLG-331",
    )
    assert len(sent_idle) == 1, f"must deliver once turn ends: {sent_idle}"
    assert "RLG-367" in sent_idle[0][1] and "waiting in your queue behind RLG-331" in sent_idle[0][1]


def test_negative_cases_still_hold() -> None:
    holder_a = background_child.Holder(
        session=500, pgid=500, pid=500, started_at=1_799_999_000.0,
        command="pytest", cwd="/tmp/clone-a", finished_turn=True,
    )
    holder_b = background_child.Holder(
        session=501, pgid=501, pid=501, started_at=1_799_999_000.0,
        command="pytest", cwd="/tmp/clone-b", finished_turn=True,
    )
    holder_unknown = background_child.Holder(
        session=502, pgid=502, pid=502, started_at=1_799_999_000.0,
        command="sleep 300", cwd="/tmp/unknown", finished_turn=True,
    )
    base_tickets = {
        "RLG-333": {"state": "in_progress", "assignee": "main", "previous_state": "analysis"},
        "RLG-372": {"state": "in_progress", "assignee": "main", "previous_state": "audit"},
        "RLG-400": {"state": "in_progress", "assignee": "main", "previous_state": "analysis"},
    }
    lease_a = [{"child": holder_a.key, "ticket_id": "RLG-333", "role": "main", "ended_at": None}]
    lease_b = [{"child": holder_b.key, "ticket_id": "RLG-372", "role": "main", "ended_at": None}]

    # 1. Command belongs to B itself -> holds
    sent, _ = _run_listener_case(tickets=base_tickets, serial_focus={"main": "RLG-372"}, holders=(holder_b,), leases=lease_b)
    assert sent == [], "command of returned ticket itself must hold"

    # 2. Command whose ticket is not known -> holds
    sent, _ = _run_listener_case(tickets=base_tickets, serial_focus={"main": "RLG-372"}, holders=(holder_unknown,), leases=[])
    assert sent == [], "unknown command must hold"

    # 3. Mix of A's command and an unknown command -> holds (EVERY holder must be another ticket)
    sent, _ = _run_listener_case(tickets=base_tickets, serial_focus={"main": "RLG-372"}, holders=(holder_a, holder_unknown), leases=lease_a)
    assert sent == [], "unknown command alongside A's command must still hold"

    # 4. Role is in a turn -> holds
    sent, _ = _run_listener_case(tickets=base_tickets, serial_focus={"main": "RLG-372"}, holders=(holder_a,), leases=lease_a,
                                 hook_state="busy", hook_source="claude.UserPromptSubmit")
    assert sent == [], "busy hook must hold"

    # 5. Untrusted idle hook (e.g. team_launcher.start) -> holds
    sent, _ = _run_listener_case(tickets=base_tickets, serial_focus={"main": "RLG-372"}, holders=(holder_a,), leases=lease_a,
                                 hook_state="idle", hook_source="team_launcher.start")
    assert sent == [], "untrusted idle source must hold"

    # 6. Composer is not empty -> holds
    sent, _ = _run_listener_case(tickets=base_tickets, serial_focus={"main": "RLG-372"}, holders=(holder_a,), leases=lease_a,
                                 pane_text=COMPOSING_PANE)
    assert sent == [], "non-empty composer must hold"

    # 7. B is NOT the active ticket -> holds
    sent, _ = _run_listener_case(tickets=base_tickets, serial_focus={"main": "RLG-333"}, holders=(holder_a,), leases=lease_a)
    assert sent == [], "non-active kick-back must hold"

    # 8. Ordinary hand-off (previous_state = 'analysis', move, not return) -> holds
    sent, _ = _run_listener_case(tickets=base_tickets, serial_focus={"main": "RLG-400"}, holders=(holder_a,), leases=lease_a,
                                 ticket_id="RLG-400", old_state="analysis")
    assert sent == [], "ordinary hand-off (not a kick-back) must hold"

    # 9. Non-transition notice (comment) on kicked-back active B -> holds
    sent, _ = _run_listener_case(tickets=base_tickets, serial_focus={"main": "RLG-372"}, holders=(holder_a,), leases=lease_a,
                                 kind="comment")
    assert sent == [], "comment notice must still hold"

    # 10. Command of a done ticket alongside A's command -> holds (rule: every command must belong to another non-terminal ticket of the role)
    holder_done = background_child.Holder(
        session=503, pgid=503, pid=503, started_at=1_799_999_000.0,
        command="sleep 300", cwd="/tmp/clone-done", finished_turn=True,
    )
    done_tickets = {**base_tickets, "RLG-334": {"state": "done", "assignee": "main", "previous_state": "audit"}}
    lease_a_and_done = lease_a + [{"child": holder_done.key, "ticket_id": "RLG-334", "role": "main", "ended_at": None}]
    sent, _ = _run_listener_case(tickets=done_tickets, serial_focus={"main": "RLG-372"}, holders=(holder_a, holder_done), leases=lease_a_and_done)
    assert sent == [], "command of a terminal (done) ticket alongside A's command must hold"

    # 11. Command of another role's ticket alongside A's command -> holds
    holder_foreign = background_child.Holder(
        session=504, pgid=504, pid=504, started_at=1_799_999_000.0,
        command="sleep 300", cwd="/tmp/clone-foreign", finished_turn=True,
    )
    foreign_tickets = {**base_tickets, "RLG-335": {"state": "in_progress", "assignee": "app", "previous_state": "analysis"}}
    lease_a_and_foreign = lease_a + [{"child": holder_foreign.key, "ticket_id": "RLG-335", "role": "main", "ended_at": None}]
    sent, _ = _run_listener_case(tickets=foreign_tickets, serial_focus={"main": "RLG-372"}, holders=(holder_a, holder_foreign), leases=lease_a_and_foreign)
    assert sent == [], "command of another role's ticket alongside A's command must hold"

    # 12. B has an unresolved blocker -> holds
    blocked_tickets = {**base_tickets, "RLG-372": {**base_tickets["RLG-372"], "has_blocker": True}}
    sent, _ = _run_listener_case(tickets=blocked_tickets, serial_focus={"main": "RLG-372"}, holders=(holder_a,), leases=lease_a)
    assert sent == [], "blocked ticket must hold"

    # 13. B is manually controlled -> holds
    manual_tickets = {**base_tickets, "RLG-372": {**base_tickets["RLG-372"], "manually_controlled": True}}
    sent, _ = _run_listener_case(tickets=manual_tickets, serial_focus={"main": "RLG-372"}, holders=(holder_a,), leases=lease_a)
    assert sent == [], "manually controlled ticket must hold"

    # 14. B is assigned to another role in the board -> holds
    other_owner_tickets = {**base_tickets, "RLG-372": {**base_tickets["RLG-372"], "assignee": "app"}}
    sent, _ = _run_listener_case(tickets=other_owner_tickets, serial_focus={"main": "RLG-372"}, holders=(holder_a,), leases=lease_a)
    assert sent == [], "ticket assigned to another role must hold"

    # 15. Director pane is excluded (SYRD-1226 unchanged: kick-back bypass never fires for director)
    director_tickets = {
        "RLG-333": {"state": "in_progress", "assignee": "director", "previous_state": "analysis"},
        "RLG-372": {"state": "in_progress", "assignee": "director", "previous_state": "audit"},
    }
    director_lease = [{"child": holder_a.key, "ticket_id": "RLG-333", "role": "director", "ended_at": None}]
    dir_conn = FakeBoardConn(tickets=director_tickets, serial_focus={"director": "RLG-372"}, leases=director_lease)
    assert not kickback_background_bypass.is_active_kickback(
        dir_conn, WORKFLOW, ticket_id="RLG-372", target_role="director", kind="transition",
        payload="{}", eligibility=None, terminal_states={"done", "cancelled"},
    ), "director pane must be excluded from kick-back bypass"
    sent, conn = _run_listener_case(
        tickets=director_tickets, serial_focus={"director": "RLG-372"}, holders=(holder_a,), leases=director_lease,
        target_role="director", old_state="audit",
    )
    assert not any("gate_bypass" in str(t) for t in conn.traces), f"director must not trigger kick-back gate_bypass: {conn.traces}"
    assert all("not stopped" not in m for _, m in sent), f"director notice must not get kick-back bypass note: {sent}"

    # 16. Queue announcement -> holds (and is_active_kickback itself rejects it)
    queue_conn = FakeBoardConn(tickets=base_tickets, serial_focus={"main": "RLG-372"}, leases=lease_a)
    queue_payload = json.dumps({"queued_for": "main", "reserved_by": "RLG-333"})
    from scripts.ticket_board.notification_eligibility import NotificationEligibility
    stub_elig = NotificationEligibility.__new__(NotificationEligibility)
    assert not kickback_background_bypass.is_active_kickback(
        queue_conn, WORKFLOW, ticket_id="RLG-372", target_role="main", kind="transition",
        payload=queue_payload, eligibility=stub_elig, terminal_states={"done", "cancelled"},
    ), "queue announcement must be rejected by is_active_kickback"
    sent, _ = _run_listener_case(
        tickets=base_tickets, serial_focus={"main": "RLG-372"}, holders=(holder_a,), leases=lease_a,
        extra_payload={"queued_for": "main", "reserved_by": "RLG-333"},
    )
    assert sent == [], "queue announcement must hold"

    # 17. Kick-back was already handed over in this stage (e.g. later unblocked) -> holds
    handed_tickets = {**base_tickets, "RLG-372": {**base_tickets["RLG-372"], "already_handed_over": True}}
    sent, _ = _run_listener_case(tickets=handed_tickets, serial_focus={"main": "RLG-372"}, holders=(holder_a,), leases=lease_a)
    assert sent == [], "later notice after kick-back was already handed over must hold"


def test_audit_kickback_origin_return_to_other_implementation_stage() -> None:
    """SYRD-673: audit_kick_back returning to a second implementation stage (not tr['to']) still counts as a kick-back."""
    custom_wf = json.loads(json.dumps(WORKFLOW))
    custom_wf["stages"] = list(custom_wf["stages"]) + [{"name": "design", "kind": "implementation", "terminal": False}]
    holder_a = background_child.Holder(
        session=500, pgid=500, pid=500, started_at=1_799_999_000.0,
        command="pytest", cwd="/tmp/clone-a", finished_turn=True,
    )
    sent, _ = _run_listener_case(
        tickets={
            "RLG-333": {"state": "in_progress", "assignee": "main", "previous_state": "analysis"},
            "RLG-372": {"state": "design", "assignee": "main", "previous_state": "audit"},
        },
        serial_focus={"main": "RLG-372"},
        holders=(holder_a,),
        leases=[{"child": holder_a.key, "ticket_id": "RLG-333", "role": "main", "ended_at": None}],
        workflow=custom_wf,
    )
    assert len(sent) == 1, f"audit_kick_back origin return to another implementation stage must bypass: {sent}"


def test_keep_model_reason_formats_tickets() -> None:
    holder_a = background_child.Holder(
        session=500, pgid=500, pid=500, started_at=1_799_999_000.0,
        command="pytest", cwd="/tmp/clone-a", finished_turn=True,
    )
    assert kickback_background_bypass.keep_model_reason([]) == ""
    reason = kickback_background_bypass.keep_model_reason([(holder_a, {"id": "RLG-333"})])
    assert "RLG-333" in reason and "kick-back bypass" in reason, reason


def test_real_pane_activity_gate_and_real_proc_child() -> None:
    """Real `PaneActivityGate` sampling real `/proc` with a live leased child process of ticket A."""
    target = notify_listener.ROLE_TO_TARGET["main"]
    # Gate below uses child_work_sample_delay_seconds=0.3 (half the 0.6 s default),
    # still requiring > DEFAULT_CHILD_WORK_CPU_TICKS (2) ticks (>= 30 ms at 100 Hz,
    # 10% of one core). Burn 10 ms CPU (process_time) and sleep 30 ms (~25% of a
    # core, ~7-8 ticks per 0.3 s window, >= 2x margin).
    child = subprocess.Popen(
        [sys.executable, "-c",
         "import time; end=time.time()+30\n"
         "while time.time()<end:\n"
         "  t=time.process_time()\n"
         "  while time.process_time()-t<0.01: sum(range(200))\n"
         "  time.sleep(0.03)"],
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        time.sleep(0.2)
        with tempfile.TemporaryDirectory() as tmp:
            store = PaneHookStateStore(Path(tmp))
            pane_pid = os.getpid()
            gate = PaneActivityGate(
                state_store=store,
                cursor_position_runner=constant_cursor_runner(),
                capture_pane_runner=targeted_capture_runner(target, QUIET_PANE),
                pane_pid_runner=lambda *a, **k: subprocess.CompletedProcess([], 0, stdout=f"{pane_pid}\n"),
                child_work_sample_delay_seconds=0.3,
                director_startup_hold_seconds=0.0,
            )
            # Mark busy then idle AFTER child started so child is a prior-turn child of our pane.
            store.write(target, "busy", source="claude.UserPromptSubmit", now=time.time() - 5.0)
            gate.is_busy(target)
            store.write(target, "idle", source="claude.Stop", now=time.time())

            # Sample once so we can get the exact Holder key recorded from real /proc.
            assert gate.pre_send_busy(target) is True, f"live child must hold raw gate: {gate.last_trace(target)}"
            holders = gate.child_holders(target)
            child_holder = next((h for h in holders if h.pid == child.pid or h.session == child.pid), None)
            assert child_holder is not None, f"expected live child pid {child.pid} in holders {holders}"

            conn = FakeBoardConn(
                tickets={
                    "SYRD-9001": {"state": "in_progress", "assignee": "main", "previous_state": "analysis"},
                    "SYRD-9002": {"state": "in_progress", "assignee": "main", "previous_state": "audit"},
                },
                serial_focus={"main": "SYRD-9002"},
                leases=[{
                    "child": h.key, "ticket_id": "SYRD-9001", "role": "main",
                    "pid": h.pid, "start_ticks": 0, "evidence": {"sessions": [h.session]}, "ended_at": None,
                } for h in holders],
                queue_rows=[_queue_row(2001, "SYRD-9002", target_role="main", old_state="audit")],
            )
            sent: list[tuple[str, str]] = []
            listener = TicketBoardNotifyListener(
                conninfo="dbname=test",
                sender=lambda t, m: sent.append((t, m)),
                activity_gate=gate.is_working,
                connector=lambda *a, **k: conn,
                poll_seconds=0,
                pre_send_recheck_delay_seconds=0,
                prior_turn_hold_max_seconds=900.0,
                submission_confirm_seconds=0.0,
            )
            listener.role_targets = {"main": target}
            listener.workflow = WORKFLOW
            listener.eligibility.drop_if_stale = lambda *a, **k: False  # type: ignore[method-assign]
            t0 = time.monotonic()
            listener.listen_once(max_notifications=1)
            elapsed = time.monotonic() - t0
            assert len(sent) == 1, f"real gate + real listener must deliver kick-back: {sent}"
            assert elapsed < 10.0, f"delivery took too long: {elapsed:.2f}s"
            assert "SYRD-9001" in sent[0][1] and f"pid {child_holder.pid}" in sent[0][1]
            # Confirm A's real child process is STILL running (nothing was stopped).
            assert child.poll() is None, "A's background child must still be running after kick-back delivery"
    finally:
        try:
            os.killpg(child.pid, signal.SIGTERM)
        except OSError:
            pass
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except OSError:
                pass


def main() -> int:
    real_exists = notify_listener.tmux_target_exists
    notify_listener.tmux_target_exists = lambda _target: True  # type: ignore[assignment]
    try:
        run_module_tests(globals())
    finally:
        notify_listener.tmux_target_exists = real_exists  # type: ignore[assignment]
    print("kickback_background_bypass_test: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
