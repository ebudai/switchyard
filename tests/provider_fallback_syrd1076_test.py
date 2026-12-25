#!/usr/bin/env python3
"""SYRD-1076: ranked fallback return-to-primary handover, Codex unended restore, and ranked hold message."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

from tmux_bus_isolation import isolate_tmux_bus  # noqa: E402

isolate_tmux_bus()
os.environ.pop("TICKET_BOARD_PROJECT", None)

import psycopg  # noqa: E402
import ticket_board_write_api_test as fixture  # noqa: E402
from assigned_implementation_queue_test import build_board, workflow  # noqa: E402
from scripts import provider_fallback_switch, role_restart, team_launcher  # noqa: E402
from scripts.ticket_board import (  # noqa: E402
    agy_usage,
    notify_listener as nl,
    provider_fallback,
    quota_hold,
    server as srv_mod,
)
from temporary_cluster import temporary_cluster  # noqa: E402

CHECKS = 0


def check(cond: bool, msg: str) -> None:
    global CHECKS
    CHECKS += 1
    assert cond, msg


def test_ranked_agy_usage_hold_message() -> None:
    """Ranked roles report when their agy fallback is also out, matching model-form fallbacks."""
    reading = agy_usage.UsageReading(
        ok=True,
        read_at=1000.0,
        allowances={
            "gemini": agy_usage.AllowanceStatus(allowance="gemini", out=True, reset_at=1700000000.0),
            "claude": agy_usage.AllowanceStatus(allowance="claude", out=True, reset_at=1700003600.0),
        },
    )
    listener_agy_only = SimpleNamespace(
        workflow={
            "provider_ranking": ["agy-gemini", "agy-claude"],
            "roles": [{"name": "main", "fallbacks": "ranked"}],
        }
    )
    msg1 = quota_hold._agy_usage_message(listener_agy_only, "main", "gemini", reading)
    check("fallback claude on agy also out" in msg1, f"ranked agy-only must note fallback claude also out: {msg1!r}")

    listener_excluded = SimpleNamespace(
        workflow={
            "roles": [{"name": "main", "fallbacks": {"mode": "ranked", "exclude": ["claude", "codex"]}}],
        }
    )
    msg2 = quota_hold._agy_usage_message(listener_excluded, "main", "gemini", reading)
    check("fallback claude on agy also out" in msg2, f"ranked excluding non-agy must note claude also out: {msg2!r}")

    listener_with_non_agy = SimpleNamespace(
        workflow={
            "roles": [{"name": "main", "fallbacks": "ranked"}],
        }
    )
    msg3 = quota_hold._agy_usage_message(listener_with_non_agy, "main", "gemini", reading)
    check("also out" not in msg3, f"ranked with non-agy fallback available must stay concise: {msg3!r}")


def test_codex_unended_restore() -> None:
    """SYRD-1076: switch_role(action='restore') succeeds when codex is in CODEX_UNENDED state."""
    with tempfile.TemporaryDirectory(prefix="syrd1076-codex-") as raw_tmp:
        tmp = Path(raw_tmp)
        state_dir = tmp / "pane-state"
        state_dir.mkdir()
        role_cfg = team_launcher.RoleConfig(
            role="main",
            slot=1,
            detached=False,
            tmux_session="syrd1076-main",
            target="syrd1076-main:0.0",
            workdir=str(tmp),
            cli=["agy"],
            model="gemini-4-neon-low",
            model_arg="--model",
            effort="",
            yolo=True,
            extra_args=[],
            env={},
            unset_env=(),
            resume_mode="flag",
            resume_flag="",
            resume_subcommand="",
            fresh_session_per_ticket=True,
            live_commands=(),
        )
        cfg = SimpleNamespace(
            project="syrd1076",
            board_url="http://127.0.0.1:1",
            run_as_user="",
            role_state_isolation=False,
            session_dir=tmp / "sessions",
            roles=[role_cfg],
            lock_dir=tmp / "locks",
        )
        (tmp / "locks").mkdir()
        # Write a CODEX_UNENDED hook state (busy / codex.UserPromptSubmit)
        store = nl.PaneHookStateStore(state_dir)
        store.write(role_cfg.target, "busy", source="codex.UserPromptSubmit")
        orig_board_facts = role_restart.board_facts
        orig_get = role_restart._get
        orig_preflight = role_restart.launch_preflight
        orig_await = role_restart._await_registration
        orig_reconn = role_restart.reconnect_slots
        orig_pane_pid = team_launcher.pane_pid_for_role
        launched: list[Any] = []
        try:
            role_restart.board_facts = lambda *_a, **_kw: {
                "declared": {"name": "main", "active": True, "ephemeral": True, "runtime": "agy"},
                "leases": [],
                "registration": {"runtime": "codex", "process_pid": None, "process_start_time": None},
                "workflow": {},
            }
            role_restart._get = lambda *_a, **_kw: {"active": [{"role": "main", "primary_hold_cleared": True}]}
            role_restart.launch_preflight = lambda *_a, **_kw: []
            role_restart._await_registration = lambda *_a, **_kw: {"process_pid": 99999}
            role_restart.reconnect_slots = lambda *_a, **_kw: None
            team_launcher.pane_pid_for_role = lambda *_a, **_kw: None

            def fake_ensure(target_role: Any, **_kw: Any) -> int:
                launched.append(target_role)
                return 0

            ans = provider_fallback_switch.switch_role(
                cfg,
                config_path=tmp / "config.json",
                role_name="main",
                action="restore",
                ensure=fake_ensure,
                pane_state_dir=state_dir,
            )
            check(ans.get("status") == "restored", f"restore from CODEX_UNENDED must succeed, got {ans}")
            check(len(launched) == 1 and launched[0].cli == ["agy"] and launched[0].model == "gemini-4-neon-low",
                  f"restore must launch primary agy/gemini-4-neon-low, got {launched}")
        finally:
            role_restart.board_facts = orig_board_facts
            role_restart._get = orig_get
            role_restart.launch_preflight = orig_preflight
            role_restart._await_registration = orig_await
            role_restart.reconnect_slots = orig_reconn
            team_launcher.pane_pid_for_role = orig_pane_pid


def test_mid_ticket_return_to_primary_handover(older_notice: str = "") -> None:
    """SYRD-1076: returning to primary mid-ticket ends hold, clears session, records primary, queues 1 handover.

    With `older_notice` already queued for the ticket, that one stays the only message: no second is queued.
    It is parked by the quota hold just after the hold has ended, so only the return itself can release it.
    """
    with tempfile.TemporaryDirectory(prefix="syrd1076-e2e-") as raw_tmp:
        tmp = Path(raw_tmp)
        with temporary_cluster(prefix="syrd1076-e2e-", shutdown="immediate") as cluster:
            admin_dsn = build_board(fixture, cluster, ROOT, "syrd1076e2e")
            service_dsn = fixture.conninfo(cluster.socket_dir, cluster.port, "syrd1076e2e", user="ticket_board_service")
            listener_dsn = fixture.conninfo(cluster.socket_dir, cluster.port, "syrd1076e2e", user="ticket_board_listener")
            wf = workflow(ROOT)
            wf["provider_ranking"] = ["agy-gemini", "claude", "codex", "agy-claude"]
            for r in wf["roles"]:
                if r["name"] == "main":
                    r["ephemeral"] = True
                    r["runtime"] = "agy"
                    r["fallbacks"] = "ranked"
                elif r["name"] == "audit":
                    r["ephemeral"] = True
                    r["runtime"] = "claude"
                    r["fallbacks"] = "ranked"
                    r["fallback_level"] = 3
            app = srv_mod.TicketBoardApp(tmp, tmp, tmp, database_url=service_dsn, project=wf["project"])
            app.apply_workflow(wf, expected_revision=0, dry_run=False, caller_role="director")

            # Create an in-progress ticket assigned to main with complexity 1
            created = app.create_ticket(
                title="SYRD-1076 mid-ticket return",
                body="body",
                assignee="director",
                state="analysis",
                screenshot=None,
                needs_user_signoff=False,
                caller_role="director",
            )
            tid = created["id"]
            app.perform_workflow_action(tid, "route", {"assignee": "main"}, caller_role="director")
            with psycopg.connect(admin_dsn, autocommit=True) as aconn:
                aconn.execute(
                    "INSERT INTO ticket_board.ticket_complexity (ticket_id, complexity, reason, set_by) "
                    "VALUES (%s, 1, 'simple', 'director')",
                    (tid,),
                )

            with psycopg.connect(admin_dsn, autocommit=True) as aconn, psycopg.connect(listener_dsn, autocommit=True) as lconn:
                # Register main on claude (fallback) and audit on codex (so agy-gemini is not demoted)
                for role, rt, pid in (("main", "claude", 51001), ("audit", "codex", 51002)):
                    aconn.execute(
                        "INSERT INTO ticket_board.role_runtime_assignments "
                        "(role, runtime, actual_target, worktree, session_dir, process_pid, process_start_time, process_uid, generation) "
                        "VALUES (%s, %s, %s, %s, %s, %s, 1000, 1000, 1) "
                        "ON CONFLICT (role) DO UPDATE SET runtime = EXCLUDED.runtime, generation = EXCLUDED.generation + 1, process_pid = EXCLUDED.process_pid",
                        (role, rt, f"syrd1076-{role}:0.0", str(tmp), str(tmp), pid),
                    )
                # Put main on active fallback claude (primary agy / gemini-4-neon-low, hold already expired)
                lconn.execute(
                    "SELECT ticket_board.record_role_fallback_switch("
                    "'main', 1, 'agy', 'gemini-4-neon-low', 'agy', 'gemini-4-neon-low', "
                    "'claude', 'claude-haiku-5-5', 'high', NULL, clock_timestamp() - interval '1 minute', 'provider_quota_hold', 1, 'ticket_complexity')"
                )
                # Clear any notifications from the initial setup switch
                aconn.execute("DELETE FROM ticket_board.ticket_notification_queue WHERE target_role = 'main'")
                # main has been on the ticket there for an hour: the clear on record is that conversation's.
                aconn.execute(
                    "INSERT INTO ticket_board.ticket_role_session_clears (ticket_id, role, cleared_at) "
                    "VALUES (%s, 'main', clock_timestamp() - interval '1 hour')", (tid,))
                # An old conversation record for main. Added after the setup switch, which deletes any it finds.
                aconn.execute(
                    "INSERT INTO ticket_board.ticket_role_contexts (ticket_id, role, runtime, session_id, state) "
                    "VALUES (%s, 'main', 'claude', '11111111-1111-1111-1111-111111111111', 'bound')",
                    (tid,),
                )
                if older_notice:
                    aconn.execute(
                        "SELECT ticket_board.enqueue_notification(%s, 'transition', 'main', %s, %s::jsonb, %s)",
                        (tid, older_notice, json.dumps({"id": tid, "target_role": "main"}), f"syrd1076-older:{tid}"),
                    )

                # Now hold main's fallback (claude); primary (agy) is free!
                deadline = datetime.now(timezone.utc) + timedelta(minutes=30)
                aconn.execute(
                    "INSERT INTO ticket_board.provider_quota_holds (role, runtime, generation, state, deadline, reset_at, evidence, evidence_at) "
                    "VALUES ('main', 'claude', 1, 'held', %s, %s, %s::jsonb, clock_timestamp())",
                    (deadline, deadline, json.dumps({"runtime": "claude", "source": "test", "message": "claude out"})),
                )

                # Build minimal listener + gate
                gate = SimpleNamespace(
                    role_targets={"main": "syrd1076-main:0.0", "audit": "syrd1076-audit:0.0"},
                    state_store=SimpleNamespace(read=lambda _t: SimpleNamespace(state="idle", source="test")),
                )
                switches: list[dict[str, Any]] = []

                def fake_start(listener_arg: Any, conn_arg: Any, meta: dict[str, Any], **_kw: Any) -> bool:
                    switches.append(dict(meta))
                    if older_notice:
                        # The new process ends the hold ('replaced'); the listener, which asked about the hold
                        # before that, parks the notice it had in hand until the old deadline.
                        aconn.execute(
                            "SELECT ticket_board.end_provider_hold(id, 'replaced') "
                            "FROM ticket_board.provider_quota_holds WHERE role = 'main'"
                        )
                        lconn.execute(
                            "SELECT ticket_board.requeue_notification(id, interval '30 minutes', %s) "
                            "FROM ticket_board.ticket_notification_queue WHERE dedupe_key = %s",
                            (f"{quota_hold.HOLD_ERROR} until {deadline.isoformat()}", f"syrd1076-older:{tid}"),
                        )
                    # Simulate switch_role succeeding and registering main back on primary agy
                    aconn.execute(
                        "UPDATE ticket_board.role_runtime_assignments SET runtime = 'agy', generation = generation + 1 WHERE role = 'main'"
                    )
                    provider_fallback._apply_switch_result(
                        listener_arg, conn_arg, meta, {"status": "restored", "role": meta["role"]},
                    )
                    return True

                listener = SimpleNamespace(
                    workflow=wf,
                    activity_gate=SimpleNamespace(__self__=gate),
                    logger=SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None),
                    refresh_workflow=lambda _c: None,
                    ranked_available_models={"agy-gemini": ["gemini-4-neon-low"], "claude": ["claude-haiku-5-5"]},
                )
                orig_start = provider_fallback._start_switch
                orig_safe = provider_fallback._pane_is_safe_to_switch
                try:
                    provider_fallback._start_switch = fake_start
                    provider_fallback._pane_is_safe_to_switch = lambda *_a, **_kw: True
                    n = provider_fallback.run(listener, lconn, environ={"TICKET_BOARD_PROCESS_AUTHORITY": "1"}, clock=lambda: 1000.0)
                finally:
                    provider_fallback._start_switch = orig_start
                    provider_fallback._pane_is_safe_to_switch = orig_safe

                check(n == 1 and len(switches) == 1, f"expected 1 restore action, got n={n}, switches={switches}")
                check(switches[0]["action"] == "restore" and switches[0].get("handover") is True,
                      f"expected restore with handover=True, got {switches[0]}")

                # Verify:
                # 1. main's own hold was ended
                open_holds = aconn.execute(
                    "SELECT count(*) FROM ticket_board.provider_quota_holds WHERE role = 'main' AND state IN ('held', 'released')"
                ).fetchone()[0]
                check(open_holds == 0, f"main's quota hold must be ended on return to primary, got {open_holds}")

                # 2. old conversation context cleared
                old_ctx = aconn.execute(
                    "SELECT count(*) FROM ticket_board.ticket_role_contexts WHERE ticket_id = %s AND role = 'main'", (tid,)
                ).fetchone()[0]
                check(old_ctx == 0, f"old ticket_role_contexts must be cleared, got {old_ctx}")

                # 3. ticket marked for a fresh session
                clears = aconn.execute(
                    "SELECT count(*) FROM ticket_board.ticket_role_session_clears WHERE ticket_id = %s AND role = 'main' "
                    "AND cleared_at > clock_timestamp() - interval '30 minutes'", (tid,)
                ).fetchone()[0]
                check(clears == 1, f"ticket_role_session_clears must be marked for main, got {clears}")

                # 4. ticket_role_sessions recorded on primary (agy / gemini-4-neon-low)
                sess = aconn.execute(
                    "SELECT runtime::text, model::text FROM ticket_board.ticket_role_sessions WHERE ticket_id = %s AND role = 'main' ORDER BY id DESC LIMIT 1",
                    (tid,),
                ).fetchone()
                sess_str = tuple(v.decode("utf-8") if isinstance(v, (bytes, bytearray)) else v for v in (sess or ()))
                check(sess_str == ("agy", "gemini-4-neon-low"), f"session must be recorded on primary, got {sess_str}")

                # 5. exactly one "continues here on its primary (...)" message queued for main
                queued = aconn.execute(
                    "SELECT message::text FROM ticket_board.ticket_notification_queue WHERE ticket_id = %s AND target_role = 'main' AND dead_lettered_at IS NULL",
                    (tid,),
                ).fetchall()
                check(len(queued) == 1, f"expected exactly 1 handover message queued for main, got {queued}")
                msg = queued[0][0].decode("utf-8") if isinstance(queued[0][0], (bytes, bytearray)) else queued[0][0]
                if older_notice:
                    check(msg == older_notice, f"the notice already queued must stay the only one, got {msg!r}")
                    due = aconn.execute(
                        "SELECT next_attempt_at <= clock_timestamp() FROM ticket_board.ticket_notification_queue "
                        "WHERE dedupe_key = %s",
                        (f"syrd1076-older:{tid}",),
                    ).fetchone()[0]
                    check(due, "the return must release the notice the quota hold parked")
                else:
                    check("continues here on its primary (agy / gemini-4-neon-low)" in msg,
                          f"unexpected handover message: {msg!r}")


def main() -> int:
    test_ranked_agy_usage_hold_message()
    test_codex_unended_restore()
    test_mid_ticket_return_to_primary_handover()
    test_mid_ticket_return_to_primary_handover(older_notice="an older notice still queued for this ticket")
    print(f"OK: SYRD-1076 ranked fallback follow-up suite ({CHECKS} checks passed)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
