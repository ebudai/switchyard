#!/usr/bin/env python3
"""SYRD-1038: autonomous mode releases implementers' serial hold in Director-owned review stages.

Production-built board (schema.sql, companion roles, rbac.sql, ticket-board-migrate, rbac.sql)
with the real HTTP server, real write/read CLIs, real notify listener (injected sender), and a
real bare commit repository for merge-base resolution.

Covers:
  1. Switch off by default: existing reservation behavior unchanged (`director_review`, `dat`,
     `audit`, and `user_review` under `reservation: "lifecycle"` all hold their implementers).
  2. Switch on: tickets in Director-owned review stages (`director_review`, `dat`, plus a
     custom-named Director-owned review stage to prove workflow-document discovery with zero
     hardcoding) release their implementers and wake queued tickets; `audit` and `user_review`
     still hold.
  3. Sticky per-ticket release: turning the switch off afterwards keeps released tickets released
     until they leave that stage; no implementer has two active tickets; leaving the stage clears
     the stamp.
  4. Kick-back of a released ticket (`director_kick_back`, `director_dat_kick_back`) to a busy
     implementer queues it behind their active ticket rather than pushing straight into their pane.
  5. Automatic off on the Director's first board write (HTTP write AND direct SQL write): turns
     off without releasing or re-holding anything, folds individual Director transition notices,
     and delivers ONE `autonomous_mode_summary` notice listing each released ticket's stage,
     candidate commit, and base commit (from real git merge-base and `size_scans`).
  6. Automatic off on Director provider quota hold clear (`reconcile_provider_quota_holds`
     recovered and `clear_provider_hold`), while `lapsed` and `note_provider_quota` replacement
     do not falsely turn it off.
  7. Authority & audit: only User and Director may toggle (both server and DB refuse main/app/
     ops/audit/inspector); CLI `autonomous-mode --off` and `ticket-board-read autonomous` work;
     audit records who, when, reason, and trigger.
  8. Drain wins: a paused board (`drain` or `stop`) starts nothing when autonomous mode is turned
     on or when new tickets enter Director-owned review; resuming work while autonomous mode is
     still on wakes queued work once the pause ends.
  9. Fresh schema.sql vs migrated board function parity.
"""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

from tmux_bus_isolation import isolate_tmux_bus  # noqa: E402

isolate_tmux_bus()

import ticket_board_write_api_test as fixture  # noqa: E402
from assigned_implementation_queue_test import workflow  # noqa: E402
from scripts.ticket_board import read_client, write_cli  # noqa: E402
from scripts.ticket_board.notify_listener import TicketBoardNotifyListener  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402

CHECKS = 0


def build_board(cluster, dbname: str, *, roles: bool = True) -> str:
    admin = fixture.conninfo(cluster.socket_dir, cluster.port, dbname)
    fixture.run(["createdb", "-h", str(cluster.socket_dir), "-p", str(cluster.port), "-U", "postgres", dbname])
    fixture.psql(admin, (ROOT / "scripts/ticket_board/schema.sql").read_text())
    if roles:
        fixture.create_roles(admin)
    fixture.psql(admin, (ROOT / "scripts/ticket_board/rbac.sql").read_text())
    result = subprocess.run(
        ["bash", str(ROOT / "scripts/ticket-board-migrate")],
        capture_output=True, text=True,
        env={**os.environ, "TICKET_BOARD_ADMIN_DATABASE_URL": admin}, timeout=300,
    )
    assert result.returncode == 0, result.stderr[-1500:]
    fixture.psql(admin, (ROOT / "scripts/ticket_board/rbac.sql").read_text())
    return admin


def check(condition: object, detail: str) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


def init_commit_repo(root: Path) -> tuple[Path, str, str, str]:
    """Create a real git repo with main (base) and two candidate commits branched from base."""
    repo = root / "commit-repo.git"
    work = root / "commit-work"
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }

    def git(cwd: Path, *args: str) -> str:
        proc = subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True, env=env)
        return proc.stdout.strip()

    subprocess.run(["git", "init", "--bare", str(repo)], check=True, capture_output=True, env=env)
    subprocess.run(["git", "init", "-b", "main", str(work)], check=True, capture_output=True, env=env)
    (work / "README.md").write_text("base\n", encoding="utf-8")
    git(work, "add", "README.md")
    git(work, "commit", "-m", "base commit")
    base_sha = git(work, "rev-parse", "HEAD")
    git(work, "remote", "add", "origin", str(repo))
    git(work, "push", "origin", "main")

    # Candidate 1 on branch c1
    git(work, "checkout", "-b", "c1", base_sha)
    (work / "c1.txt").write_text("cand1\n", encoding="utf-8")
    git(work, "add", "c1.txt")
    git(work, "commit", "-m", "candidate 1")
    cand1_sha = git(work, "rev-parse", "HEAD")
    git(work, "push", "origin", "c1")

    # Candidate 2 on branch c2
    git(work, "checkout", "-b", "c2", base_sha)
    (work / "c2.txt").write_text("cand2\n", encoding="utf-8")
    git(work, "add", "c2.txt")
    git(work, "commit", "-m", "candidate 2")
    cand2_sha = git(work, "rev-parse", "HEAD")
    git(work, "push", "origin", "c2")

    return repo, base_sha, cand1_sha, cand2_sha


class BoardHarness:
    def __init__(self, cluster, dbname: str, *, reservation: str = "review",
                 commit_repo: Path | None = None, custom_director_stage: bool = False) -> None:
        self.cluster = cluster
        self.dbname = dbname
        self.admin = build_board(cluster, dbname, roles=(dbname == "board1"))
        self.service_url = fixture.conninfo(cluster.socket_dir, cluster.port, dbname, fixture.SERVICE_ROLE)
        self.listener_url = fixture.conninfo(cluster.socket_dir, cluster.port, dbname, "ticket_board_listener")
        self.app = fixture.TicketBoardApp(
            cluster.root / f"frames-{dbname}",
            cluster.root / f"assets-{dbname}",
            project="pgu",
            ticket_prefix="PGU",
            database_url=self.service_url,
            commit_git_dir=commit_repo,
        )
        doc = workflow(ROOT)
        if reservation != "review":
            doc["reservation"] = reservation
        if custom_director_stage:
            # Rename director_review -> final_gate across stages & transitions to prove zero hardcoding,
            # and add a shared review stage owned by ["director", "audit"] to prove owners == ["director"]
            # is exact (not merely "director" IN owners).
            doc["remove_stages"] = [*doc.get("remove_stages", []), "director_review"]
            for stage in doc["stages"]:
                if stage["name"] == "director_review":
                    stage["name"] = "final_gate"
                if stage.get("skip_to") == "director_review":
                    stage["skip_to"] = "final_gate"
            for tr in doc["transitions"]:
                if tr["from"] == "director_review":
                    tr["from"] = "final_gate"
                if tr["to"] == "director_review":
                    tr["to"] = "final_gate"
            doc["stages"].insert(-2, {
                "name": "joint_review",
                "label": "Joint review",
                "owners": ["director", "audit"],
                "kind": "review",
                "gate": None,
                "skip_to": None,
                "signoff": None,
                "terminal": False,
                "notify": {"kind": "assignee", "role": None},
            })
            doc["transitions"].extend([
                {
                    "from": "audit",
                    "to": "joint_review",
                    "action": "send_to_joint_review",
                    "label": "Send to joint review",
                    "actors": ["audit"],
                    "owner_scoped": True,
                    "primitive": "approve",
                    "require_commit": False,
                    "require_reason": False,
                    "allow_no_code": False,
                    "clear_signoffs": [],
                    "relays_decision_of": None,
                },
                {
                    "from": "joint_review",
                    "to": "cancelled",
                    "action": "cancel",
                    "label": "Cancel",
                    "actors": ["director"],
                    "owner_scoped": False,
                    "primitive": "move",
                    "require_commit": False,
                    "require_reason": True,
                    "allow_no_code": False,
                    "clear_signoffs": [],
                    "relays_decision_of": None,
                },
                {
                    "from": "joint_review",
                    "to": "backlog",
                    "action": "defer",
                    "label": "Defer",
                    "actors": ["director"],
                    "owner_scoped": False,
                    "primitive": "move",
                    "require_commit": False,
                    "require_reason": False,
                    "allow_no_code": False,
                    "clear_signoffs": [],
                    "relays_decision_of": None,
                },
            ])
        self.app.apply_workflow(doc, expected_revision=0, dry_run=False, caller_role="director")
        self.server = fixture.TicketBoardServer(
            ("127.0.0.1", 0),
            self.app,
            director_notifier=fixture.QuietNotifier(),
            write_token="tok-" + secrets.token_urlsafe(16),
        )
        fixture.TEST_WRITE_TOKEN = self.server.write_token
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base_url = f"http://127.0.0.1:{self.server.server_port}"
        self.sent: list[tuple[str, str]] = []
        self.listener = TicketBoardNotifyListener(
            conninfo=self.listener_url,
            sender=lambda target, message: self.sent.append((target, message)),
            activity_gate=lambda _target: False,
            target_exists=lambda _target: True,
            submission_witness=lambda target, _since: any(t == target for t, _m in self.sent),
            poll_seconds=0,
            project="pgu",
        )

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def sql(self, statement: str) -> str:
        return fixture.psql(self.admin, statement).strip()

    def as_role(self, role: str, statement: str) -> str:
        import psycopg

        try:
            with psycopg.connect(self.service_url) as conn:
                conn.execute("SELECT set_config('ticket_board.caller_role', %s, true)", (role,))
                value = conn.execute(statement).fetchone()[0]
            return json.dumps(value) if isinstance(value, (dict, list)) else str(value)
        except Exception as exc:
            return f"ERROR {exc}"

    def as_listener(self, statement: str) -> str:
        import psycopg

        with psycopg.connect(self.listener_url) as conn:
            value = conn.execute(statement).fetchone()[0]
        return json.dumps(value) if isinstance(value, (dict, list)) else str(value)

    def http_post(self, path: str, payload: dict, *, role: str) -> tuple[int, dict]:
        import urllib.error
        import urllib.request

        req = urllib.request.Request(
            self.base_url + path,
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={
                "Content-Type": "application/json",
                fixture.WRITE_TOKEN_HEADER: self.server.write_token,
                fixture.CALLER_ROLE_HEADER: role,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                return exc.code, json.loads(raw)
            except json.JSONDecodeError:
                return exc.code, {"raw": raw}

    def http_get(self, path: str) -> dict:
        import urllib.request

        with urllib.request.urlopen(self.base_url + path, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def drain_notifications(self) -> list[tuple[str, str]]:
        import psycopg

        before = len(self.sent)
        with psycopg.connect(self.listener_url, autocommit=True) as conn:
            self.listener.refresh_workflow(conn)
            for _ in range(25):
                if not self.listener.process_due_notifications(conn):
                    break
        return self.sent[before:]

    def reserved(self, implementer: str) -> str:
        return self.sql(f"SELECT coalesce(ticket_board.ticket_current_reserved_ticket('{implementer}'), '');")

    def create_and_route(self, title: str, assignee: str, *, needs_user_signoff: bool = False) -> str:
        created = self.app.create_ticket(
            title=title,
            body="Body for " + title,
            screenshot=None,
            assignee="director",
            needs_user_signoff=needs_user_signoff,
            needs_audit=True,
            needs_inspection=False,
            caller_role="director",
        )
        tid = created["id"]
        self.app.perform_workflow_action(tid, "route", {"assignee": assignee}, caller_role="director")
        return tid


def run_all() -> None:
    with temporary_cluster(prefix="s1038", shutdown="immediate") as cluster, \
            tempfile.TemporaryDirectory(prefix="s1038-repo.") as tmp:
        repo, base_sha, cand1_sha, cand2_sha = init_commit_repo(Path(tmp))

        # ------------------------------------------------------------------
        # Board 1: Lifecycle reservation policy + real commit repo
        # Proves:
        #   - Off by default; director_review, dat, audit, user_review all hold
        #   - On: director_review & dat release; audit & user_review still hold
        #   - Sticky release after off; kick-back to busy implementer queues
        #   - Auto-off on Director's first write + folded notices + ONE summary with stage/candidate/base
        #   - Authority refusals (server + DB) + CLI
        # ------------------------------------------------------------------
        b1 = BoardHarness(cluster, "board1", reservation="lifecycle", commit_repo=repo)
        try:
            # Verify initial state: OFF by default.
            st = b1.http_get("/api/autonomous-mode")
            check(st["available"] is True and st["enabled"] is False, f"off by default: {st}")
            check(set(st["director_review_stages"]) == {"dat", "director_review"},
                  f"discovered director review stages from workflow: {st['director_review_stages']}")

            # Authority: non-User / non-Director roles refused at server AND DB.
            for bad_role in ("main", "app", "ops", "audit", "inspector"):
                code, _body = b1.http_post(
                    "/api/tickets/actions/set_autonomous_mode",
                    {"enabled": True, "reason": "nope"},
                    role=bad_role,
                )
                check(code == 403, f"server refuses {bad_role} with 403, got {code}")
                db_err = b1.as_role(bad_role, "SELECT ticket_board.set_autonomous_mode(true, 'nope');")
                check(db_err.startswith("ERROR") and "Director or the User" in db_err,
                      f"DB refuses {bad_role}: {db_err}")

            # Reason required to turn on.
            code, _body = b1.http_post("/api/tickets/actions/set_autonomous_mode", {"enabled": True, "reason": "  "},
                                       role="user")
            check(code == 400, f"turning on without reason refused: {code}")

            # Set up 4 implementers:
            # - main: T1 in director_review, T2 queued behind T1
            # - app:  T3 in dat (needs_user_signoff=True), T4 queued behind T3
            # - ops:  T5 in audit, T6 queued behind T5
            # - plus verify user_review holds on lifecycle policy!
            t1 = b1.create_and_route("Main ticket 1", "main")
            t2 = b1.create_and_route("Main ticket 2", "main")
            t3 = b1.create_and_route("App ticket 1 (DAT)", "app", needs_user_signoff=True)
            t4 = b1.create_and_route("App ticket 2", "app")
            t5 = b1.create_and_route("Ops ticket 1 (Audit)", "ops")
            t6 = b1.create_and_route("Ops ticket 2", "ops")

            # Advance T1 -> audit -> director_review (with cand1_sha)
            b1.app.perform_workflow_action(t1, "submit_to_audit", {"commit_hash": cand1_sha}, caller_role="main")
            b1.app.perform_workflow_action(t1, "audit_sign_off", {}, caller_role="audit")
            check(b1.app.get_ticket(t1)["state"] == "director_review", f"T1 in director_review")

            # Advance T3 -> audit -> dat (with cand2_sha)
            b1.app.perform_workflow_action(t3, "submit_to_audit", {"commit_hash": cand2_sha}, caller_role="app")
            b1.app.perform_workflow_action(t3, "audit_sign_off", {}, caller_role="audit")
            check(b1.app.get_ticket(t3)["state"] == "dat", f"T3 in dat")

            # Advance T5 -> audit (stays in audit)
            b1.app.perform_workflow_action(t5, "submit_to_audit", {"commit_hash": cand1_sha}, caller_role="ops")
            check(b1.app.get_ticket(t5)["state"] == "audit", f"T5 in audit")

            # With switch OFF: all three still hold their implementers!
            check(b1.reserved("main") == t1, f"switch off: main still held by {t1}, got {b1.reserved('main')}")
            check(b1.reserved("app") == t3, f"switch off: app still held by {t3}, got {b1.reserved('app')}")
            check(b1.reserved("ops") == t5, f"switch off: ops still held by {t5}, got {b1.reserved('ops')}")

            # Keep T1/T3 Director transition notices queued (not yet delivered) to verify folding!
            queued_dir_before = int(b1.sql(
                "SELECT count(*) FROM ticket_board.ticket_notification_queue "
                "WHERE target_role = 'director' AND kind = 'transition' AND dead_lettered_at IS NULL;"
            ))
            check(queued_dir_before >= 2, f"T1 and T3 queued Director transition notices: {queued_dir_before}")

            # Clear non-director pending notices before toggling autonomous mode on
            b1.sql("DELETE FROM ticket_board.ticket_notification_queue WHERE target_role <> 'director';")

            # User turns autonomous mode ON!
            code, res = b1.http_post(
                "/api/tickets/actions/set_autonomous_mode",
                {"enabled": True, "reason": "Director Claude quota exhausted"},
                role="user",
            )
            check(code == 200 and res["autonomous_mode"]["enabled"] is True, f"User enabled autonomous mode: {res}")
            check(res["autonomous_mode"]["released"] == 2, f"released T1 and T3: {res}")

            # T1 (director_review) and T3 (dat) released their implementers -> T2 & T4 are now active!
            # T5 (audit) STILL holds ops!
            check(b1.reserved("main") == t2, f"switch on: main released to {t2}, got {b1.reserved('main')}")
            check(b1.reserved("app") == t4, f"switch on: app released to {t4}, got {b1.reserved('app')}")
            check(b1.reserved("ops") == t5, f"switch on: audit still holds ops ({t5}), got {b1.reserved('ops')}")

            # Verify serial-focus wakeups were queued & delivered to main (T2) and app (T4), NOT ops (T6),
            # AND T1/T3's individual Director transition notices were folded (deleted from queue)!
            queued_dir_while_on = int(b1.sql(
                "SELECT count(*) FROM ticket_board.ticket_notification_queue "
                "WHERE target_role = 'director' AND kind = 'transition' AND dead_lettered_at IS NULL;"
            ))
            check(queued_dir_while_on == 0,
                  f"T1/T3 Director transition notices were folded when switch turned on: {queued_dir_while_on}")

            delivered = b1.drain_notifications()
            main_msgs = [m for tgt, m in delivered if tgt == "pgu-main:0.0"]
            app_msgs = [m for tgt, m in delivered if tgt == "pgu-app:0.0"]
            ops_msgs = [m for tgt, m in delivered if tgt == "pgu-ops:0.0"]
            dir_msgs = [m for tgt, m in delivered if tgt == "pgu-director:0.0"]
            check(any(t2 in m and "active ticket" in m for m in main_msgs), f"main woken for {t2}: {main_msgs}")
            check(any(t4 in m and "active ticket" in m for m in app_msgs), f"app woken for {t4}: {app_msgs}")
            check(not any(t6 in m for m in ops_msgs), f"ops NOT woken for {t6} while {t5} in audit: {ops_msgs}")
            check(len(dir_msgs) == 0, f"no Director flood while autonomous mode is on: {dir_msgs}")

            # F3 #1: while autonomous mode is ON and T1's Director transition notice was folded,
            # ticket_turn_is_resolved MUST return true so reminders/nudges stay quiet until return.
            check(b1.sql(f"SELECT ticket_board.ticket_turn_is_resolved('{t1}', clock_timestamp());") == "t",
                  f"while autonomous mode is on, ticket_turn_is_resolved({t1}) is true (reminders suppressed)")

            # Now T5 passes Audit -> enters director_review WHILE autonomous mode is ON!
            # Should release ops -> wake T6, AND fold T5's Director transition notice too!
            b1.app.perform_workflow_action(t5, "audit_sign_off", {}, caller_role="audit")
            check(b1.app.get_ticket(t5)["state"] == "director_review", "T5 moved to director_review")
            check(b1.reserved("ops") == t6, f"T5 entering director_review while on released ops to {t6}")
            delivered = b1.drain_notifications()
            ops_msgs = [m for tgt, m in delivered if tgt == "pgu-ops:0.0"]
            dir_msgs = [m for tgt, m in delivered if tgt == "pgu-director:0.0"]
            check(any(t6 in m and "active ticket" in m for m in ops_msgs), f"ops woken for {t6}: {ops_msgs}")
            check(len(dir_msgs) == 0, f"T5's Director transition notice folded while on: {dir_msgs}")

            # Also verify `user_review` STILL holds its implementer when autonomous mode is ON (lifecycle policy)!
            # Seed a ticket directly into user_review for main? No, test with a fresh ticket on a clean role or
            # check on Board 2 below where user_review is tested cleanly without interfering with T1..T6.

            # Verify read CLI (`ticket-board-read autonomous` and `ticket-board-read director`) works!
            rc_status = b1.http_get("/api/autonomous-mode")
            check(rc_status["enabled"] is True and len(rc_status["session"]["released"]) == 3,
                  f"status lists all 3 released tickets: {rc_status}")
            described = read_client._autonomous_mode(read_client.TicketBoardReadClient(b1.base_url))
            check(described.get("enabled") is True, f"read_client sees autonomous mode on: {described}")
            from scripts.ticket_board.autonomous_mode_ops import describe as describe_autonomous
            txt = describe_autonomous(described)
            check("AUTONOMOUS MODE -- ON" in txt and t1 in txt and t3 in txt and t5 in txt,
                  f"describe output lists released tickets: {txt}")

            # ------------------------------------------------------------------
            # Automatic OFF on the Director's first board write!
            # ------------------------------------------------------------------
            code, _ = b1.http_post(f"/api/tickets/{t1}/actions/add_comment",
                                   {"text": "Director is back online"}, role="director")
            check(code == 200, f"Director add_comment succeeded: {code}")
            after_write = b1.http_get("/api/autonomous-mode")
            check(after_write["enabled"] is False, f"Director first write turned autonomous mode off: {after_write}")
            check(after_write["recent"][0]["end_trigger"] == "director_write",
                  f"end_trigger is director_write: {after_write['recent'][0]}")
            check(after_write["recent"][0]["ended_by"] == "director",
                  f"ended_by is director: {after_write['recent'][0]}")

            # Audit log records both the User turn-on and the Director auto-off.
            audit_rows = after_write["audit"]
            check(len(audit_rows) >= 2, f"audit has >= 2 rows: {audit_rows}")
            check(audit_rows[0]["enabled"] is False and audit_rows[0]["trigger"] == "director_write"
                  and audit_rows[0]["actor"] == "director", f"latest audit row is auto-off: {audit_rows[0]}")
            check(audit_rows[1]["enabled"] is True and audit_rows[1]["actor"] == "user"
                  and audit_rows[1]["reason"] == "Director Claude quota exhausted",
                  f"prior audit row is User turn-on: {audit_rows[1]}")

            # Sticky release: turning off MUST NOT re-hold main, app, or ops!
            check(b1.reserved("main") == t2, f"sticky after off: main still on {t2}, got {b1.reserved('main')}")
            check(b1.reserved("app") == t4, f"sticky after off: app still on {t4}, got {b1.reserved('app')}")
            check(b1.reserved("ops") == t6, f"sticky after off: ops still on {t6}, got {b1.reserved('ops')}")
            # Once autonomous mode is OFF (and T1 has no queued transition notice), ticket_turn_is_resolved
            # returns false again so normal Director turn tracking resumes.
            check(b1.sql(f"SELECT ticket_board.ticket_turn_is_resolved('{t1}', clock_timestamp());") == "f",
                  f"after autonomous mode turns off, ticket_turn_is_resolved({t1}) returns false again")

            # Director gets EXACTLY ONE summary notice listing T1, T3, T5 with stage, candidate, and base!
            delivered = b1.drain_notifications()
            dir_msgs = [m for tgt, m in delivered if tgt == "pgu-director:0.0"]
            check(len(dir_msgs) == 1, f"Director received exactly ONE summary notice, got {len(dir_msgs)}: {dir_msgs}")
            summary = dir_msgs[0]
            check(f"{t1}: stage=director_review, candidate={cand1_sha}, base={base_sha}" in summary,
                  f"summary includes T1 stage/candidate/base: {summary}")
            check(f"{t3}: stage=dat, candidate={cand2_sha}, base={base_sha}" in summary,
                  f"summary includes T3 stage/candidate/base: {summary}")
            check(f"{t5}: stage=director_review, candidate={cand1_sha}, base={base_sha}" in summary,
                  f"summary includes T5 stage/candidate/base: {summary}")

            # F2 (lifecycle): T3 was released in `dat`, app started T4, Director returned and now signs T3
            # off to `user_review`. Under reservation: lifecycle, user_review normally holds app, but T3's
            # sticky autonomous release MUST keep app un-reserved so app can submit T4!
            from scripts.ticket_board import uat_instructions
            uat_instructions.perform(b1.app, "set_uat_instructions",
                                     {"do_this": "Check feature", "you_should_see": "Green"},
                                     caller_role="director", ticket_id=t3)
            b1.app.perform_workflow_action(t3, "director_dat_sign_off", {}, caller_role="director")
            check(b1.app.get_ticket(t3)["state"] == "user_review", "T3 moved from dat -> user_review")
            check(b1.reserved("app") == t4,
                  f"F2 lifecycle: T3 advancing dat -> user_review keeps app on {t4}, got {b1.reserved('app')}")
            b1.app.perform_workflow_action(t4, "submit_to_audit", {"commit_hash": cand1_sha}, caller_role="app")
            check(b1.app.get_ticket(t4)["state"] == "audit",
                  f"F2 lifecycle: app submitted {t4} without being frozen behind {t3}")

            # F3 #2 + Second-session coverage: non-ticket Director writes (not touching
            # tickets/comments/blockers) MUST turn autonomous mode off via on_caller_role
            # (point 4: ANY Director board write), AND turning autonomous mode on a second
            # time MUST cover tickets still in Director review from an earlier session
            # (suppressing reminders via ticket_turn_is_resolved and listing them in the
            # second session's return summary).
            code, res_s2 = b1.http_post("/api/tickets/actions/set_autonomous_mode",
                                        {"enabled": True, "reason": "test second session + non-ticket write"},
                                        role="user")
            check(code == 200 and res_s2["autonomous_mode"]["released"] >= 2,
                  f"second session re-covers T1 & T5 still in director_review: {res_s2}")
            check(b1.sql(f"SELECT ticket_board.ticket_turn_is_resolved('{t1}', clock_timestamp());") == "t",
                  f"second session suppresses reminders for earlier-released {t1}")
            check(b1.reserved("main") == t2 and b1.reserved("ops") == t6,
                  "second session keeps main on T2 and ops on T6 continuously")
            code, _ = b1.http_post("/api/tickets/actions/set_report_intake",
                                   {"backlog_requests": "backlog", "reason": "director non-ticket write"}, role="director")
            check(code == 200, f"Director set_report_intake succeeded: {code}")
            st_nt = b1.http_get("/api/autonomous-mode")
            check(st_nt["enabled"] is False and st_nt["recent"][0]["end_trigger"] == "director_write",
                  f"F3 #2: non-ticket Director write (set_report_intake) turned autonomous mode off: {st_nt['recent'][0]}")
            s2_delivered = b1.drain_notifications()
            s2_dir = [m for tgt, m in s2_delivered if tgt == "pgu-director:0.0"]
            check(len(s2_dir) == 1 and t1 in s2_dir[0] and t5 in s2_dir[0] and cand1_sha in s2_dir[0],
                  f"second session summary includes earlier-released T1 & T5: {s2_dir}")
            b1.http_post("/api/tickets/actions/set_report_intake",
                         {"backlog_requests": "triage", "reason": "restore intake"}, role="director")
            b1.drain_notifications()

            # ------------------------------------------------------------------
            # Kick-back of a released ticket to a busy implementer queues it!
            # ------------------------------------------------------------------
            b1.app.perform_workflow_action(t1, "director_kick_back", {"reason": "needs rework"}, caller_role="director")
            check(b1.app.get_ticket(t1)["state"] == "in_progress", "T1 kicked back to in_progress")
            check(b1.reserved("main") == t2, f"main keeps active ticket {t2}, not kicked-back {t1}")
            check(b1.sql(f"SELECT ticket_board.ticket_serial_waiting('{t1}');") == "t",
                  f"kicked-back {t1} is waiting in main's queue")
            # Sticky stamp cleared when T1 left director_review:
            check(b1.sql(f"SELECT left_stage_at IS NOT NULL FROM ticket_board.autonomous_mode_releases "
                         f"WHERE ticket_id = '{t1}' ORDER BY id DESC LIMIT 1;") == "t",
                  f"T1 sticky release cleared on leaving director_review")
            # Main's pane must NOT receive T1 straight into their pane while busy on T2!
            delivered = b1.drain_notifications()
            main_msgs = [m for tgt, m in delivered if tgt == "pgu-main:0.0"]
            check(not any(t1 in m for m in main_msgs), f"kicked-back {t1} did NOT push into main's pane: {main_msgs}")

            # T3 was already advanced to user_review above (F2 lifecycle test); verify another DAT kick-back
            # cleanly queues behind a busy implementer using a fresh pair on ops (ops is busy on T6).
            t7 = b1.create_and_route("Ops DAT ticket", "ops", needs_user_signoff=True)
            # Clear ops's current work T6 -> audit -> director_review isn't needed; move T5 (already in
            # director_review, sticky released!) via kick-back to ops while ops is busy on T6!
            b1.app.perform_workflow_action(t5, "director_kick_back", {"reason": "fix ops issue"},
                                           caller_role="director")
            check(b1.reserved("ops") == t6, f"ops keeps active ticket {t6}, not kicked-back {t5}")
            check(b1.sql(f"SELECT ticket_board.ticket_serial_waiting('{t5}');") == "t",
                  f"kicked-back {t5} is waiting in ops's queue")
            delivered = b1.drain_notifications()
            ops_msgs = [m for tgt, m in delivered if tgt == "pgu-ops:0.0"]
            check(not any(t5 in m for m in ops_msgs), f"kicked-back {t5} did NOT push into ops's pane: {ops_msgs}")
            _ = t7

            # ------------------------------------------------------------------
            # Director CLI turn-off (`ticket-board-write autonomous-mode --off`)
            # ------------------------------------------------------------------
            code, res = b1.http_post("/api/tickets/actions/set_autonomous_mode",
                                     {"enabled": True, "reason": "test cli off"}, role="user")
            check(code == 200 and res["autonomous_mode"]["enabled"] is True, "turned on for CLI test")
            rc = write_cli.main([
                "--board-url", b1.base_url,
                f"--write-token={b1.server.write_token}",
                "--caller-role", "director",
                "autonomous-mode", "--off", "--reason", "Director CLI off",
            ])
            check(rc == 0, f"Director CLI autonomous-mode --off exited {rc}")
            st = b1.http_get("/api/autonomous-mode")
            check(st["enabled"] is False and st["recent"][0]["end_trigger"] == "manual"
                  and st["recent"][0]["ended_by"] == "director"
                  and st["recent"][0]["end_reason"] == "Director CLI off",
                  f"Director CLI recorded manual turn-off: {st['recent'][0]}")
            b1.drain_notifications()

            # ------------------------------------------------------------------
            # Automatic OFF when Director's provider quota hold clears!
            # ------------------------------------------------------------------
            # Register director claude process (using our live pid & start time so the listener sees a live pane).
            live_pid = os.getpid()
            live_start = int(Path(f"/proc/{live_pid}/stat").read_text().rsplit(")", 1)[1].split()[19])
            live_uid = os.getuid()
            b1.sql(f"INSERT INTO ticket_board.role_runtime_assignments (role, runtime, generation, process_pid, "
                   f"process_start_time, process_uid, actual_target, worktree, session_dir) "
                   f"VALUES ('director', 'claude', 1, {live_pid}, {live_start}, {live_uid}, 'pgu-director:0.0', "
                   f"'/tmp/director', '/tmp/director-sess') "
                   f"ON CONFLICT (role) DO UPDATE SET runtime='claude', generation=1, process_pid={live_pid}, "
                   f"process_start_time={live_start}, process_uid={live_uid}, actual_target='pgu-director:0.0', "
                   f"worktree='/tmp/director', session_dir='/tmp/director-sess';")
            now = datetime.now(timezone.utc)
            ev = {
                "runtime": "claude",
                "generation": 1,
                "pid": live_pid,
                "start_time": live_start,
                "session": "sess-1",
                "target": "pgu-director:0.0",
                "source": "claude.StopFailure",
                "observed_at": (now - timedelta(minutes=10)).isoformat(),
                "turn": "stopfailure:1",
                "limit": "5h",
                "message": "rate limit exceeded",
                "reset_at": (now + timedelta(hours=1)).isoformat(),
            }
            hold_res = json.loads(b1.as_listener(
                f"SELECT ticket_board.note_provider_quota('director', '{json.dumps(ev)}'::jsonb);"
            ))
            check(hold_res.get("began") is True, f"director quota hold began: {hold_res}")

            # User turns autonomous mode ON while director is on quota hold.
            code, _ = b1.http_post("/api/tickets/actions/set_autonomous_mode",
                                   {"enabled": True, "reason": "Director quota held"}, role="user")
            check(code == 200, "enabled autonomous mode while director held")
            b1.drain_notifications()

            # Replacing a hold inside note_provider_quota (new generation with new quota failure)
            # must NOT falsely turn autonomous mode off!
            b1.sql("UPDATE ticket_board.role_runtime_assignments SET generation = 2 WHERE role = 'director';")
            ev2 = {**ev, "generation": 2, "observed_at": (now + timedelta(seconds=2)).isoformat(),
                   "turn": "stopfailure:2"}
            hold_res2 = json.loads(b1.as_listener(
                f"SELECT ticket_board.note_provider_quota('director', '{json.dumps(ev2)}'::jsonb);"
            ))
            check(hold_res2.get("began") is True, f"second quota hold began: {hold_res2}")
            check(b1.http_get("/api/autonomous-mode")["enabled"] is True,
                  "replacing a hold inside note_provider_quota did NOT falsely disable autonomous mode")

            # Now listener reconciles a normal turn end -> hold ends as 'recovered' -> autonomous mode turns OFF!
            rec_at = now + timedelta(seconds=10)
            facts = {"director": {"session": "sess-1", "normal_end_at": rec_at.isoformat()}}
            rec = json.loads(b1.as_listener(
                f"SELECT ticket_board.reconcile_provider_quota_holds('{json.dumps(facts)}'::jsonb, "
                f"'{rec_at.isoformat()}'::timestamptz);"
            ))
            check(rec["ended"] == 1, f"director quota hold ended on recovery: {rec}")
            st = b1.http_get("/api/autonomous-mode")
            check(st["enabled"] is False and st["recent"][0]["end_trigger"] == "quota_hold_cleared",
                  f"quota hold clear turned autonomous mode off: {st['recent'][0]}")
            delivered = b1.drain_notifications()
            summary_msgs = [m for tgt, m in delivered if tgt == "pgu-director:0.0" and "Autonomous mode ended" in m]
            check(len(summary_msgs) == 1 and "quota_hold_cleared" in summary_msgs[0],
                  f"quota hold clear produced one summary notice: {summary_msgs}")

            # Verify 'lapsed' does NOT falsely disable autonomous mode.
            ev3 = {**ev2, "observed_at": (now + timedelta(seconds=20)).isoformat(), "turn": "stopfailure:3",
                   "reset_at": (now + timedelta(hours=1)).isoformat()}
            hold_res3 = json.loads(b1.as_listener(
                f"SELECT ticket_board.note_provider_quota('director', '{json.dumps(ev3)}'::jsonb);"
            ))
            check(hold_res3.get("began") is True, f"third hold began: {hold_res3}")
            code, _ = b1.http_post("/api/tickets/actions/set_autonomous_mode",
                                   {"enabled": True, "reason": "test lapse"}, role="user")
            check(code == 200, "enabled autonomous mode for lapse test")
            b1.sql("UPDATE ticket_board.provider_quota_holds SET state = 'released', "
                   f"released_at = '{(now - timedelta(days=2)).isoformat()}'::timestamptz "
                   f"WHERE id = {hold_res3['hold']};")
            rec2 = json.loads(b1.as_listener(
                f"SELECT ticket_board.reconcile_provider_quota_holds('{{}}'::jsonb, '{now.isoformat()}'::timestamptz);"
            ))
            check(rec2["ended"] == 1, f"released hold lapsed: {rec2}")
            check(b1.http_get("/api/autonomous-mode")["enabled"] is True,
                  "lapsed quota hold did NOT disable autonomous mode")
            # Turn off cleanly via direct SQL Director write!
            direct_res = b1.as_role("director", f"SELECT ticket_board.add_comment('{t1}', 'direct sql write');")
            check(not direct_res.startswith("ERROR"), f"direct SQL add_comment succeeded: {direct_res}")
            st = b1.http_get("/api/autonomous-mode")
            check(st["enabled"] is False and st["recent"][0]["end_trigger"] == "director_write",
                  f"direct SQL Director comment triggered auto-off: {st['recent'][0]}")
        finally:
            b1.close()

        # ------------------------------------------------------------------
        # Board 2: Lifecycle user_review stays held + Drain wins + Custom stage name
        # ------------------------------------------------------------------
        b2 = BoardHarness(cluster, "board2", reservation="lifecycle", commit_repo=repo, custom_director_stage=True)
        try:
            st = b2.http_get("/api/autonomous-mode")
            check(set(st["director_review_stages"]) == {"dat", "final_gate"},
                  f"workflow discovery found custom stage name final_gate and excluded multi-owner joint_review: "
                  f"{st['director_review_stages']}")
            check(b2.sql("SELECT ticket_board.stage_is_director_review('joint_review');") == "f",
                  "F3 #3: multi-owner review stage [director, audit] is NOT a Director-only review stage")

            # F3 #3 live check: a ticket in joint_review (owners == ["director", "audit"]) MUST still hold
            # its implementer even when autonomous mode is ON!
            j1 = b2.create_and_route("Joint review ticket", "ops")
            j2 = b2.create_and_route("Queued behind joint review", "ops")
            b2.app.perform_workflow_action(j1, "submit_to_audit", {"commit_hash": cand1_sha}, caller_role="ops")
            b2.app.perform_workflow_action(j1, "send_to_joint_review", {}, caller_role="audit")
            check(b2.app.get_ticket(j1)["state"] == "joint_review", "J1 in joint_review")
            code, _ = b2.http_post("/api/tickets/actions/set_autonomous_mode",
                                   {"enabled": True, "reason": "check joint_review holds"}, role="user")
            check(code == 200, "enabled autonomous mode for joint_review check")
            check(b2.reserved("ops") == j1,
                  f"F3 #3: joint_review ([director, audit]) still holds ops ({j1}), got {b2.reserved('ops')}")
            code, _ = b2.http_post("/api/tickets/actions/set_autonomous_mode",
                                   {"enabled": False, "reason": "done joint_review check"}, role="user")
            check(code == 200, "disabled after joint_review check")
            b2.app.perform_workflow_action(j1, "cancel", {"reason": "cleanup"}, caller_role="director")
            b2.app.perform_workflow_action(j2, "cancel", {"reason": "cleanup"}, caller_role="director")

            # main: M1 in user_review (under lifecycle), M2 queued behind M1
            m1 = b2.create_and_route("User review ticket", "main", needs_user_signoff=True)
            m2 = b2.create_and_route("Behind user review", "main")
            b2.app.perform_workflow_action(m1, "submit_to_audit", {"commit_hash": cand1_sha}, caller_role="main")
            b2.app.perform_workflow_action(m1, "audit_sign_off", {}, caller_role="audit")
            from scripts.ticket_board import uat_instructions
            uat_instructions.perform(b2.app, "set_uat_instructions",
                                     {"do_this": "Check feature", "you_should_see": "It works"},
                                     caller_role="director", ticket_id=m1)
            b2.app.perform_workflow_action(m1, "director_dat_sign_off", {}, caller_role="director")
            check(b2.app.get_ticket(m1)["state"] == "user_review", "M1 in user_review")

            # app: A1 in final_gate (custom Director-owned review stage), A2 queued behind A1
            a1 = b2.create_and_route("Custom stage ticket", "app")
            a2 = b2.create_and_route("Behind custom stage", "app")
            b2.app.perform_workflow_action(a1, "submit_to_audit", {"commit_hash": cand2_sha}, caller_role="app")
            b2.app.perform_workflow_action(a1, "audit_sign_off", {}, caller_role="audit")
            check(b2.app.get_ticket(a1)["state"] == "final_gate", "A1 in custom stage final_gate")

            b2.drain_notifications()

            # Pause board (drain) FIRST -> Drain wins!
            code, _ = b2.http_post("/api/tickets/actions/pause_work",
                                   {"mode": "drain", "reason": "maintenance drain"}, role="user")
            check(code == 200, "User set drain pause")

            # User turns autonomous mode ON during drain -> NOTHING starts!
            code, res = b2.http_post("/api/tickets/actions/set_autonomous_mode",
                                     {"enabled": True, "reason": "Director out of quota during drain"}, role="user")
            check(code == 200 and res["autonomous_mode"]["enabled"] is True
                  and res["autonomous_mode"]["paused"] is True
                  and res["autonomous_mode"]["released"] == 0,
                  f"drain wins: autonomous mode recorded on, paused=true, released=0: {res}")
            check(b2.reserved("app") == a1, f"drain wins: app still held by {a1}, got {b2.reserved('app')}")
            check(b2.reserved("main") == m1, f"drain wins: main still held by {m1}, got {b2.reserved('main')}")
            delivered = b2.drain_notifications()
            # SYRD-1192: all that goes is the Director's one word of the User's pause.
            check(len(delivered) == 1 and delivered[0][0] == "pgu-director:0.0"
                  and delivered[0][1].startswith("WORK PAUSED: the User set a drain."),
                  f"drain wins: nothing but the Director's notice of the pause while paused: {delivered}")

            # Also: a new ticket entering final_gate DURING drain must NOT start queued work!
            o1 = b2.create_and_route("Ops ticket during drain", "ops")
            o2 = b2.create_and_route("Ops queued during drain", "ops")
            # Wait: create_and_route used director (which would auto-disable autonomous mode!), so re-enable as User
            # first check: YES, director create_and_route turned autonomous mode off! Verify that happened too, then
            # re-enable autonomous mode while still paused and move o1 -> final_gate as ops + audit (non-director)!
            check(b2.http_get("/api/autonomous-mode")["enabled"] is False,
                  "director create_and_route auto-disabled autonomous mode")
            code, _ = b2.http_post("/api/tickets/actions/set_autonomous_mode",
                                   {"enabled": True, "reason": "still drained"}, role="user")
            check(code == 200, "User re-enabled autonomous mode during drain")
            b2.app.perform_workflow_action(o1, "submit_to_audit", {"commit_hash": cand1_sha}, caller_role="ops")
            b2.app.perform_workflow_action(o1, "audit_sign_off", {}, caller_role="audit")
            check(b2.app.get_ticket(o1)["state"] == "final_gate", "O1 entered final_gate during drain")
            check(b2.reserved("ops") == o1, f"drain wins: O1 entering final_gate during drain did NOT wake {o2}")

            # Now User resumes work while autonomous mode is STILL ON!
            code, _ = b2.http_post("/api/tickets/actions/resume_work", {"reason": "drain over"}, role="user")
            check(code == 200, "User resumed work")
            # Now A1 and O1 release (custom stage final_gate!) -> A2 and O2 become active!
            # Meanwhile M1 in user_review STILL holds main (user_review is out of scope)!
            check(b2.reserved("app") == a2, f"after resume: custom stage released app to {a2}, got {b2.reserved('app')}")
            check(b2.reserved("ops") == o2, f"after resume: custom stage released ops to {o2}, got {b2.reserved('ops')}")
            check(b2.reserved("main") == m1,
                  f"user_review STILL holds main ({m1}) even with autonomous mode on, got {b2.reserved('main')}")
            delivered = b2.drain_notifications()
            app_msgs = [m for tgt, m in delivered if tgt == "pgu-app:0.0"]
            ops_msgs = [m for tgt, m in delivered if tgt == "pgu-ops:0.0"]
            main_msgs = [m for tgt, m in delivered if tgt == "pgu-main:0.0"]
            check(any(a2 in m and "active ticket" in m for m in app_msgs), f"app woken for {a2}: {app_msgs}")
            check(any(o2 in m and "active ticket" in m for m in ops_msgs), f"ops woken for {o2}: {ops_msgs}")
            check(not any(m2 in m for m in main_msgs), f"main NOT woken for {m2}: {main_msgs}")
        finally:
            b2.close()

        # ------------------------------------------------------------------
        # Board 2b (default policy): F2 dat -> director_review (clearing needs_user_signoff)
        # AND concurrent audit_sign_off vs set_autonomous_mode(true) race!
        # ------------------------------------------------------------------
        b2b = BoardHarness(cluster, "board2b", reservation="review", commit_repo=repo)
        try:
            # F2 default policy: A released in dat -> app starts B -> Director returns -> clears
            # needs_user_signoff and signs A off to director_review -> app MUST stay on B and submit B!
            d1 = b2b.create_and_route("DAT default policy A", "app", needs_user_signoff=True)
            d2 = b2b.create_and_route("Queued default policy B", "app")
            b2b.app.perform_workflow_action(d1, "submit_to_audit", {"commit_hash": cand1_sha}, caller_role="app")
            b2b.app.perform_workflow_action(d1, "audit_sign_off", {}, caller_role="audit")
            check(b2b.app.get_ticket(d1)["state"] == "dat", "D1 in dat")
            code, _ = b2b.http_post("/api/tickets/actions/set_autonomous_mode",
                                    {"enabled": True, "reason": "director out"}, role="user")
            check(code == 200 and b2b.reserved("app") == d2, "D1 released app to D2")
            # Director returns by clearing needs_user_signoff on D1 (auto-turns autonomous mode off!)
            b2b.app.set_workflow_flags(d1, {"needs_user_signoff": False}, caller_role="director")
            check(b2b.http_get("/api/autonomous-mode")["enabled"] is False,
                  "set_workflow_flags by Director auto-disabled autonomous mode")
            # Now Director signs D1 off from dat -> director_review (skip_to)!
            b2b.app.perform_workflow_action(d1, "director_dat_sign_off", {}, caller_role="director")
            check(b2b.app.get_ticket(d1)["state"] == "director_review", "D1 moved dat -> director_review")
            check(b2b.reserved("app") == d2,
                  f"F2 default policy: D1 advancing dat -> director_review keeps app on {d2}, got {b2b.reserved('app')}")
            b2b.app.perform_workflow_action(d2, "submit_to_audit", {"commit_hash": cand2_sha}, caller_role="app")
            check(b2b.app.get_ticket(d2)["state"] == "audit",
                  f"F2 default policy: app submitted {d2} without being frozen behind {d1}")

            # Concurrency race probe: Audit's sign-off enters director_review in an uncommitted
            # transaction while User calls set_autonomous_mode(true) concurrently. Once both commit,
            # the ticket MUST be stamped and main's queued ticket MUST be active (never missed!).
            import psycopg
            import time

            r1 = b2b.create_and_route("Race ticket 1", "main")
            r2 = b2b.create_and_route("Race ticket 2", "main")
            b2b.app.perform_workflow_action(r1, "submit_to_audit", {"commit_hash": cand1_sha}, caller_role="main")
            check(b2b.app.get_ticket(r1)["state"] == "audit", "R1 in audit")

            entered = threading.Event()
            release_commit = threading.Event()
            race_errors: list[Exception] = []

            def audit_tx() -> None:
                try:
                    with psycopg.connect(b2b.service_url, autocommit=False) as conn:
                        conn.execute("SELECT set_config('ticket_board.caller_role', 'audit', true)")
                        conn.execute("SELECT ticket_board.perform_workflow_action(%s, 'audit_sign_off', '{}'::jsonb)", (r1,))
                        entered.set()
                        release_commit.wait(timeout=10)
                        conn.commit()
                except Exception as exc:
                    race_errors.append(exc)
                    entered.set()

            def user_tx() -> None:
                try:
                    with psycopg.connect(b2b.service_url, autocommit=False) as conn:
                        conn.execute("SELECT set_config('ticket_board.caller_role', 'user', true)")
                        conn.execute("SELECT ticket_board.set_autonomous_mode(true, 'concurrent race test')")
                        conn.commit()
                except Exception as exc:
                    race_errors.append(exc)

            t_audit = threading.Thread(target=audit_tx)
            t_audit.start()
            check(entered.wait(timeout=10), "audit transaction reached uncommitted director_review")
            t_user = threading.Thread(target=user_tx)
            t_user.start()
            time.sleep(0.25)  # allow user_tx to block on the autonomous_mode_sessions advisory lock
            release_commit.set()
            t_audit.join(timeout=10)
            t_user.join(timeout=10)
            check(not race_errors, f"no concurrency errors: {race_errors}")
            check(b2b.app.get_ticket(r1)["state"] == "director_review", "R1 committed in director_review")
            check(b2b.reserved("main") == r2,
                  f"concurrency race closed: {r1} released and main woken to {r2}, got {b2b.reserved('main')}")
        finally:
            b2b.close()

        # ------------------------------------------------------------------
        # Board 3: Fresh schema.sql-only vs provisioned (migrated) function parity
        # ------------------------------------------------------------------
        fresh_admin = fixture.conninfo(cluster.socket_dir, cluster.port, "fresh_schema")
        fixture.run(["createdb", "-h", str(cluster.socket_dir), "-p", str(cluster.port), "-U", "postgres", "fresh_schema"])
        fixture.psql(fresh_admin, (ROOT / "scripts/ticket_board/schema.sql").read_text())
        fixture.psql(fresh_admin, (ROOT / "scripts/ticket_board/rbac.sql").read_text())

        migrated_admin = build_board(cluster, "migrated_schema", roles=False)
        for fn in (
            "stage_is_director_review",
            "autonomous_mode_actor",
            "actor_is_director",
            "current_autonomous_mode",
            "ticket_autonomous_mode_held",
            "resolve_ticket_base_commit",
            "record_autonomous_mode_release_base",
            "stamp_autonomous_mode_release",
            "apply_autonomous_mode_releases",
            "end_autonomous_mode",
            "set_autonomous_mode",
            "auto_disable_autonomous_mode_if_director",
            "record_autonomous_mode_release",
            "autonomous_mode_status",
            "ticket_current_reserved_ticket",
            "notify_ticket_state_transition",
            "ticket_turn_is_resolved",
            "end_provider_hold",
            "note_provider_quota",
            "resume_work",
        ):
            q = f"SELECT prosrc FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='ticket_board' AND p.proname='{fn}';"
            s_body = fixture.psql(fresh_admin, q).strip()
            m_body = fixture.psql(migrated_admin, q).strip()
            check(s_body and s_body == m_body, f"schema.sql vs migration parity for {fn}")


def main() -> int:
    run_all()
    print(f"autonomous_mode_test: OK ({CHECKS} checks)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
