#!/usr/bin/env python3
"""SYRD-1020: reviewer flag scope (`review_scope`) in shared review stages.

Exercises both Python (`workflow_config.validate` / `role_kinds`) and Postgres
(`validate_declared_workflow`, `enforce_declared_ticket_update`,
`balance_review_stage_skipping`, `review_return_fall_back`) end-to-end with the
real HTTP server and notify listener:
* Python/SQL validation parity for valid and malformed `review_scope` declarations;
* default `exclusive: true`: code reviews land on and balance only among unscoped
  auditors (`audit`, `audit-2`) and NEVER go to idle `audit-visual`; flagged visual
  reviews land directly on `audit-visual` and NEVER balance to idle `audit`/`audit-2`;
* Director placement (`reassign`) always wins in either direction and stays pinned
  against balancing;
* review-return fallback never leaks an exclusively-scoped visual rework onto an
  excluded unscoped auditor when no other scoped owner exists, and DOES fall back
  within the visual pool when a second scoped owner exists;
* configurable `exclusive: false`: visual reviews still land on `audit-visual`
  first, overflow balances to idle unscoped auditors, and `audit-visual` still
  refuses unflagged code reviews.
"""

from __future__ import annotations

import copy
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

from tmux_bus_isolation import isolate_tmux_bus  # noqa: E402

isolate_tmux_bus()
os.environ.pop("TICKET_BOARD_PROJECT", None)

import psycopg  # noqa: E402

import codex_capacity_retry_test as c594  # noqa: E402
import provider_quota_hold_test as rigs  # noqa: E402
import ticket_board_write_api_test as fixture  # noqa: E402
from assigned_implementation_queue_test import build_board, workflow  # noqa: E402
from scripts.ticket_board import notify_listener as nl  # noqa: E402
from scripts.ticket_board import role_kinds, workflow_config  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402
import fixture_processes  # noqa: E402

FLAG = "visual_review"
CHECKS = 0


def check(condition: object, detail: object) -> None:
    global CHECKS
    assert condition, detail
    CHECKS += 1


def make_rlg_workflow(
    *,
    exclusive: bool | None = None,
    second_visual: bool = False,
    project: str = "pgu",
) -> dict:
    doc = workflow(ROOT)
    doc["project"] = project
    doc["flags"][FLAG] = {"kind": "gate", "default": False}
    audit = next(r for r in doc["roles"] if r["name"] == "audit")
    scope: dict = {"flag": FLAG}
    if exclusive is not None:
        scope["exclusive"] = exclusive
    doc["roles"].append({
        **audit, "name": "audit-2", "label": "Audit 2", "target": f"{project}-audit-2:0.0",
        "slot": None, "ephemeral": True, "template_role": "audit",
    })
    doc["roles"].append({
        **audit, "name": "audit-visual", "label": "Visual Audit", "runtime": "agy",
        "target": f"{project}-audit-visual:0.0", "slot": None, "ephemeral": True,
        "template_role": "audit", "review_scope": scope,
    })
    owners = ["audit", "audit-2", "audit-visual"]
    if second_visual:
        doc["roles"].append({
            **audit, "name": "audit-visual-2", "label": "Visual Audit 2", "runtime": "agy",
            "target": f"{project}-audit-visual-2:0.0", "slot": None, "ephemeral": True,
            "template_role": "audit", "review_scope": copy.deepcopy(scope),
        })
        owners.append("audit-visual-2")
    for r in doc["roles"]:
        if r["name"] == "perf":
            r["active"] = True
            r["runtime"] = "claude"
            r["target"] = f"{project}-perf:0.0"
    for stage in doc["stages"]:
        if stage["name"] == "in_progress" and "perf" not in stage["owners"]:
            stage["owners"].append("perf")
        if stage["name"] == "audit":
            stage["owners"] = owners
    for tr in doc["transitions"]:
        if tr["from"] == "in_progress" and "main" in tr["actors"] and "perf" not in tr["actors"]:
            tr["actors"].append("perf")
        if tr["from"] == "audit" and "audit" in tr["actors"]:
            for extra_role in owners[1:]:
                if extra_role not in tr["actors"]:
                    tr["actors"].append(extra_role)
    return doc


def run_validation_parity_checks(app, admin: str) -> None:
    # Helper checks
    check(role_kinds.review_scope({"review_scope": {"flag": FLAG}}) == (FLAG, True), "default exclusive=True")
    check(role_kinds.review_scope({"review_scope": {"flag": FLAG, "exclusive": False}}) == (FLAG, False), "exclusive=False")
    check(role_kinds.review_scope({}) is None, "absent review_scope -> None")

    # Valid documents pass both Python and Postgres dry-run
    for label, doc in (
        ("default exclusive", make_rlg_workflow(exclusive=None)),
        ("explicit exclusive=true", make_rlg_workflow(exclusive=True)),
        ("explicit exclusive=false", make_rlg_workflow(exclusive=False)),
        ("two scoped visual reviewers", make_rlg_workflow(second_visual=True)),
    ):
        workflow_config.validate(copy.deepcopy(doc))
        res = app.apply_workflow(doc, expected_revision=0, dry_run=True, caller_role="director")
        check(res.get("dry_run") is True, f"valid doc ({label}) passes Postgres dry_run: {res}")

    # Invalid documents refused by BOTH Python and Postgres
    def bad_doc(mutate):
        d = make_rlg_workflow()
        by_name = {r["name"]: r for r in d["roles"]}
        mutate(d, by_name)
        return d

    def deactivate_unscoped(d, r, *, remove_from_stage: bool) -> None:
        r["audit"].update(active=False, slot=None)
        r["audit-2"].update(active=False, ephemeral=False)
        r["audit-2"].pop("template_role", None)
        r["audit-visual"].update(ephemeral=False)
        r["audit-visual"].pop("template_role", None)
        if remove_from_stage:
            for st in d["stages"]:
                if st["name"] == "audit":
                    st["owners"] = ["audit-visual"]
            for tr in d["transitions"]:
                if tr["from"] == "audit":
                    tr["actors"] = [a for a in tr["actors"] if a not in ("audit", "audit-2")]

    invalid_cases = {
        "undeclared flag": lambda d, r: r["audit-visual"].update(review_scope={"flag": "no_such_flag"}),
        "signoff flag": lambda d, r: r["audit-visual"].update(review_scope={"flag": "audit_signoff"}),
        "extra key": lambda d, r: r["audit-visual"].update(review_scope={"flag": FLAG, "only": True}),
        "missing flag key": lambda d, r: r["audit-visual"].update(review_scope={"exclusive": True}),
        "non-boolean exclusive": lambda d, r: r["audit-visual"].update(review_scope={"flag": FLAG, "exclusive": "yes"}),
        "string scope": lambda d, r: r["audit-visual"].update(review_scope=FLAG),
        "null scope": lambda d, r: r["audit-visual"].update(review_scope=None),
        "on implementer": lambda d, r: r["main"].update(review_scope={"flag": FLAG}),
        "on director": lambda d, r: r["director"].update(review_scope={"flag": FLAG}),
        "reviewer owning no review stage": lambda d, r: (
            d["roles"].append({**r["audit-visual"], "name": "audit-orphan", "target": "pgu-audit-orphan:0.0"})
        ),
        "all owners scoped (no unscoped owner left)": lambda d, r: (
            r["audit"].update(review_scope={"flag": FLAG}),
            r["audit-2"].update(review_scope={"flag": FLAG}),
        ),
        "only unscoped owners inactive": lambda d, r: deactivate_unscoped(d, r, remove_from_stage=False),
        "only active scoped owner (unscoped deactivated)": lambda d, r: deactivate_unscoped(d, r, remove_from_stage=True),
    }
    for label, mutate in invalid_cases.items():
        candidate = bad_doc(mutate)
        py_failed = False
        try:
            workflow_config.validate(copy.deepcopy(candidate))
        except Exception:  # noqa: BLE001
            py_failed = True
        sql_failed = False
        try:
            with psycopg.connect(admin, autocommit=True) as conn:
                conn.execute("SELECT ticket_board.validate_declared_workflow(%s::jsonb)", (json.dumps(candidate),))
        except Exception:  # noqa: BLE001
            sql_failed = True
        check(py_failed and sql_failed,
              f"invalid review_scope ({label}) refused by both Python ({py_failed}) and SQL ({sql_failed})")


def run_end_to_end_checks() -> None:
    with temporary_cluster(prefix="syrd1020-", shutdown="immediate") as cluster, \
            tempfile.TemporaryDirectory(prefix="syrd1020.") as tmp:
        admin = build_board(fixture, cluster, ROOT, "board")
        service_url = fixture.conninfo(cluster.socket_dir, cluster.port, "board", fixture.SERVICE_ROLE)
        app = fixture.TicketBoardApp(
            cluster.root / "frames", cluster.root / "assets",
            project="pgu", ticket_prefix="PGU", database_url=service_url,
        )
        run_validation_parity_checks(app, admin)

        server = fixture.TicketBoardServer(("127.0.0.1", 0), app, director_notifier=fixture.QuietNotifier())
        fixture.TEST_WRITE_TOKEN = server.write_token
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_port}"
        listener_url = fixture.conninfo(cluster.socket_dir, cluster.port, "board", "ticket_board_listener")
        providers: dict[str, object] = {}
        try:
            def sql(statement: str) -> str:
                return fixture.psql(admin, statement).strip()

            def act(ticket: str, op: str, who: str, **body):
                return fixture.post_json(base, f"/api/tickets/{ticket}/actions/{op}", body, caller=who)

            def ticket_state(ticket: str) -> str:
                return sql(f"SELECT state || '/' || assignee FROM ticket_board.tickets WHERE id = '{ticket}';")

            def set_flag(ticket: str, val: bool) -> None:
                act(ticket, "set_workflow_flags", "director", **{FLAG: val})

            doc = make_rlg_workflow(exclusive=None, second_visual=False)
            rev = app.apply_workflow(doc, expected_revision=0, dry_run=False, caller_role="director")["revision"]

            roles = ("director", "main", "app", "ops", "perf", "audit", "audit-2", "audit-visual", "audit-visual-2", "inspector")
            runtimes = {r: ("agy" if "visual" in r else ("codex" if r == "main" else "claude")) for r in roles}
            targets = {r: f"pgu-{r}:0.0" for r in roles}
            store = nl.PaneHookStateStore(Path(tmp) / "state")
            shown = c594.screens()
            panes: dict[str, c594.Pane] = {}

            from scripts.ticket_board.pull_pickup import why_not_eligible

            def set_idle(role: str, is_idle: bool, *, initial: bool = False) -> None:
                target = targets[role]
                rt = "gemini" if runtimes[role] == "agy" else runtimes[role]
                if is_idle:
                    if initial:
                        store.write(target, "idle", source=f"{rt}.Stop", now=time.time() - 600)
                    else:
                        store.write(target, "idle", source=f"{rt}.Stop")
                else:
                    store.write(target, "busy", source=f"{rt}.UserPromptSubmit")

            def register_role(role: str, runtime: str | None = None) -> None:
                rt = runtime or runtimes[role]
                runtimes[role] = rt
                p = rigs.Provider(Path(tmp))
                providers[role] = p
                panes[targets[role]] = c594.Pane(shown["director"], p.pid, p.started - 10)
                gen = int(sql(f"SELECT coalesce((SELECT generation FROM ticket_board.role_runtime_assignments "
                              f"WHERE role = '{role}'), 0);"))
                sql(f"SELECT ticket_board.register_role_runtime('{role}', '{rt}', '{targets[role]}', '/tmp', '/tmp', "
                    f"{p.pid}, {p.ticks}, {os.getuid()}, {gen});")
                set_idle(role, True, initial=(gen == 0))

            for r in roles:
                if r != "audit-visual-2":
                    register_role(r)

            tmux, table = c594.fake_tmux(panes)
            gate = nl.PaneActivityGate(
                state_store=store, cursor_position_runner=tmux, capture_pane_runner=tmux,
                pane_pid_runner=tmux, process_table_reader=table, sleeper=lambda _s: None,
                director_startup_hold_seconds=0, role_runtimes=runtimes,
            )
            sends: list[tuple[str, str]] = []
            reviewing = {"audit", "audit-2", "audit-visual", "audit-visual-2"}

            def sender(target: str, message: str) -> dict:
                role = next(r for r, t in targets.items() if t == target)
                sends.append((role, message))
                rt = "gemini" if runtimes[role] == "agy" else runtimes[role]
                store.write(target, "busy", source=f"{rt}.UserPromptSubmit")
                if role not in reviewing or message.startswith("/"):
                    store.write(target, "idle", source=f"{rt}.Stop")
                return {}

            nl.TicketBoardNotifyListener._wait_for_notification = lambda _self, _conn: False

            def one_pass(count: int = 3) -> None:
                for _ in range(count):
                    listener = nl.TicketBoardNotifyListener(
                        conninfo=listener_url, project="pgu", sender=sender, activity_gate=gate.is_working,
                        target_exists=lambda _t: True, poll_seconds=0, submission_confirm_seconds=0.2,
                        submission_poll_seconds=0.05,
                    )
                    listener.delivery_submitter = lambda _t: None
                    listener.unresolved_turn_grace_seconds = 3600
                    listener.listen_once(max_notifications=50)
                    time.sleep(0.15)

            def submit_to_audit(tid: str, author: str, *, visual: bool = False) -> None:
                fixture.seed_postgres_ticket(admin, tid, title=tid, state="analysis", assignee="director",
                                             commit_exempt=True)
                if visual:
                    set_flag(tid, True)
                act(tid, "route", "director", state="in_progress", assignee=author)
                act(tid, "submit_to_audit", author)

            # === PART 1: Default exclusive=true (rlg use case) ===
            # T1 (code): lands on audit (busy after delivery)
            submit_to_audit("PGU-101", "main", visual=False)
            check(ticket_state("PGU-101") == "audit/audit", f"code T1 lands on audit: {ticket_state('PGU-101')}")
            one_pass()
            check(ticket_state("PGU-101") == "audit/audit", "T1 delivered to audit (now busy)")

            # T2 (code): waits behind audit -> balances to idle audit-2 (unscoped)
            submit_to_audit("PGU-102", "app", visual=False)
            check(ticket_state("PGU-102") == "audit/audit", "code T2 initially queues on audit")
            one_pass()
            check(ticket_state("PGU-102") == "audit/audit-2",
                  f"code T2 balances to idle unscoped audit-2: {ticket_state('PGU-102')}")

            # T3 (code): BOTH audit and audit-2 are busy; audit-visual is LIVE AND IDLE -> T3 MUST NOT go to audit-visual!
            check(why_not_eligible(gate, "audit-visual") == "",
                  f"audit-visual must be eligible before negative check: {why_not_eligible(gate, 'audit-visual')}")
            submit_to_audit("PGU-103", "ops", visual=False)
            one_pass()
            one_pass()
            check(ticket_state("PGU-103") == "audit/audit",
                  f"code T3 stays behind audit, NEVER balanced to idle audit-visual: {ticket_state('PGU-103')}")

            # V1 (visual_review=true): lands DIRECTLY on audit-visual (not audit!)
            submit_to_audit("PGU-201", "perf", visual=True)
            check(ticket_state("PGU-201") == "audit/audit-visual",
                  f"visual V1 lands directly on audit-visual: {ticket_state('PGU-201')}")
            one_pass()
            check(ticket_state("PGU-201") == "audit/audit-visual", "V1 delivered to audit-visual (now busy)")

            # Free audit and audit-2; submit V2 (visual_review=true) while audit-visual is busy
            # With exclusive=true, idle audit and audit-2 MUST NOT take V2!
            act("PGU-101", "defer", "director")
            act("PGU-102", "defer", "director")
            set_idle("audit", True)
            set_idle("audit-2", True)
            check(why_not_eligible(gate, "audit") == "" and why_not_eligible(gate, "audit-2") == "",
                  f"audit/audit-2 must be eligible before exclusive negative check: "
                  f"{why_not_eligible(gate, 'audit')!r}, {why_not_eligible(gate, 'audit-2')!r}")
            submit_to_audit("PGU-202", "app", visual=True)
            check(ticket_state("PGU-202") == "audit/audit-visual",
                  f"visual V2 queues on audit-visual: {ticket_state('PGU-202')}")
            one_pass()
            one_pass()
            check(ticket_state("PGU-202") == "audit/audit-visual",
                  f"exclusive=true: idle audit/audit-2 NEVER take waiting visual V2: {ticket_state('PGU-202')}")

            # === PART 2: Director placement ALWAYS wins ===
            # Place visual V2 on audit (even though audit is unscoped & audit-visual exclusive)
            act("PGU-202", "reassign", "director", assignee="audit", reason="Director override to audit")
            check(ticket_state("PGU-202") == "audit/audit", "Director can place visual V2 on audit")
            # Even after audit-visual finishes V1 and becomes idle, V2 stays with audit (Director placement)
            act("PGU-201", "audit_kick_back", "audit-visual", reason="Fix rig weights")
            set_idle("audit-visual", True)
            one_pass()
            check(ticket_state("PGU-202") == "audit/audit",
                  f"Director-placed V2 stays on audit even with idle audit-visual: {ticket_state('PGU-202')}")

            # Place unflagged code T3 on audit-visual
            act("PGU-103", "reassign", "director", assignee="audit-visual", reason="Director override to visual")
            one_pass()
            check(ticket_state("PGU-103") == "audit/audit-visual",
                  f"Director-placed code T3 stays on audit-visual even with idle audit-2: {ticket_state('PGU-103')}")
            act("PGU-103", "defer", "director")
            act("PGU-202", "defer", "director")
            set_idle("audit", True)
            set_idle("audit-2", True)
            set_idle("audit-visual", True)

            # === PART 3: Review return & fallback never leaks sole exclusive visual rework to Claude ===
            # V1 was kicked back by audit-visual (now in in_progress/perf). Stop audit-visual's process, resubmit V1!
            providers.pop("audit-visual").stop()
            act("PGU-201", "submit_to_audit_without_commit", "perf", reason="Rig weights fixed")
            check(ticket_state("PGU-201") == "audit/audit-visual",
                  f"resubmitted V1 returns to audit-visual: {ticket_state('PGU-201')}")
            one_pass()
            check(ticket_state("PGU-201") == "audit/audit-visual",
                  f"sole exclusive audit-visual down: review_return_fall_back does NOT leak V1 to audit: {ticket_state('PGU-201')}")
            check(sql("SELECT role FROM ticket_board.review_returns WHERE ticket_id = 'PGU-201' AND stage = 'audit';")
                  == "audit-visual",
                  "sole exclusive audit-visual down: review_returns row is preserved (not falsely cleared)")
            check(not any("Review return in audit:" in c["text"] for c in app.get_ticket("PGU-201")["comments"]),
                  "sole exclusive audit-visual down: no bogus fallback comment posted")
            # Bring audit-visual back, finish V1
            register_role("audit-visual", runtime="agy")
            act("PGU-201", "defer", "director")
            one_pass()

            # === PART 3b: Return-to-sender respects review_scope when gate flag changes between rounds ===
            set_idle("audit", True)
            set_idle("audit-2", True)
            set_idle("audit-visual", True)

            # Case A: visual ticket kicked back by audit-visual, Director clears visual_review, resubmission MUST
            # NOT go back to audit-visual; it falls back to audit (first owner) and clears review_returns.
            submit_to_audit("PGU-501", "main", visual=True)
            check(ticket_state("PGU-501") == "audit/audit-visual", "Case A: PGU-501 lands on audit-visual")
            act("PGU-501", "audit_kick_back", "audit-visual", reason="Mostly code, clear visual_review")
            set_flag("PGU-501", False)
            act("PGU-501", "submit_to_audit_without_commit", "main", reason="Reworked as code")
            check(ticket_state("PGU-501") == "audit/audit",
                  f"Case A: unflagged rework lands on audit, never audit-visual: {ticket_state('PGU-501')}")
            check(sql("SELECT count(*) FROM ticket_board.review_returns WHERE ticket_id = 'PGU-501' AND stage = 'audit';")
                  == "0", "Case A: review_returns cleared after scope fallback")
            case_a_notes = [c["text"] for c in app.get_ticket("PGU-501")["comments"]
                            if "Review return in audit:" in c["text"]]
            check(any("its review scope no longer admits this ticket" in t
                      and "so it lands with audit, the first owner, and may be balanced." in t for t in case_a_notes),
                  f"Case A: fallback comment names scope reason and first owner: {case_a_notes}")
            act("PGU-501", "defer", "director")

            # Case B: unflagged ticket kicked back by audit, Director sets visual_review (exclusive=true),
            # resubmission MUST go to audit-visual, clear review_returns, and NOT call audit-visual "the first owner".
            submit_to_audit("PGU-502", "app", visual=False)
            check(ticket_state("PGU-502") == "audit/audit", "Case B: PGU-502 lands on audit")
            act("PGU-502", "audit_kick_back", "audit", reason="Needs visual render review")
            set_flag("PGU-502", True)
            act("PGU-502", "submit_to_audit_without_commit", "app", reason="Added renders")
            check(ticket_state("PGU-502") == "audit/audit-visual",
                  f"Case B: exclusively-flagged rework lands on audit-visual, not audit: {ticket_state('PGU-502')}")
            check(sql("SELECT count(*) FROM ticket_board.review_returns WHERE ticket_id = 'PGU-502' AND stage = 'audit';")
                  == "0", "Case B: review_returns cleared after scope fallback")
            case_b_notes = [c["text"] for c in app.get_ticket("PGU-502")["comments"]
                            if "Review return in audit:" in c["text"]]
            check(any("its review scope no longer admits this ticket" in t
                      and "so it lands with audit-visual, and may be balanced." in t
                      and "the first owner" not in t for t in case_b_notes),
                  f"Case B: fallback comment names audit-visual without calling it the first owner: {case_b_notes}")
            act("PGU-502", "defer", "director")
            one_pass()

            # Case C: visual rework returns to busy audit-visual (unhanded), THEN Director clears visual_review ->
            # review_return_fall_back moves it to audit (unscoped) instead of letting audit-visual review code.
            set_idle("audit", True)
            set_idle("audit-2", True)
            set_idle("audit-visual", True)
            submit_to_audit("PGU-503", "main", visual=True)
            act("PGU-503", "audit_kick_back", "audit-visual", reason="Fix logic")
            set_idle("audit-visual", False)  # busy so returned PGU-503 waits unhanded
            act("PGU-503", "submit_to_audit_without_commit", "main", reason="Logic fixed")
            check(ticket_state("PGU-503") == "audit/audit-visual", "Case C: rework lands back with busy audit-visual")
            set_flag("PGU-503", False)
            one_pass()
            check(ticket_state("PGU-503") == "audit/audit",
                  f"Case C: flag cleared while waiting -> review_return_fall_back moves PGU-503 to audit: "
                  f"{ticket_state('PGU-503')}")
            check(sql("SELECT count(*) FROM ticket_board.review_returns WHERE ticket_id = 'PGU-503' AND stage = 'audit';")
                  == "0", "Case C: review_returns cleared by review_return_fall_back")
            case_c_notes = [c["text"] for c in app.get_ticket("PGU-503")["comments"]
                            if "Review return in audit:" in c["text"]]
            check(any("its review scope no longer admits this ticket" in t for t in case_c_notes),
                  f"Case C: fallback comment names scope reason: {case_c_notes}")
            act("PGU-503", "defer", "director")
            set_idle("audit", True)
            set_idle("audit-2", True)
            set_idle("audit-visual", True)

            # Case D: code rework returns to busy audit (unhanded), THEN Director sets visual_review (exclusive) ->
            # review_return_fall_back moves it to audit-visual.
            submit_to_audit("PGU-504", "app", visual=False)
            act("PGU-504", "audit_kick_back", "audit", reason="Need visual pass")
            set_idle("audit", False)  # busy so returned PGU-504 waits unhanded
            act("PGU-504", "submit_to_audit_without_commit", "app", reason="Added renders")
            check(ticket_state("PGU-504") == "audit/audit", "Case D: rework lands back with busy audit")
            set_flag("PGU-504", True)
            one_pass()
            check(ticket_state("PGU-504") == "audit/audit-visual",
                  f"Case D: flag set while waiting -> review_return_fall_back moves PGU-504 to audit-visual: "
                  f"{ticket_state('PGU-504')}")
            check(sql("SELECT count(*) FROM ticket_board.review_returns WHERE ticket_id = 'PGU-504' AND stage = 'audit';")
                  == "0", "Case D: review_returns cleared by review_return_fall_back")
            case_d_notes = [c["text"] for c in app.get_ticket("PGU-504")["comments"]
                            if "Review return in audit:" in c["text"]]
            check(any("its review scope no longer admits this ticket" in t
                      and "so it lands with audit-visual and may be balanced." in t
                      and "the first owner" not in t for t in case_d_notes),
                  f"Case D: fallback comment names audit-visual without calling it the first owner: {case_d_notes}")
            act("PGU-504", "defer", "director")
            one_pass()

            # === PART 4: Configurable exclusive=false ===
            doc_non_excl = make_rlg_workflow(exclusive=False, second_visual=False)
            rev = app.apply_workflow(doc_non_excl, expected_revision=rev, dry_run=False, caller_role="director")["revision"]
            set_idle("audit", True)
            set_idle("audit-2", True)
            set_idle("audit-visual", True)

            # V3 (visual) STILL lands on audit-visual first (preferred over unscoped audit)
            submit_to_audit("PGU-301", "main", visual=True)
            check(ticket_state("PGU-301") == "audit/audit-visual",
                  f"exclusive=false: visual V3 still lands on audit-visual first: {ticket_state('PGU-301')}")
            one_pass()

            # V4 (visual) submitted while audit-visual is busy -> balances to idle unscoped audit!
            submit_to_audit("PGU-302", "app", visual=True)
            check(ticket_state("PGU-302") == "audit/audit-visual", "V4 queues behind busy audit-visual")
            one_pass()
            check(ticket_state("PGU-302") in ("audit/audit", "audit/audit-2"),
                  f"exclusive=false: waiting visual V4 balances to idle unscoped auditor: {ticket_state('PGU-302')}")

            # Code ticket C4 while audit-visual is idle (after finishing V3) -> audit-visual STILL never takes C4!
            act("PGU-301", "defer", "director")
            set_idle("audit-visual", True)
            check(why_not_eligible(gate, "audit-visual") == "",
                  f"audit-visual must be eligible before C4 negative check: "
                  f"{why_not_eligible(gate, 'audit-visual')} trace={gate.last_trace(targets['audit-visual'])}")
            submit_to_audit("PGU-303", "ops", visual=False)  # lands on audit (busy with V4) -> goes to audit-2
            one_pass()
            submit_to_audit("PGU-304", "perf", visual=False)  # waits behind audit/audit-2 while audit-visual is idle
            one_pass()
            check(ticket_state("PGU-304") != "audit/audit-visual",
                  f"exclusive=false: idle audit-visual STILL never takes unflagged code C4: {ticket_state('PGU-304')}")
            for tid in ("PGU-302", "PGU-303", "PGU-304"):
                act(tid, "defer", "director")
            one_pass()

            # === PART 5: Two exclusive scoped visual reviewers balance & fall back within their own pool ===
            doc_two_vis = make_rlg_workflow(exclusive=True, second_visual=True)
            app.apply_workflow(doc_two_vis, expected_revision=rev, dry_run=False, caller_role="director")
            register_role("audit-visual-2")
            set_idle("audit", True)
            set_idle("audit-2", True)
            set_idle("audit-visual", True)
            set_idle("audit-visual-2", True)

            submit_to_audit("PGU-401", "main", visual=True)
            check(ticket_state("PGU-401") == "audit/audit-visual", "V5 lands on first visual reviewer")
            one_pass()
            submit_to_audit("PGU-402", "app", visual=True)
            one_pass()
            check(ticket_state("PGU-402") == "audit/audit-visual-2",
                  f"V6 balances from busy audit-visual to idle audit-visual-2 (not audit): {ticket_state('PGU-402')}")

            # Kick back V6 from audit-visual-2, stop audit-visual-2, resubmit -> falls back to audit-visual (NOT audit!)
            act("PGU-401", "defer", "director")
            set_idle("audit-visual", True)
            act("PGU-402", "audit_kick_back", "audit-visual-2", reason="Check shader")
            providers.pop("audit-visual-2").stop()
            act("PGU-402", "submit_to_audit_without_commit", "app", reason="Shader fixed")
            check(ticket_state("PGU-402") == "audit/audit-visual-2", "V6 returns to audit-visual-2 first")
            one_pass()
            check(ticket_state("PGU-402") == "audit/audit-visual",
                  f"audit-visual-2 down: V6 falls back to audit-visual, never unscoped audit: {ticket_state('PGU-402')}")
            act("PGU-402", "defer", "director")
        finally:
            server.shutdown()
            server.server_close()
            for proc in providers.values():
                try:
                    proc.stop()
                except Exception:  # noqa: BLE001
                    pass


def main() -> int:
    run_end_to_end_checks()
    print(f"review_scope_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(fixture_processes.owned_main(main))  # SYRD-1270: nothing it starts outlives it
