#!/usr/bin/env python3
"""Configured workflow against real PostgreSQL and authenticated HTTP boundaries."""

import copy
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import subprocess

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

# Every pane this suite opens would otherwise ask the live tenant's systemd
# user manager for a transient scope, however private its tmux socket is
# (SYRD-55).
from tmux_bus_isolation import isolate_tmux_bus

isolate_tmux_bus()
import ticket_board_write_api_test as t
from scripts.ticket_board.workflow_config import validate

from temporary_cluster import temporary_cluster  # noqa: E402
import fixture_processes  # noqa: E402


def refused_sql(conn, sql):
    """Run SQL that must fail, and give back what the database said.

    Written here rather than reusing a helper that asserts success: the whole
    point of these cases is the refusal (SYRD-83).
    """
    proc = subprocess.run(
        ["psql", "-v", "ON_ERROR_STOP=1", "-X", "-q", "-d", conn, "-c", sql],
        capture_output=True,
        text=True,
    )
    assert proc.returncode != 0, proc.stdout
    return proc.stderr


def rejected(fn, reason=""):
    try:
        fn()
    except Exception as exc:
        if reason:
            assert reason in str(exc), str(exc)
        return
    raise AssertionError("expected rejection")


def main():
    with temporary_cluster(
        prefix="workflow-db-",
        shutdown="immediate",
    ) as cluster:
        root = cluster.root
        data = cluster.data_dir
        sock = cluster.socket_dir
        port = cluster.port
        db = "workflow_test"
        admin = t.conninfo(sock, port, db)
        try:
            t.run(["createdb", "-h", str(sock), "-p", str(port), "-U", "postgres", db])
            schema = t.SCHEMA_PATH.read_text()
            if "--upgrade" in sys.argv:
                # The pre-foundation schema is retained verbatim above the opt-in
                # section. Exercise installation twice, including RBAC parity.
                legacy = schema.split("-- Opt-in foundation.")[0] + "\nCOMMIT;"
                t.psql(admin, legacy)
                t.create_roles(admin)
                t.psql(admin, t.RBAC_PATH.read_text())
                migration = (
                    ROOT
                    / "scripts/ticket_board/migrations/pgu921_syrd11_declarative_workflow.sql"
                ).read_text()
                t.psql(admin, "BEGIN;\n" + migration + "\nCOMMIT;")
                t.psql(admin, "BEGIN;\n" + migration + "\nCOMMIT;")
                # The example document below is the current one, and a capability
                # it names has to exist in the validator before it will apply. An
                # upgrade runs every migration in order for exactly this reason;
                # this fixture stops at the ones the fixture's own document needs.
                reassign_migration = (
                    ROOT
                    / "scripts/ticket_board/migrations/pgu926_syrd77_director_reassign.sql"
                ).read_text()
                t.psql(admin, "BEGIN;\n" + reassign_migration + "\nCOMMIT;")
            else:
                t.psql(admin, schema)
                t.create_roles(admin)
            t.psql(admin, t.RBAC_PATH.read_text())
            for number, assignee, inspect, audit in [
                (1, "main", True, True),
                (2, "app", False, True),
                (3, "ops", False, False),
            ]:
                t.seed_postgres_ticket(
                    admin,
                    f"PGU-{number}",
                    title="Fixture",
                    state="in_progress",
                    assignee=assignee,
                    needs_inspection=inspect,
                    needs_audit=audit,
                    commit_exempt=True,
                )
            t.seed_postgres_ticket(
                admin, "PGU-4", title="Existing draft", state="draft"
            )
            app = t.TicketBoardApp(
                root / "frames",
                root / "assets",
                project="cerulean",
                ticket_prefix="PGU",
                database_url=t.conninfo(sock, port, db, t.SERVICE_ROLE),
            )
            cfg = validate(
                json.loads((ROOT / "examples/workflows/inspection.json").read_text())
            )
            assert app.workflow_configuration() is None
            server = t.TicketBoardServer(
                ("127.0.0.1", 0), app, director_notifier=t.QuietNotifier()
            )
            t.TEST_WRITE_TOKEN = server.write_token
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{server.server_port}"
            try:
                hostile = copy.deepcopy(cfg)
                next(r for r in hostile["roles"] if r["name"] == "inspector")[
                    "target"
                ] = "other-inspector:0.0"
                response = t.post_json(
                    base,
                    "/api/tickets/actions/configure_workflow",
                    {"document": hostile, "expected_revision": 0},
                    caller="director",
                    expect=400,
                )
                assert "selected project" in str(response), response
                assert app.workflow_configuration() is None
                response = t.post_json(
                    base,
                    "/api/tickets/actions/configure_workflow",
                    {"document": cfg, "expected_revision": 0},
                    caller="main",
                    expect=403,
                )
                assert "only director" in str(response)
            finally:
                server.shutdown()
                server.server_close()
                thread.join()
            rejected(
                lambda: app.apply_workflow(
                    cfg, expected_revision=0, dry_run=False, caller_role="main"
                ),
                "only director",
            )
            assert app.apply_workflow(
                cfg, expected_revision=0, dry_run=True, caller_role="director"
            )["dry_run"]
            assert app.workflow_configuration() is None
            rev = app.apply_workflow(
                cfg, expected_revision=0, dry_run=False, caller_role="director"
            )["revision"]
            assert app.get_ticket("PGU-4")["assignee"] == "director"
            with app._pg_connect() as unauthorized:
                app._pg_set_caller_role(unauthorized, "unknown_role")
                rejected(
                    lambda: unauthorized.execute(
                        "SELECT ticket_board.apply_declared_workflow(%s::jsonb,%s)",
                        (json.dumps(cfg), rev),
                    ),
                    "invalid configured caller role",
                )
                unauthorized.rollback()

            assert (
                app.apply_workflow(
                    cfg, expected_revision=rev, dry_run=False, caller_role="director"
                )["revision"]
                == rev
            )
            rejected(
                lambda: app.apply_workflow(
                    cfg, expected_revision=0, dry_run=False, caller_role="director"
                ),
                "revision changed",
            )

            def act(ticket, action, actor, **payload):
                return app.perform_workflow_action(
                    ticket, action, payload, caller_role=actor
                )

            rejected(
                lambda: act("PGU-1", "submit_to_audit", "inspector"), "cannot perform"
            )
            assert act("PGU-1", "submit_to_audit", "main")["state"] == "inspection"
            rejected(
                lambda: act("PGU-1", "inspector_sign_off", "main"), "cannot perform"
            )
            rejected(
                lambda: act("PGU-1", "audit_sign_off", "inspector"),
                "unknown or ambiguous",
            )
            assert (
                act(
                    "PGU-1", "inspector_kick_back", "inspector", text="Fixture finding"
                )["assignee"]
                == "main"
            )
            assert (
                act(
                    "PGU-1",
                    "submit_to_audit_without_commit",
                    "main",
                    text="Configuration-only correction",
                )["state"]
                == "inspection"
            )
            assert act("PGU-1", "inspector_sign_off", "inspector")["inspector_signoff"]
            assert app.get_ticket("PGU-1")["state"] == "audit"
            assert act("PGU-2", "submit_to_audit", "app")["state"] == "audit"
            assert act("PGU-3", "submit_to_audit", "ops")["state"] == "director_review"
            rejected(
                lambda: act("PGU-2", "audit_sign_off", "inspector"), "cannot perform"
            )
            assert act("PGU-1", "audit_sign_off", "audit")["state"] == "director_review"
            assert act("PGU-1", "mark_done", "director")["state"] == "done"
            assert (
                act("PGU-2", "audit_kick_back", "audit", text="Fixture correction")[
                    "assignee"
                ]
                == "app"
            )
            # A second reviewer/stage uses data application, in this same board process.
            second = copy.deepcopy(cfg)
            role = copy.deepcopy(
                next(r for r in second["roles"] if r["name"] == "inspector")
            )
            role.update(
                name="verifier",
                label="Verifier",
                target="cerulean-verifier:0.0",
                slot=None,
            )
            second["roles"].append(role)
            second["flags"].update(
                needs_verification={"kind": "gate", "default": True},
                verification_signoff={"kind": "signoff", "default": False},
            )
            stage = copy.deepcopy(
                next(s for s in second["stages"] if s["name"] == "inspection")
            )
            stage.update(
                name="verification",
                label="Verification",
                owners=["verifier"],
                gate="needs_verification",
                skip_to="audit",
                signoff="verification_signoff",
            )
            second["stages"].insert(5, stage)
            for tr in second["transitions"]:
                if tr["from"] == "inspection" and tr["to"] == "audit":
                    tr["to"] = "verification"
            approve = copy.deepcopy(
                next(
                    tr
                    for tr in second["transitions"]
                    if tr["action"] == "inspector_sign_off"
                )
            )
            approve.update(
                **{
                    "from": "verification",
                    "to": "audit",
                    "action": "verify_accept",
                    "label": "Accept verification",
                    "actors": ["verifier"],
                }
            )
            second["transitions"].append(approve)
            # A new stage needs a way out for the director, like every other
            # stage has. Without it the document is refused: work routed into
            # verification could be stranded there, and the control floor is
            # what says so rather than an operator discovering it later
            # (SYRD-82).
            escape = copy.deepcopy(
                next(
                    tr
                    for tr in second["transitions"]
                    if tr["from"] == "inspection" and "director" in tr["actors"]
                )
            )
            escape["from"] = "verification"
            second["transitions"].append(escape)
            app.apply_workflow(
                validate(second),
                expected_revision=rev,
                dry_run=False,
                caller_role="director",
            )
            assert "verifier" in app.workflow_roles()
            assert "verification" in [c["key"] for c in app.workflow_columns()]
            for index, role in enumerate(
                r for r in second["roles"] if r.get("runtime") and r.get("active")
            ):
                app.register_runtime_assignment(
                    role=role["name"], runtime=role["runtime"], target=role["target"],
                    worktree=str(root), session_dir=str(root / "sessions" / role["name"]),
                    process_pid=50000 + index, process_start_time=60000 + index,
                    process_uid=os.getuid(), expected_generation=0,
                )
            # These registrations name stand-in panes, not processes: the current view admits only live ones (SYRD-713).
            app.runtime_process_live = lambda pid, start_time: 50000 <= pid < 50100 and start_time == pid + 10000
            assert "verifier" in app.runtime_targets()
            assert t.psql(
                admin,
                "SELECT count(*) FROM ticket_board.role_runtime_assignment_history WHERE role='verifier'",
            ) == "1"
            # Existing implementation -> inspection -> second custom review.
            app.update_ticket(
                "PGU-2", {"needs_inspection": True}, caller_role="director"
            )
            assert (
                act(
                    "PGU-2",
                    "submit_to_audit_without_commit",
                    "app",
                    text="No-code correction",
                )["state"]
                == "inspection"
            )
            assert (
                act("PGU-2", "inspector_sign_off", "inspector")["state"]
                == "verification"
            )
            assert (
                t.psql(
                    admin,
                    "SELECT count(*) FROM ticket_board.ticket_notification_queue WHERE ticket_id='PGU-2' AND target_role='verifier' AND message LIKE '%Verification%'",
                )
                == "1"
            )
            from scripts.ticket_board.notify_listener import (
                TicketBoardNotifyListener,
                PaneActivityGate,
            )
            import scripts.ticket_board.notify_listener as notify_listener_module
            notify_listener_module.session_is_live = lambda _identity: True
            import psycopg

            sent = []
            gate = PaneActivityGate()
            pane_socket = root / "tmux.sock"
            subprocess.run(
                [
                    "tmux",
                    "-S",
                    str(pane_socket),
                    "new-session",
                    "-d",
                    "-s",
                    "cerulean-verifier",
                    "cat",
                ],
                check=True,
            )

            def receipt_sender(target, message):
                sent.append((target, message))
                if target == "cerulean-verifier:0.0":
                    subprocess.run(
                        [
                            "tmux",
                            "-S",
                            str(pane_socket),
                            "send-keys",
                            "-t",
                            target,
                            "-l",
                            message,
                        ],
                        check=True,
                    )
                    subprocess.run(
                        [
                            "tmux",
                            "-S",
                            str(pane_socket),
                            "send-keys",
                            "-t",
                            target,
                            "Enter",
                        ],
                        check=True,
                    )

            listener = TicketBoardNotifyListener(
                conninfo=t.conninfo(sock, port, db, "ticket_board_listener"),
                project="cerulean",
                sender=receipt_sender,
                activity_gate=gate.is_busy,
                target_exists=lambda target: True,
            )
            with psycopg.connect(listener.conninfo, autocommit=True) as conn:
                runtime_rows = conn.execute(
                    "SELECT role,actual_target,runtime,process_pid,process_start_time "
                    "FROM ticket_board.role_runtime_assignments WHERE role='verifier'"
                ).fetchall()
                assert runtime_rows, runtime_rows
                listener.refresh_workflow(conn)
                assert listener.role_targets["verifier"] == "cerulean-verifier:0.0"
                assert gate.role_runtimes["verifier"] == "claude"
                assert (
                    gate._expected_runtime_for_target("cerulean-verifier:0.0")
                    == "claude"
                )
                # No GUI/agent is impersonated: idle gate and target existence are explicit fixtures.
                listener.activity_gate = lambda target: False
                # And the recipient is the private `cat` pane: what it shows is
                # what it was given -- delivered needs that witness (SYRD-268).
                listener.submission_witness = lambda target, _since: any(
                    t == target and message in subprocess.check_output(
                        ["tmux", "-S", str(pane_socket), "capture-pane", "-p", "-t", target], text=True)
                    for t, message in sent
                ) if target == "cerulean-verifier:0.0" else any(t == target for t, _m in sent)
                assert listener.process_due_notifications(conn) > 0
                assert any(
                    target == "cerulean-verifier:0.0" and "Verification" in message
                    for target, message in sent
                ), sent
                receipt = subprocess.check_output(
                    [
                        "tmux",
                        "-S",
                        str(pane_socket),
                        "capture-pane",
                        "-p",
                        "-t",
                        "cerulean-verifier:0.0",
                    ],
                    text=True,
                )
                assert "PGU-2" in receipt and "Verification" in receipt, receipt
            subprocess.run(["tmux", "-S", str(pane_socket), "kill-server"], check=True)
            # A held approval through the actual served UI records a decision and
            # durable next-owner handoff while preserving the explicit hold.
            app.update_ticket(
                "PGU-2", {"manually_controlled": True}, caller_role="director"
            )
            server = t.TicketBoardServer(
                ("127.0.0.1", 0), app, director_notifier=t.QuietNotifier()
            )
            t.TEST_WRITE_TOKEN = server.write_token
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{server.server_port}"
            try:
                # Supported management CLI performs authenticated CAS application,
                # local projection and rollback against the same running board.
                local_config = root / "launcher.json"
                local_config.write_text(
                    json.dumps(
                        {
                            "project": "cerulean",
                            "layout": "layout.json",
                            "repository": str(root),
                            "desktop_access": {"mode": "headless"},
                            "roles": [],
                        }
                    )
                )
                desired = copy.deepcopy(second)
                desired["roles"][-1]["label"] = "Independent verifier"
                policy = root / "management.json"
                policy.write_text(json.dumps(desired))
                journal = root / "management-before.json"
                cli_env = {
                    k: v
                    for k, v in os.environ.items()
                    if not k.startswith(("TICKET_BOARD_", "PGU_"))
                }
                cli_env.update(
                    TICKET_BOARD_CALLER_ROLE="director",
                    TICKET_BOARD_WRITE_TOKEN=server.write_token,
                    PYTHONDONTWRITEBYTECODE="1",
                )
                command = [
                    sys.executable,
                    str(ROOT / "scripts/ticket-board-workflow"),
                    "apply",
                    "--board-url",
                    base,
                    "--config",
                    str(local_config),
                    "--document",
                    str(policy),
                    "--journal",
                    str(journal),
                ]
                before = app.workflow_document()["revision"]
                before_signature = app.store_signature()
                proc = subprocess.run(
                    command + ["--dry-run"], env=cli_env, text=True, capture_output=True
                )
                assert proc.returncode == 0, proc.stderr
                assert (
                    app.workflow_document()["revision"] == before
                    and not journal.exists()
                )
                proc = subprocess.run(
                    command, env=cli_env, text=True, capture_output=True
                )
                assert proc.returncode == 0, proc.stderr
                assert app.workflow_document()["revision"] > before
                assert app.store_signature() != before_signature
                proc = subprocess.run(
                    [
                        sys.executable,
                        str(ROOT / "scripts/ticket-board-workflow"),
                        "rollback",
                        "--board-url",
                        base,
                        "--config",
                        str(local_config),
                        "--journal",
                        str(journal),
                    ],
                    env=cli_env,
                    text=True,
                    capture_output=True,
                )
                assert proc.returncode == 0, proc.stderr
                assert app.workflow_configuration()["roles"][-1]["label"] == "Verifier"
                import ticket_board_tenant_identity_browser_test as browser_test

                with browser_test.load_playwright()() as playwright:
                    options = {"headless": True}
                    if Path("/opt/google/chrome/chrome").exists():
                        options["executable_path"] = "/opt/google/chrome/chrome"
                    browser = playwright.chromium.launch(**options)
                    try:
                        page = browser.new_page(
                            viewport={"width": 1500, "height": 1000}
                        )
                        page.goto(base)
                        # SYRD-598: the page acts as the User. The verifier's
                        # approval is the verifier's, through its own pane; the
                        # board UI neither offers it nor lends it.
                        with page.expect_response(lambda response: "/api/ui/delegations" in response.url) as described:
                            page.locator(
                                ".card", has=page.locator(".card-id", has_text="PGU-2")
                            ).click()
                        assert described.value.ok, described.value.status
                        offered = [op["operation"] for op in described.value.json()["operations"]]
                        assert "verify_accept" not in offered, offered
                        page.locator("[data-board-ui-actions='PGU-2']").wait_for()
                        assert page.get_by_role("button", name="Accept verification", exact=True).count() == 0
                        assert (
                            page.get_by_role(
                                "button",
                                name="Comment + Return to Implementation",
                                exact=True,
                            ).count()
                            == 0
                        )
                    finally:
                        browser.close()
                # The verifier's pane (this fixture stands in for its Unix socket).
                t.post_json(base, "/api/tickets/PGU-2/actions/verify_accept", {}, caller="verifier")
                assert app.get_ticket("PGU-2")["workflow_flags"]["verification_signoff"] is True
                held = app.get_ticket("PGU-2")
                assert (held["state"], held["assignee"], held["awaiting_role"]) == (
                    "verification",
                    "verifier",
                    "audit",
                ), held
                generation = t.psql(
                    admin,
                    "SELECT awaiting_since_at FROM ticket_board.ticket_notification_state WHERE ticket_id='PGU-2'",
                )
                t.post_json(
                    base,
                    "/api/tickets/PGU-2/actions/verify_accept",
                    {},
                    caller="verifier",
                )
                assert generation == t.psql(
                    admin,
                    "SELECT awaiting_since_at FROM ticket_board.ticket_notification_state WHERE ticket_id='PGU-2'",
                )
                assert (
                    t.psql(
                        admin,
                        "SELECT count(*) FROM ticket_board.ticket_notification_queue WHERE ticket_id='PGU-2' AND kind='awaiting_role'",
                    )
                    == "4"
                )
                app.clear_awaiting_role("PGU-2", caller_role="audit")
                t.post_json(
                    base,
                    "/api/tickets/PGU-2/actions/verify_accept",
                    {},
                    caller="verifier",
                )
                assert app.get_ticket("PGU-2")["awaiting_role"] == ""
                # Arbitrary reviewer can request a fresh durable handoff, retarget,
                # and resolve without falling through legacy role/stage allowlists.
                app.set_awaiting_role("PGU-2", "inspector", caller_role="verifier")
                app.set_awaiting_role("PGU-2", "director", caller_role="verifier")
                with psycopg.connect(listener.conninfo, autocommit=True) as conn:
                    listener.process_due_notifications(conn)
                assert any(
                    target == "cerulean-director:0.0" and "awaiting director" in message
                    for target, message in sent
                )
                app.clear_awaiting_role("PGU-2", caller_role="director")
                app.update_ticket(
                    "PGU-2", {"manually_controlled": False}, caller_role="director"
                )
                # SYRD-180: this used to ask the verifier to accept a SECOND time
                # after the hold came off, because the first acceptance had been
                # consumed into the flag and the transition it earned discarded.
                # The hold defers that transition now, so releasing it pays it --
                # and repeating a decision that has already been taken is no
                # longer a step this ticket has.
                assert app.get_ticket("PGU-2")["state"] == "audit", app.get_ticket("PGU-2")
                assert app.get_ticket("PGU-2")["assignee"] == "audit"
            finally:
                server.shutdown()
                server.server_close()
                thread.join()
            assert "workflow_actions" in app.snapshot()["tickets"][0]
            # A compacted tenant still has a legal serial queue: its holding
            # destination is `analysis`, not the parking stage.
            # `cancelled` is kept because the transitions into it are the
            # director's way out of `in_progress` and `audit`: a document that
            # dropped them would leave work only its implementer could move,
            # which the control floor refuses (SYRD-82).
            # `backlog` is kept because a tenant with nowhere to defer to is no
            # longer a legal document at all -- cancel ends work rather than
            # putting it down, and dropping the parking stage is how live syrd
            # lost the Director's defer (SYRD-92). Compaction is about which
            # stages a tenant needs, and somewhere to wait is one of them.
            act("PGU-4", "release_draft", "director")
            compact = copy.deepcopy(second)
            names = {"analysis", "backlog", "in_progress", "audit", "director_review", "done", "cancelled"}
            compact["stages"] = [
                stage for stage in compact["stages"] if stage["name"] in names
            ]
            compact["transitions"] = [
                tr
                for tr in compact["transitions"]
                if tr["from"] in names and tr["to"] in names
            ]
            for stage in compact["stages"]:
                if stage["name"] == "audit":
                    stage["skip_to"] = "director_review"
            submit = copy.deepcopy(
                next(
                    tr
                    for tr in second["transitions"]
                    if tr["action"] == "submit_to_audit"
                )
            )
            submit["to"] = "audit"
            compact["transitions"].append(submit)
            approve = copy.deepcopy(
                next(
                    tr
                    for tr in second["transitions"]
                    if tr["action"] == "audit_sign_off"
                )
            )
            approve["to"] = "director_review"
            compact["transitions"].append(approve)
            compact["remove_stages"] = [
                stage["name"]
                for stage in second["stages"]
                if stage["name"] not in names
            ]
            for ticket_id in ["PGU-2", "PGU-3", "PGU-4"]:
                app.set_workflow_flags(
                    ticket_id, {"needs_verification": False}, caller_role="director"
                )
            compact["reassign"] = {}
            compact["queue"] = {"stage": "analysis", "assignee": "director"}
            rev = app.workflow_document()["revision"]
            accidental = copy.deepcopy(compact)
            accidental["remove_stages"] = []
            rejected(
                lambda: app.apply_workflow(
                    validate(accidental),
                    expected_revision=rev,
                    dry_run=False,
                    caller_role="director",
                ),
                "omits an existing stage",
            )
            protected = copy.deepcopy(compact)
            protected["flags"]["commit_exempt"] = {"kind": "signoff", "default": False}
            rejected(lambda: validate(protected), "protected ticket field")
            app.apply_workflow(
                validate(compact),
                expected_revision=rev,
                dry_run=False,
                caller_role="director",
            )
            columns = [c["key"] for c in app.workflow_columns()]
            assert compact["remove_stages"], compact["remove_stages"]
            for dropped in compact["remove_stages"]:
                assert dropped not in columns, (dropped, columns)
            # Somewhere to defer to survives compaction; a document without it
            # is refused outright (SYRD-92).
            assert "backlog" in columns, columns
            # SYRD-31 diverted a route at a reserved implementer to the configured
            # queue. SYRD-568: on a Director-dispatched board it lands where it
            # was routed, assigned, and waits in app's queue behind the ticket
            # app is on -- and the Director is not asked to route it again.
            queued = act("PGU-4", "route", "director", assignee="app")
            assert (queued["state"], queued["assignee"]) == ("in_progress", "app"), queued
            assert queued["queued_for_assignee"] == "" and queued["queued_behind_ticket"] == "", queued
            reserving_ticket = queued["serial_queue"]["active_ticket"]
            assert reserving_ticket and reserving_ticket != "PGU-4" and queued["serial_queue"]["active"] is False, queued
            assert (
                t.psql(
                    admin,
                    "SELECT count(*) FROM ticket_board.ticket_notification_queue "
                    "WHERE ticket_id='PGU-4' AND message LIKE '%queued for%'",
                )
                == "0"
            )
            t.seed_postgres_ticket(
                admin,
                "PGU-5",
                title="Second queued work",
                state="in_progress",
                assignee="app",
            )
            queued = app.get_ticket("PGU-5")
            assert (queued["state"], queued["assignee"], queued["serial_queue"]["active"]) == ("in_progress", "app", False), queued
            # Back where the rest of this test had them: in analysis with the
            # Director, so the implementation stage can be renamed below.
            for ticket_id in ("PGU-4", "PGU-5"):
                app.force_move_ticket(ticket_id, "analysis", "director", suppress_notification=True, caller_role="director")
            # Invalid boolean/signoff edits cannot change either kind of flag.
            rejected(
                lambda: app.set_workflow_flags(
                    "PGU-2", {"verification_signoff": True}, caller_role="director"
                ),
                "only declared boolean gates",
            )
            rejected(
                lambda: app.set_workflow_flags(
                    "PGU-2", {"needs_verification": False}, caller_role="verifier"
                ),
                "only director",
            )
            assert (
                app.set_workflow_flags(
                    "PGU-2", {"needs_verification": False}, caller_role="director"
                )["workflow_flags"]["needs_verification"]
                is False
            )
            # Rename the implementation stage itself by data. Empty old stage is
            # deliberately retired; queue routing and last-owner tracking remain generic.
            renamed = copy.deepcopy(compact)
            renamed["remove_stages"].append("in_progress")
            for stage in renamed["stages"]:
                if stage["name"] == "in_progress":
                    stage["name"] = "building"
                    stage["label"] = "Building"
            for transition in renamed["transitions"]:
                for endpoint in ["from", "to"]:
                    if transition[endpoint] == "in_progress":
                        transition[endpoint] = "building"
            app.apply_workflow(
                validate(renamed),
                expected_revision=app.workflow_document()["revision"],
                dry_run=False,
                caller_role="director",
            )
            # SYRD-31 unreserved route: main is free, so this must land in the
            # implementation stage normally, clear the queued marker PGU-4 still
            # carried from the earlier blocked route, and add no second notice.
            unreserved = act("PGU-4", "route", "director", assignee="main")
            assert unreserved["state"] == "building", unreserved
            assert unreserved["queued_for_assignee"] == "", unreserved
            assert unreserved["queued_behind_ticket"] == "", unreserved
            assert (
                t.psql(
                    admin,
                    "SELECT count(*) FROM ticket_board.ticket_notification_queue "
                    "WHERE ticket_id='PGU-4' AND target_role='director' "
                    "AND message LIKE '%queued for%'",
                )
                == "0"
            )
            assert (
                t.psql(
                    admin,
                    "SELECT last_implementer_assignee FROM ticket_board.ticket_notification_state WHERE ticket_id='PGU-4'",
                )
                == "main"
            )
            assert (
                app.set_awaiting_role("PGU-4", "verifier", caller_role="main")[
                    "awaiting_role"
                ]
                == "verifier"
            )
            retiring = copy.deepcopy(renamed)
            next(role for role in retiring["roles"] if role["name"] == "verifier")[
                "active"
            ] = False
            rejected(
                lambda: app.apply_workflow(
                    retiring,
                    expected_revision=app.workflow_document()["revision"],
                    dry_run=False,
                    caller_role="director",
                ),
                "unresolved handoff",
            )
            app.clear_awaiting_role("PGU-4", caller_role="verifier")
            # Execute both fresh provisioning variants, then upgrade an existing
            # nine-stage syrd-shaped tenant with a retained draft and comments.
            from scripts.ticket_board.project_provision import (
                build_plan,
                render_workflow_sql,
            )

            for enabled in [True, False]:
                t.psql(admin, "DROP SCHEMA ticket_board CASCADE;\n" + schema)
                t.psql(admin, t.RBAC_PATH.read_text())
                fresh_cfg = copy.deepcopy(cfg)
                if not enabled:
                    fresh_cfg["remove_stages"] = ["inspection"]
                    fresh_cfg["stages"] = [
                        stage
                        for stage in fresh_cfg["stages"]
                        if stage["name"] != "inspection"
                    ]
                    fresh_cfg["transitions"] = [
                        tr
                        for tr in fresh_cfg["transitions"]
                        if tr["from"] != "inspection"
                    ]
                    for tr in fresh_cfg["transitions"]:
                        if tr["to"] == "inspection":
                            tr["to"] = "audit"
                    next(
                        role
                        for role in fresh_cfg["roles"]
                        if role["name"] == "inspector"
                    ).update(active=False, slot=None)
                plan = build_plan(
                    project="cerulean", owner_user="cerulean-worker", workflow=fresh_cfg
                )
                t.psql(admin, render_workflow_sql(plan))
                t.psql(admin, render_workflow_sql(plan))
                assert (
                    "inspection" in [c["key"] for c in app.workflow_columns()]
                ) == enabled
            t.psql(admin, "DROP SCHEMA ticket_board CASCADE;\n" + schema)
            t.psql(admin, t.RBAC_PATH.read_text())
            legacy_plan = build_plan(project="cerulean", owner_user="cerulean-worker")
            t.psql(admin, render_workflow_sql(legacy_plan))
            t.seed_postgres_ticket(
                admin, "PGU-91", title="Retained designer draft", state="draft"
            )
            t.psql(
                admin,
                "BEGIN; SET LOCAL ROLE ticket_board_service; SELECT set_config('ticket_board.caller_role','director',true); SELECT ticket_board.add_comment('PGU-91','Historical draft note'); COMMIT;",
            )
            existing = copy.deepcopy(cfg)
            # The serial-focus holding destination is deliberately not the
            # parking stage here: the two are independent, and a tenant that
            # queues overflow back into triage still has to keep somewhere to
            # defer to (SYRD-92).
            existing["queue"] = {"stage": "analysis", "assignee": "director"}
            app.apply_workflow(
                existing, expected_revision=0, dry_run=False, caller_role="director"
            )
            retained = app.get_ticket("PGU-91")
            assert retained["state"] == "draft" and retained["assignee"] == "director"
            assert any(
                comment["text"] == "Historical draft note"
                for comment in retained["comments"]
            )
            # SYRD-78: the API has always advertised force-move and
            # override-move to the control role, and declarative capability
            # enforcement refused both before their own narrated checks ran.
            # The authority is the control role, derived from the capabilities
            # that define one rather than from the name 'director'.
            from scripts.ticket_board.server import OPERATION_ALLOWED_ROLES

            control_roles = {
                role["name"]
                for role in app.workflow_configuration()["roles"]
                if {"set_manually_controlled", "merge"} <= set(role.get("capabilities", []))
            }
            assert control_roles, "this workflow declares a control role"
            for operation in ("force_move", "override_move"):
                # The two layers agree about who may ask, which is the whole
                # point of this alignment.
                assert OPERATION_ALLOWED_ROLES[operation] == control_roles, (
                    operation, OPERATION_ALLOWED_ROLES[operation], control_roles
                )

            forced_id = "PGU-91"
            before = app.get_ticket(forced_id)
            assert before["state"] == "draft"
            # Every role that is not the control role is refused, on a request
            # that is otherwise entirely valid, and the refusal is the
            # capability one rather than anything the move itself would say.
            for role in ("main", "audit", "inspector", "user"):
                rejected(
                    lambda role=role: app.force_move_ticket(
                        forced_id, "audit", "audit", caller_role=role
                    ),
                    "cannot call force_move",
                )
            unchanged = app.get_ticket(forced_id)
            assert unchanged["state"] == before["state"], unchanged
            assert unchanged["assignee"] == before["assignee"], unchanged

            forced = app.force_move_ticket(forced_id, "audit", "audit", caller_role="director")
            assert forced["state"] == "audit", forced
            assert forced["assignee"] == "audit", forced
            # A narrated move does not manufacture the sign-offs the stage it
            # lands in would otherwise require.
            assert forced["audit_signoff"] is False, forced
            assert forced["inspector_signoff"] is False, forced
            assert forced["user_signoff"] is False, forced
            # And the operation's own checks still run for the role that may
            # ask: an invalid state is refused as an invalid state.
            rejected(
                lambda: app.force_move_ticket(
                    forced_id, "not_a_stage", "audit", caller_role="director"
                ),
                "invalid state",
            )
            rejected(
                lambda: app.force_move_ticket(
                    forced_id, "audit", "not_a_role", caller_role="director"
                ),
                "invalid assignee",
            )
            still_forced = app.get_ticket(forced_id)
            assert still_forced["state"] == "audit", still_forced

            # SYRD-79: merge passed authorization and then failed when its own
            # terminal close was rechecked as an ordinary configured transition
            # carrying no action -- after it had already copied the comments and
            # attachments, so the ticket was left half-merged.
            source_id, target_id = "PGU-92", "PGU-93"
            t.seed_postgres_ticket(admin, source_id, title="Duplicate report", state="analysis", assignee="director")
            t.seed_postgres_ticket(admin, target_id, title="Kept report", state="analysis", assignee="director")
            app.update_ticket(
                source_id, {"comment": {"who": "director", "text": "Only on the duplicate"}},
                caller_role="director",
            )

            # Nobody but the control role may ask, and a refusal changes nothing.
            for role in ("main", "audit", "inspector", "user"):
                rejected(
                    lambda role=role: app.merge_tickets(source_id, target_id, actor=role),
                    "actor=director",
                )
            assert app.get_ticket(source_id)["state"] == "analysis"

            merged = app.merge_tickets(source_id, target_id, actor="director")
            source_after, target_after = merged["source"], merged["target"]
            # The whole operation completed, not the half that ran before the
            # recheck: provenance on both sides, and the source closed.
            assert source_after["state"] == "done", source_after
            assert source_after["commit_exempt"] is True, source_after
            texts = [comment["text"] for comment in target_after["comments"]]
            assert any(f"[merged from {source_id}] Only on the duplicate" == text for text in texts), texts
            assert any(f"Merged in {source_id}" in text for text in texts), texts
            assert any(
                f"Merged into {target_id}" in comment["text"]
                for comment in source_after["comments"]
            ), source_after["comments"]
            # No review was synthesized on either side.
            for ticket in (source_after, target_after):
                assert ticket["audit_signoff"] is False, ticket
                assert ticket["inspector_signoff"] is False, ticket
                assert ticket["user_signoff"] is False, ticket
            assert target_after["state"] == "analysis", target_after

            # The window closed with the statement that used it: an ordinary
            # transition attempted afterwards is judged by the workflow again.
            rejected(
                lambda: app.update_ticket(
                    target_id, {"state": "done"}, caller_role="director"
                ),
            )

            # SYRD-83: one Director-only generic edit, and one boundary it may
            # not cross. It moves any mutable field at any stage and for any
            # owner and records why; what nothing may do -- through the
            # operation, an ordinary edit, or a session with rights on the table
            # itself -- is manufacture a review.
            edit_id, parent_of_edit = "PGU-94", "PGU-96"
            t.seed_postgres_ticket(admin, edit_id, title="Cross-stage edit", state="audit", assignee="audit")
            t.seed_postgres_ticket(admin, parent_of_edit, title="Parent", state="analysis", assignee="director")

            for role in ("main", "audit", "inspector", "user"):
                rejected(
                    lambda role=role: app.director_edit_ticket(
                        edit_id, {"title": "Renamed by the wrong role"},
                        reason="not mine to make", caller_role=role,
                    ),
                    "cannot call director_edit",
                )
            assert app.get_ticket(edit_id)["title"] == "Cross-stage edit"
            rejected(
                lambda: app.director_edit_ticket(
                    edit_id, {"title": "No reason"}, reason="  ", caller_role="director"
                ),
                "requires a reason",
            )
            for immutable in ("id", "created", "ticket_number"):
                rejected(
                    lambda immutable=immutable: app.director_edit_ticket(
                        edit_id, {immutable: "forged"}, reason="try", caller_role="director"
                    ),
                    "cannot update",
                )

            edited = app.director_edit_ticket(
                edit_id,
                {
                    "title": "Renamed by the Director",
                    "assignee": "ops",
                    "state": "in_progress",
                    "needs_inspection": True,
                    "manually_controlled": True,
                    "parent_id": parent_of_edit,
                },
                reason="reworking after the audit found the wrong scope",
                caller_role="director",
            )
            assert edited["title"] == "Renamed by the Director", edited
            assert edited["assignee"] == "ops", edited
            assert edited["state"] in ("in_progress", "backlog"), edited
            assert edited["needs_inspection"] is True, edited
            assert edited["manually_controlled"] is True, edited
            assert edited["parent_id"] == parent_of_edit, edited
            assert any(
                "Director edit: reworking after the audit" in comment["text"]
                for comment in edited["comments"]
            ), edited["comments"]
            audited = t.psql(
                admin,
                "SELECT field || '=' || coalesce(old_value #>> '{}', '') || '->' "
                "|| coalesce(new_value #>> '{}', '') FROM ticket_board.ticket_field_audit "
                f"WHERE ticket_id = '{edit_id}' ORDER BY field;",
            )
            assert "title=Cross-stage edit->Renamed by the Director" in audited, audited
            assert "assignee=audit->ops" in audited, audited
            assert t.psql(
                admin,
                "SELECT DISTINCT actor || ':' || reason FROM ticket_board.ticket_field_audit "
                f"WHERE ticket_id='{edit_id}';",
            ) == "director:reworking after the audit found the wrong scope"

            # A ticket that already carries a review, so clearing it is a real
            # clear and putting it back is a real forgery.
            signed_id = "PGU-95"
            t.seed_postgres_ticket(
                admin, signed_id, title="Signed", state="audit", assignee="audit",
                audit_signoff=True,
            )
            assert app.get_ticket(signed_id)["audit_signoff"] is True
            cleared = app.director_edit_ticket(
                signed_id, {"audit_signoff": False},
                reason="reopening: the audited change was reverted", caller_role="director",
            )
            assert cleared["audit_signoff"] is False, cleared
            assert "audit_signoff" in t.psql(
                admin,
                "SELECT string_agg(field, ',') FROM ticket_board.ticket_field_audit "
                f"WHERE ticket_id='{signed_id}';",
            )

            # The board's own writer cannot reach the table at all: every write
            # goes through a definer-rights function. So the paths that remain
            # are those functions and an owner-rights session -- which is the
            # shape an import or a migration script has.
            assert "permission denied for table tickets" in refused_sql(
                t.conninfo(sock, port, db, t.SERVICE_ROLE),
                f"UPDATE ticket_board.tickets SET audit_signoff = true WHERE id = '{signed_id}';",
            )
            for field in ("audit_signoff", "inspector_signoff", "user_signoff"):
                rejected(
                    lambda field=field: app.director_edit_ticket(
                        signed_id, {field: True}, reason="forge", caller_role="director"
                    ),
                    "cannot create sign-off",
                )
                rejected(
                    lambda field=field: app.update_ticket(
                        signed_id, {field: True}, caller_role="director"
                    ),
                )
                assert app.get_ticket(signed_id)[field] is False, field

            print(
                "declarative workflow: gates, actor checks, kickback owner, configuration CAS/dry-run/idempotence and second reviewer passed"
            )
        finally:
            subprocess.run(
                ["tmux", "-S", str(root / "tmux.sock"), "kill-server"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(fixture_processes.owned_main(main))  # SYRD-1270: nothing it starts outlives it
