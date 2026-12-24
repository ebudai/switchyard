#!/usr/bin/env python3
"""SYRD-1037: Router complexity catalog, PostgreSQL FTS similar cases, hand-off provenance, and canary A/B.

Covers every requirement from SYRD-1037:
* Searchable catalog of decisions and surprises in PostgreSQL (`GET /api/complexity-catalog` and
  `ticket-board-read complexity-catalog`), backed by PostgreSQL FTS over title and body (no new deps).
* At most 5 similar past cases attached to Router's hand-off and `routing.similar_cases`, chosen by
  similarity to the current ticket, NEVER by recency.
* Surprises first (`too_low` from Audit raise / `too_low` verdict / reasoning kick-back; `too_high`
  from Audit `too_high` verdict or first-pass low-token estimate); confirmed fits shown ONLY when
  no surprise is similar enough.
* Label, not choice: Router's `similar_cases` and hand-off text show `needed <level>`, direction,
  estimate marker for low-token inference, and Audit's one-line reason — never Router's original pick.
* Raised-then-signed-off ticket remains a `too_low` surprise with the raise reason (not downgraded to `fit`).
* Exact `shown_cases` and `past_cases_enabled` recorded on each `router_decisions` row (both
  `router_assign` and `router_return`), snapshotted at listener hand-off.
* `past_cases_enabled` toggle via `set-complexity-config --past-cases/--no-past-cases`.
* `scripts/router_canary.py` running with and without past cases (`--past-cases off/on`) and
  `compare` reporting whether past cases improved first-pass rate or token use.
* RBAC: `record_router_handoff_cases` is listener-only.

SYRD-1069: a failed similar-case lookup logs one warning and leaves Router's notice unchanged. A ticket whose
implementer tokens are only partly recorded counts no tokens, on the board's report and in the canary's.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import tempfile
import threading
import urllib.parse
import urllib.request
from pathlib import Path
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
from scripts import router_canary  # noqa: E402
from scripts.ticket_board import (  # noqa: E402
    notification_session_clear as nsc,
    read_client,
    router_setup,
    ticket_complexity as tc,
    write_client,
)
from temporary_cluster import temporary_cluster  # noqa: E402

CHECKS = 0
ORIGIN_MAIN = subprocess.check_output(["git", "rev-parse", "origin/main"], cwd=ROOT, text=True).strip()


def check(cond: object, msg: object) -> None:
    global CHECKS
    assert cond, msg
    CHECKS += 1


def _get_json(url: str) -> Any:
    with urllib.request.urlopen(url, timeout=5) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _workflow_with_router() -> dict[str, Any]:
    doc = workflow(ROOT)
    doc = router_setup.with_router(doc, runtime="claude", template_role="main")
    for role in doc["roles"]:
        if role["name"] == "main":
            role["runtime"] = "claude"
            role["ephemeral"] = True
        elif role["name"] == "audit":
            role["runtime"] = "claude"
            role["ephemeral"] = True
    return doc


def _create_and_route(director: write_client.TicketBoardWriteClient, title: str, body: str) -> str:
    created = director.create_ticket(title=title, body=body, state="analysis", assignee="director")
    tid = str((created.get("ticket") or created)["id"])
    director.route(tid, state="in_progress")
    return tid


def _router_assign(
    router_w: write_client.TicketBoardWriteClient,
    reader: read_client.TicketBoardReadClient,
    tid: str,
    assignee: str = "main",
    complexity: int | None = 2,
    complexity_reason: str = "moderate cross-module change",
) -> dict[str, Any]:
    t = reader.get_ticket(tid)
    rev = str((t.get("routing") or {}).get("revision") or "")
    return router_w.router_assign(
        tid,
        assignee=assignee,
        revision=rev,
        complexity=complexity,
        complexity_reason=complexity_reason,
    )


def _complete_ticket(
    main_w: write_client.TicketBoardWriteClient,
    audit_w: write_client.TicketBoardWriteClient,
    director_w: write_client.TicketBoardWriteClient,
    tid: str,
    *,
    needed_complexity: int | None = None,
    needed_reason: str = "",
    signoff_text: str = "Verified cleanly.",
) -> None:
    main_w.submit_to_audit_without_commit(tid, reason="Test implementation complete.")
    audit_w.audit_sign_off(
        tid,
        text=signoff_text,
        needed_complexity=needed_complexity,
        needed_complexity_reason=needed_reason, problems=0, review_effort="normal",
    )
    director_w.mark_done(tid)


def _record_tokens(
    listener_dsn: str,
    tid: str,
    total_tokens: int,
    *,
    role: str = "main",
    round_no: int = 1,
    complexity: int | None = 3,
) -> None:
    with psycopg.connect(listener_dsn, autocommit=True) as conn:
        conn.execute(
            "SELECT ticket_board.record_ticket_token_usage("
            "%s, %s, %s, 'in_progress', 'claude', 'claude-opus-5-5', 'high', %s, %s, "
            "%s, 0, 0, %s, 0, %s, '', 'transcript')",
            (tid, role, round_no, complexity, f"sess-{tid}-{round_no}",
             int(total_tokens * 0.7), int(total_tokens * 0.3), total_tokens),
        )


class _Records(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def _similarities(admin_dsn: str, probe: str, ticket_ids: list[str]) -> dict[str, float]:
    """The score router_similar_cases gives each catalogued ticket against `probe`, before its floor."""
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        return {
            (k.decode() if isinstance(k, (bytes, bytearray)) else str(k)): float(v)
            for k, v in conn.execute(
                "WITH q AS (SELECT ticket_board.complexity_fts_query(t.title, t.body) AS tsq "
                "           FROM ticket_board.tickets t WHERE t.id = %s) "
                "SELECT e.ticket_id, ts_rank_cd('{0.1,0.2,0.4,1.0}'::real[], e.doc_tsv, q.tsq, 34)::double precision "
                "  FROM ticket_board.complexity_catalog_entries() e, q "
                " WHERE e.ticket_id = ANY(%s)",
                (probe, ticket_ids),
            ).fetchall()
        }


def _past_case_token_totals(url: str) -> tuple[int, int, int]:
    groups = _get_json(f"{url}/api/complexity-report")["past_cases"].values()
    return tuple(sum(g[k] for g in groups) for k in ("tickets", "tickets_with_tokens", "total_tokens"))


def test_end_to_end() -> None:
    with temporary_cluster(prefix="syrd1037-pg-") as cluster:
        with tempfile.TemporaryDirectory(prefix="syrd1037-test-") as tmp:
            build_board(fixture, cluster, ROOT, "board")
            service_dsn = fixture.conninfo(cluster.socket_dir, cluster.port, "board", fixture.SERVICE_ROLE)
            listener_dsn = fixture.conninfo(cluster.socket_dir, cluster.port, "board", "ticket_board_listener")
            app = fixture.TicketBoardApp(
                cluster.root / "frames", cluster.root / "assets",
                project="pgu", ticket_prefix="PGU", database_url=service_dsn,
            )
            srv = fixture.TicketBoardServer(("127.0.0.1", 0), app, director_notifier=fixture.QuietNotifier())
            fixture.TEST_WRITE_TOKEN = srv.write_token
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            url = f"http://127.0.0.1:{srv.server_port}"
            app.apply_workflow(_workflow_with_router(), expected_revision=0, dry_run=False, caller_role="director")
            live_pids: set[tuple[int, int]] = set()
            app.runtime_process_live = staticmethod(lambda pid, start: (int(pid), int(start)) in live_pids)

            def reg(role_name: str, rt: str, pid: int) -> None:
                live_pids.add((pid, 100))
                app.register_runtime_assignment(
                    role=role_name, runtime=rt, target=f"pgu-{role_name}:0.0",
                    worktree=str(tmp), session_dir=str(Path(tmp) / "sess"),
                    process_pid=pid, process_start_time=100, process_uid=os.getuid(),
                    expected_generation=0,
                )

            reg("director", "claude", 3001)
            reg("router", "claude", 3002)
            reg("main", "claude", 3003)
            reg("audit", "claude", 3005)
            try:
                reader = read_client.TicketBoardReadClient(url)
                director_w = write_client.TicketBoardWriteClient(url, "director", socket_disabled=True, write_token=srv.write_token)
                router_w = write_client.TicketBoardWriteClient(url, "router", socket_disabled=True, write_token=srv.write_token)
                main_w = write_client.TicketBoardWriteClient(url, "main", socket_disabled=True, write_token=srv.write_token)
                audit_w = write_client.TicketBoardWriteClient(url, "audit", socket_disabled=True, write_token=srv.write_token)

                # 1. Seed a rich catalog of past outcomes:
                # (a) 6 similar config-rename surprises (to test max-5 cap & label-not-choice)
                rename_ids: list[str] = []
                for idx in range(1, 7):
                    tid = _create_and_route(
                        director_w,
                        f"Rename config key alpha_{idx} across settings",
                        f"Mechanical rename of config key alpha_{idx} in settings loader and defaults.",
                    )
                    _router_assign(router_w, reader, tid, complexity=3, complexity_reason="many files touched")
                    _complete_ticket(
                        main_w, audit_w, director_w, tid,
                        needed_complexity=1,
                        needed_reason=f"mechanical config key rename #{idx}, no logic",
                    )
                    rename_ids.append(tid)

                # (b) A confirmed fit on config rename (should NOT appear when surprises are similar enough!)
                fit_rename = _create_and_route(
                    director_w,
                    "Rename config key beta in settings",
                    "Mechanical rename of config key beta in settings loader.",
                )
                _router_assign(router_w, reader, fit_rename, complexity=1, complexity_reason="mechanical rename")
                _complete_ticket(
                    main_w, audit_w, director_w, fit_rename,
                    needed_complexity=1,
                    needed_reason="confirmed mechanical rename",
                )

                # (c) A raised-then-signed-off locking ticket: Router picks 1, Audit kicks back & raises to 3,
                #     then signs off as needed 3 -> MUST stay a too_low surprise (not downgraded to fit)!
                lock_tid = _create_and_route(
                    director_w,
                    "Fix mutex deadlock in scheduler queue",
                    "Concurrent workers race on scheduler lock acquisition causing intermittent deadlock.",
                )
                _router_assign(router_w, reader, lock_tid, complexity=1, complexity_reason="small diff")
                main_w.submit_to_audit_without_commit(lock_tid, reason="Initial attempt.")
                audit_w.audit_kick_back(
                    lock_tid,
                    reason="Missed lock ordering invariant under concurrent cancellation.",
                    needed_complexity=3,
                    raise_complexity=True,
                    raise_complexity_reason="subtle locking order race needs level 3 reasoning", problems=0, review_effort="normal",
                )
                # Rework & sign off at level 2 (raised from 1->2), Audit notes it actually needed 3:
                _complete_ticket(
                    main_w, audit_w, director_w, lock_tid,
                    needed_complexity=3,
                    needed_reason="locking race invariant verified",
                )

                # (d) A confirmed fit on a unique topic ("telemetry histogram") with NO similar surprise:
                fit_unique = _create_and_route(
                    director_w,
                    "Add telemetry histogram bucket export",
                    "Export prometheus telemetry histogram buckets from metrics endpoint.",
                )
                _router_assign(router_w, reader, fit_unique, complexity=2, complexity_reason="cross-module wiring")
                _complete_ticket(
                    main_w, audit_w, director_w, fit_unique,
                    needed_complexity=2,
                    needed_reason="straightforward metrics endpoint and exporter wiring",
                )

                # (e) Low-token first-pass inference: 3 normal level-3 tickets (40k, 50k, 60k -> median 50k)
                #     and 1 level-3 ticket with NO Audit verdict that passed first time with 8k tokens (<= 25k).
                for idx, tok in enumerate((40000, 50000, 60000), start=1):
                    t_norm = _create_and_route(
                        director_w,
                        f"Protocol state machine transition {idx}",
                        f"Implement protocol state machine transition {idx} with retry invariants.",
                    )
                    _router_assign(router_w, reader, t_norm, complexity=3, complexity_reason="protocol invariants")
                    _record_tokens(listener_dsn, t_norm, tok, complexity=3)
                    _complete_ticket(main_w, audit_w, director_w, t_norm, needed_complexity=None)

                low_tok_tid = _create_and_route(
                    director_w,
                    "Update banner palette hex constant",
                    "Change the hexadecimal color constant for the dashboard banner palette.",
                )
                _router_assign(router_w, reader, low_tok_tid, complexity=3, complexity_reason="uncertain UI impact")
                _record_tokens(listener_dsn, low_tok_tid, 8000, complexity=3)
                _complete_ticket(main_w, audit_w, director_w, low_tok_tid, needed_complexity=None)

                # (f) Most recent surprise on a totally unrelated topic ("quantum widget"):
                recent_unrelated = _create_and_route(
                    director_w,
                    "Quantum widget flux capacitor calibration",
                    "Recalibrate quantum widget flux capacitor harmonic oscillator.",
                )
                _router_assign(router_w, reader, recent_unrelated, complexity=1, complexity_reason="looks easy")
                _complete_ticket(
                    main_w, audit_w, director_w, recent_unrelated,
                    needed_complexity=3,
                    needed_reason="deep harmonic oscillator math",
                )

                # 2. Test similar-case retrieval on a new config-rename ticket:
                probe_rename = _create_and_route(
                    director_w,
                    "Rename config key gamma across settings",
                    "Mechanical rename of config key gamma in settings loader.",
                )
                t_probe = reader.get_ticket(probe_rename)
                routing = t_probe.get("routing") or {}
                cases = routing.get("similar_cases") or []
                check(routing.get("past_cases_enabled") is True, f"past_cases_enabled true: {routing}")
                check(len(cases) == 5, f"capped at 5 similar cases, got {len(cases)}: {cases}")
                case_ids = {c["ticket_id"] for c in cases}
                check(probe_rename not in case_ids, "current ticket never included")
                check(recent_unrelated not in case_ids, "unrelated most-recent surprise NOT chosen (no recency bias)")
                check(fit_rename not in case_ids, "confirmed fit suppressed when surprises are similar enough")
                check(case_ids.issubset(set(rename_ids)), f"all 5 are config-rename surprises: {case_ids}")
                for c in cases:
                    check("rated_complexity" not in c, f"label-not-choice: no rated_complexity in Router payload: {c}")
                    check(c["needed_complexity"] == 1, f"needed_complexity=1: {c}")
                    check(c["direction"] == "too_high", f"direction=too_high: {c}")
                    check(" -- needed 1 (set too high) -- " in c["line"], f"exact one-line format: {c['line']}")
                    check("rated 3" not in c["line"] and "was 3" not in c["line"],
                          f"original pick (3) never leaked in one-liner: {c['line']}")

                # 3. Test listener hand-off snapshot + router_assign decision provenance:
                clearer = nsc.NotificationSessionClear(
                    logger=logging.getLogger("test"),
                    ledger=None,  # type: ignore[arg-type]
                    role_runtimes=lambda: {"router": "claude"},
                    ephemeral_roles=lambda: {"router"},
                    announced_queue_identity=lambda _p: None,
                    sender=lambda: (lambda _t, _m: None),
                    failure_reason=lambda _e, _d: "",
                    sleeper=lambda _s: None,
                    settle_seconds=lambda: 0.0,
                )
                with psycopg.connect(listener_dsn, autocommit=True) as lconn:
                    handoff_msg = clearer.announced(
                        lconn, probe_rename, "router", "transition",
                        f"{probe_rename} -- Rename config key gamma entered Implementation",
                    )
                check("Similar past complexity cases (outcome labels only):" in handoff_msg,
                      f"handoff includes similar cases block: {handoff_msg}")
                check("needed 1 (set too high)" in handoff_msg, f"handoff includes formatted case: {handoff_msg}")
                _router_assign(router_w, reader, probe_rename, complexity=1, complexity_reason="mechanical rename")
                t_after = reader.get_ticket(probe_rename)
                dec0 = ((t_after.get("routing") or {}).get("decisions") or [])[0]
                check(dec0.get("past_cases_enabled") is True, f"decision records past_cases_enabled: {dec0}")
                check(len(dec0.get("shown_cases") or []) == 5, f"decision records exact 5 shown_cases: {dec0}")

                # 4. Test raised-then-signed-off locking ticket appears as too_low surprise:
                probe_lock = _create_and_route(
                    director_w,
                    "Debug mutex deadlock in worker scheduler",
                    "Scheduler lock acquisition deadlocks under concurrent worker cancellation.",
                )
                lock_cases = (reader.get_ticket(probe_lock).get("routing") or {}).get("similar_cases") or []
                check(any(c["ticket_id"] == lock_tid and c["direction"] == "too_low" and c["needed_complexity"] == 3
                          and "locking order race" in c["line"] for c in lock_cases),
                      f"raised-then-signed-off ticket stays too_low surprise with raise reason: {lock_cases}")

                # A lookup that fails says so once, and Router's notice still goes out as it was (SYRD-1069).
                admin_dsn = fixture.conninfo(cluster.socket_dir, cluster.port, "board", "postgres")
                notice = f"{probe_lock} -- Debug mutex deadlock entered Implementation"

                def hand_off() -> str:
                    with psycopg.connect(listener_dsn, autocommit=True) as lconn:
                        return clearer.announced(lconn, probe_lock, "router", "transition", notice)

                logged = _Records()
                clearer.logger.addHandler(logged)
                try:
                    with_cases = hand_off()
                    check(with_cases.startswith(notice) and "Similar past complexity cases" in with_cases,
                          f"this hand-off has cases to lose: {with_cases}")
                    check(not logged.records, f"a lookup that works logs nothing: {logged.records}")
                    fn = "ticket_board.record_router_handoff_cases(text)"
                    fixture.psql(admin_dsn, f"REVOKE EXECUTE ON FUNCTION {fn} FROM ticket_board_listener;")
                    try:
                        without_cases = hand_off()
                    finally:
                        fixture.psql(admin_dsn, f"GRANT EXECUTE ON FUNCTION {fn} TO ticket_board_listener;")
                    check(without_cases == notice, f"failed lookup leaves the notice unchanged: {without_cases}")
                    check(len(logged.records) == 1 and logged.records[0].levelno == logging.WARNING,
                          f"exactly one warning: {logged.records}")
                    warning = logged.records[0].getMessage()
                    check(probe_lock in warning and "permission denied" in warning and "record_router_handoff_cases" in warning,
                          f"the warning names the ticket and the error: {warning}")
                finally:
                    clearer.logger.removeHandler(logged)

                # 5. Test confirmed fit shown ONLY when no surprise is similar enough:
                probe_fit = _create_and_route(
                    director_w,
                    "Extend prometheus telemetry histogram buckets",
                    "Add latency telemetry histogram buckets to prometheus metrics endpoint.",
                )
                fit_cases = (reader.get_ticket(probe_fit).get("routing") or {}).get("similar_cases") or []
                check(len(fit_cases) == 1 and fit_cases[0]["ticket_id"] == fit_unique
                      and fit_cases[0]["direction"] == "fit" and "confirmed fit" in fit_cases[0]["line"],
                      f"confirmed fit shown when no surprise matches: {fit_cases}")

                # 6. Test low-token first-pass too_high estimate:
                probe_palette = _create_and_route(
                    director_w,
                    "Change dashboard banner palette color hex",
                    "Adjust hexadecimal banner palette constant.",
                )
                pal_cases = (reader.get_ticket(probe_palette).get("routing") or {}).get("similar_cases") or []
                check(any(c["ticket_id"] == low_tok_tid and c["is_estimate"] is True
                          and c["needed_complexity"] == 2 and c["direction"] == "too_high"
                          and "estimate from low token use" in c["line"] for c in pal_cases),
                      f"low-token first-pass ticket inferred as needed 2 estimate: {pal_cases}")

                # 7. Test searchable catalog endpoint & CLI (including shown_count):
                cat = _get_json(f"{url}/api/complexity-catalog?q={urllib.parse.quote('config key')}&kind=surprises")
                check(cat["surprises"] >= 8, f"catalog counts surprises: {cat}")
                check(any(c["ticket_id"] in case_ids and c["shown_count"] >= 1 for c in cat["cases"]),
                      f"catalog tracks shown_count and rated_complexity: {cat['cases'][:2]}")
                check(all("rated_complexity" in c for c in cat["cases"]),
                      f"Director catalog includes full provenance: {cat['cases'][:1]}")
                cli_rc = read_client.main(["--board-url", url, "complexity-catalog", "--kind", "surprises", "--json"])
                check(cli_rc == 0, "ticket-board-read complexity-catalog --json succeeds")

                # 8. Test toggling past_cases_enabled = false:
                director_w.set_complexity_config(past_cases_enabled=False, reason="A/B test off")
                probe_off = _create_and_route(
                    director_w,
                    "Rename config key delta across settings",
                    "Mechanical rename of config key delta in settings loader.",
                )
                off_routing = reader.get_ticket(probe_off).get("routing") or {}
                check(off_routing.get("past_cases_enabled") is False, f"past_cases_enabled false: {off_routing}")
                check(off_routing.get("similar_cases") == [], f"no similar cases when disabled: {off_routing}")
                with psycopg.connect(listener_dsn, autocommit=True) as lconn:
                    handoff_off = clearer.announced(
                        lconn, probe_off, "router", "transition",
                        f"{probe_off} -- Rename config key delta entered Implementation",
                    )
                check("Similar past complexity cases" not in handoff_off,
                      f"handoff omits cases when disabled: {handoff_off}")
                # Test router_return also records past_cases_enabled=false:
                router_w.router_return(probe_off, reason="needs director scoping", revision=off_routing["revision"])
                off_dec = ((reader.get_ticket(probe_off).get("routing") or {}).get("decisions") or [])[0]
                check(off_dec.get("past_cases_enabled") is False, f"router_return records past_cases_enabled: {off_dec}")
                check(not off_dec.get("shown_cases"), f"router_return records empty shown_cases: {off_dec}")

                # Cancel probe tickets so main's serial slot is clear for the canary A/B runs:
                for p_tid in (probe_rename, probe_lock, probe_fit, probe_palette, probe_off):
                    director_w.cancel(p_tid, reason="probe finished")

                # Re-enable past cases before canary A/B:
                director_w.set_complexity_config(past_cases_enabled=True, reason="restore default")

                # 9. Test canary A/B (with and without past cases) and `compare`:
                fixtures_path = Path(tmp) / "ab_fixtures.json"
                fixtures_path.write_text(json.dumps({
                    "fixtures": [
                        {
                            "expect": "main",
                            "expect_complexity": 1,
                            "title": "Rename config key epsilon across settings",
                            "body": "Mechanical rename of config key epsilon in settings loader.",
                        },
                        {
                            "expect": "main",
                            "expect_complexity": 3,
                            "title": "Fix mutex deadlock in scheduler lock queue",
                            "body": "Concurrent workers race on scheduler mutex lock acquisition.",
                        },
                    ]
                }))
                fixtures = router_canary.load_fixtures(fixtures_path)

                # Run A: without past cases
                run_wo_path = Path(tmp) / "run_without.json"
                run_wo = router_canary.seed(reader, director_w, fixtures, run_wo_path, past_cases=False)
                check(run_wo["past_cases_enabled"] is False, f"canary seed off: {run_wo}")
                for tid, meta in run_wo["tickets"].items():
                    if "deadlock" in meta["title"].lower():
                        # Without past cases, Router under-rates to 1 -> kicked back WITHOUT needed_complexity
                        # (pins that canary uses board audit_kickbacks, not only verdict rows!)
                        # Also record Audit tokens (20k) beside implementer tokens (45k) to pin implementer-only accounting.
                        _router_assign(router_w, reader, tid, complexity=1, complexity_reason="small diff")
                        main_w.submit_to_audit_without_commit(tid, reason="Initial attempt.")
                        audit_w.audit_kick_back(tid, reason="Missed lock race", problems=0, review_effort="normal")
                        _record_tokens(listener_dsn, tid, 45000, role="main", complexity=1)
                        _record_tokens(listener_dsn, tid, 20000, role="audit", complexity=1)
                        _complete_ticket(main_w, audit_w, director_w, tid, needed_complexity=3)
                    else:
                        # Without past cases, Router over-rates rename to 3 -> wastes tokens
                        _router_assign(router_w, reader, tid, complexity=3, complexity_reason="many files")
                        _record_tokens(listener_dsn, tid, 35000, role="main", complexity=3)
                        _record_tokens(listener_dsn, tid, 15000, role="audit", complexity=3)
                        _complete_ticket(main_w, audit_w, director_w, tid, needed_complexity=1)
                rep_wo = router_canary.report(reader, run_wo, router_turn=1.0, director_turn=4.0, interruption=8.0)
                check(rep_wo["outcomes"]["first_pass_rate"] == 0.5, f"without-cases 1st-pass 50%: {rep_wo['outcomes']}")
                check(rep_wo["usage"]["total_tokens"] == 80000,
                      f"canary counts implementer tokens only (45k+35k=80k, excluding 35k audit): {rep_wo['usage']}")
                check(rep_wo["past_cases"]["tickets_with_shown_cases"] == 0, f"without-cases 0 shown: {rep_wo['past_cases']}")
                router_canary.finish(reader, director_w, run_wo)
                # Verify finish restored past_cases_enabled=True!
                rep_after_finish = _get_json(f"{url}/api/complexity-report")
                check(rep_after_finish["config"]["past_cases_enabled"] is True,
                      f"canary finish restored past_cases_enabled=True: {rep_after_finish['config']}")

                # Run B: with past cases
                run_wi_path = Path(tmp) / "run_with.json"
                run_wi = router_canary.seed(reader, director_w, fixtures, run_wi_path, past_cases=True)
                check(run_wi["past_cases_enabled"] is True, f"canary seed on: {run_wi}")
                for tid, meta in run_wi["tickets"].items():
                    if "deadlock" in meta["title"].lower():
                        # With past cases, Router rates 3 right away -> first-pass & fewer total tokens!
                        _router_assign(router_w, reader, tid, complexity=3, complexity_reason="matches past lock race")
                        _record_tokens(listener_dsn, tid, 25000, complexity=3)
                        _complete_ticket(main_w, audit_w, director_w, tid, needed_complexity=3)
                    else:
                        # With past cases, Router rates 1 right away -> low token use!
                        _router_assign(router_w, reader, tid, complexity=1, complexity_reason="matches past rename")
                        _record_tokens(listener_dsn, tid, 10000, complexity=1)
                        _complete_ticket(main_w, audit_w, director_w, tid, needed_complexity=1)
                rep_wi = router_canary.report(reader, run_wi, router_turn=1.0, director_turn=4.0, interruption=8.0)
                check(rep_wi["outcomes"]["first_pass_rate"] == 1.0, f"with-cases 1st-pass 100%: {rep_wi['outcomes']}")
                check(rep_wi["past_cases"]["tickets_with_shown_cases"] == 2,
                      f"with-cases both tickets received similar cases: {rep_wi['past_cases']}")
                router_canary.finish(reader, director_w, run_wi)

                # Compare A vs B via both Python API and CLI:
                cmp = router_canary.compare_reports(rep_wo, rep_wi)
                check(cmp["improved_first_pass_rate"] is True, f"first-pass improved: {cmp}")
                check(cmp["improved_token_use"] is True, f"token use improved: {cmp}")
                check(cmp["improved_either"] is True, f"improved_either: {cmp}")
                check("first-pass rate improved" in cmp["summary"] and "token use improved" in cmp["summary"],
                      f"clear comparison summary: {cmp['summary']}")

                wo_rep_file = Path(tmp) / "rep_wo.json"
                wi_rep_file = Path(tmp) / "rep_wi.json"
                wo_rep_file.write_text(json.dumps(rep_wo))
                wi_rep_file.write_text(json.dumps(rep_wi))
                proc = subprocess.run(
                    [sys.executable, str(ROOT / "scripts" / "router_canary.py"), "compare",
                     "--without", str(wo_rep_file), "--with", str(wi_rep_file)],
                    capture_output=True, text=True, check=False,
                )
                check(proc.returncode == 0, f"canary compare CLI failed: {proc.stderr}")
                cli_cmp = json.loads(proc.stdout)
                check(cli_cmp["improved_first_pass_rate"] is True and cli_cmp["improved_token_use"] is True,
                      f"canary compare CLI output: {cli_cmp}")

                # 10. Verify /api/complexity-report includes past_cases comparison & catalog summary:
                full_rep = _get_json(f"{url}/api/complexity-report")
                check((full_rep.get("catalog") or {}).get("surprises", 0) >= 8, f"report catalog summary: {full_rep}")
                check((full_rep.get("past_cases") or {}).get("with_cases", {}).get("tickets", 0) >= 2,
                      f"report past_cases with_cases: {full_rep.get('past_cases')}")
                check((full_rep.get("past_cases") or {}).get("without_cases", {}).get("tickets", 0) >= 2,
                      f"report past_cases without_cases: {full_rep.get('past_cases')}")
                formatted_rep = tc.format_complexity_report(full_rep)
                check("Past-cases impact:" in formatted_rep and "Catalog:" in formatted_rep,
                      f"formatted report includes catalog & past-cases impact:\n{formatted_rep}")

                # 11. RBAC: ticket_board_service cannot call listener-only record_router_handoff_cases:
                with psycopg.connect(service_dsn, autocommit=True) as sconn:
                    refused = False
                    try:
                        sconn.execute("SELECT ticket_board.record_router_handoff_cases(%s)", (probe_rename,))
                    except psycopg.Error:
                        refused = True
                    check(refused, "ticket_board_service must be refused on record_router_handoff_cases")
            finally:
                srv.shutdown()
                srv.server_close()


def test_audit_invariants_and_mutant_pins() -> None:
    """Pin length normalization, similarity floor, surprise-vs-fit isolation, implementer-only tokens,
    sample/threshold/kickback bounds, cancelled exclusion, snapshot fidelity, and no heading fallback."""
    with temporary_cluster(prefix="syrd1037-pins-") as cluster:
        with tempfile.TemporaryDirectory(prefix="syrd1037-pins-") as tmp:
            build_board(fixture, cluster, ROOT, "board")
            service_dsn = fixture.conninfo(cluster.socket_dir, cluster.port, "board", fixture.SERVICE_ROLE)
            listener_dsn = fixture.conninfo(cluster.socket_dir, cluster.port, "board", "ticket_board_listener")
            app = fixture.TicketBoardApp(
                cluster.root / "frames", cluster.root / "assets",
                project="pgu", ticket_prefix="PGU", database_url=service_dsn,
            )
            srv = fixture.TicketBoardServer(("127.0.0.1", 0), app, director_notifier=fixture.QuietNotifier())
            fixture.TEST_WRITE_TOKEN = srv.write_token
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            url = f"http://127.0.0.1:{srv.server_port}"
            app.apply_workflow(_workflow_with_router(), expected_revision=0, dry_run=False, caller_role="director")
            live_pids: set[tuple[int, int]] = set()
            app.runtime_process_live = staticmethod(lambda pid, start: (int(pid), int(start)) in live_pids)

            def reg(role_name: str, rt: str, pid: int) -> None:
                live_pids.add((pid, 100))
                app.register_runtime_assignment(
                    role=role_name, runtime=rt, target=f"pgu-{role_name}:0.0",
                    worktree=str(tmp), session_dir=str(Path(tmp) / "sess"),
                    process_pid=pid, process_start_time=100, process_uid=os.getuid(),
                    expected_generation=0,
                )

            reg("director", "claude", 4001)
            reg("router", "claude", 4002)
            reg("main", "claude", 4003)
            reg("audit", "claude", 4005)
            try:
                reader = read_client.TicketBoardReadClient(url)
                director_w = write_client.TicketBoardWriteClient(url, "director", socket_disabled=True, write_token=srv.write_token)
                router_w = write_client.TicketBoardWriteClient(url, "router", socket_disabled=True, write_token=srv.write_token)
                main_w = write_client.TicketBoardWriteClient(url, "main", socket_disabled=True, write_token=srv.write_token)
                audit_w = write_client.TicketBoardWriteClient(url, "audit", socket_disabled=True, write_token=srv.write_token)

                # A. Length normalization + overlapping vocabulary + no heading fallback:
                long_filler = " ".join(f"subsystem_{i} protocol handler state migration worker" for i in range(450))
                long_generic = _create_and_route(
                    director_w,
                    "Overhaul board workflow config router audit settings stage",
                    f"Touches config key rename webhook signature verification and {long_filler}",
                )
                _router_assign(router_w, reader, long_generic, complexity=1, complexity_reason="initial")
                _complete_ticket(
                    main_w, audit_w, director_w, long_generic,
                    needed_complexity=3,
                    needed_reason="",  # intentionally omitted -> must stay empty, never heading!
                    signoff_text="**Audit: signed off, round 2.** Commit deadbeef verified.",
                )
                # Verify no heading fallback:
                lg_cat = _get_json(f"{url}/api/complexity-catalog?q=Overhaul&kind=surprises")
                lg_row = next(c for c in lg_cat["cases"] if c["ticket_id"] == long_generic)
                check(not lg_row.get("reason"), f"omitted needed_complexity_reason stays empty (no heading): {lg_row}")
                check("Audit: signed off" not in lg_row["line"], f"no heading leaked into one-liner: {lg_row['line']}")

                short_rename = _create_and_route(
                    director_w,
                    "Rename config key old_name to new_name",
                    "Mechanical rename of config key old_name to new_name across settings.",
                )
                _router_assign(router_w, reader, short_rename, complexity=3, complexity_reason="many files")
                _complete_ticket(main_w, audit_w, director_w, short_rename,
                                 needed_complexity=1, needed_reason="mechanical rename")

                probe_ren = _create_and_route(
                    director_w,
                    "Rename config key old_name to new_name in loader",
                    "Rename config key old_name to new_name in settings loader.",
                )
                ren_cases = (reader.get_ticket(probe_ren).get("routing") or {}).get("similar_cases") or []
                check(len(ren_cases) >= 1 and ren_cases[0]["ticket_id"] == short_rename,
                      f"short tight match beats 5000+ char generic ticket: {ren_cases}")
                director_w.cancel(probe_ren, reason="probe done")

                # B. Minimum similarity floor: unrelated sourdough recipe gets 0 cases!
                probe_bread = _create_and_route(
                    director_w,
                    "Bake sourdough bread loaf",
                    "Mix flour water levain starter at 75 percent hydration bulk ferment and bake in Dutch oven.",
                )
                bread_cases = (reader.get_ticket(probe_bread).get("routing") or {}).get("similar_cases") or []
                check(bread_cases == [], f"unrelated sourdough recipe gets 0 cases (similarity floor): {bread_cases}")
                director_w.cancel(probe_bread, reason="probe done")

                # One shared word is not similarity: these two board tickets score between 0.035 and 0.07, so the
                # floor alone keeps the surprise off Router's hand-off (SYRD-1069).
                admin_dsn = fixture.conninfo(cluster.socket_dir, cluster.port, "board", "postgres")
                columns = _create_and_route(
                    director_w,
                    "Board columns keep their order after reload",
                    "The browser remembers which column the reader scrolled and restores that position once cards render.",
                )
                _router_assign(router_w, reader, columns, complexity=1, complexity_reason="page")
                _complete_ticket(main_w, audit_w, director_w, columns,
                                 needed_complexity=3, needed_reason="scroll restore race")
                probe_board = _create_and_route(
                    director_w,
                    "Board backups expire monthly",
                    "Prune archived dumps older than ninety days from disk, leaving newest snapshot.",
                )
                sim = _similarities(admin_dsn, probe_board, [columns])[columns]
                check(0.035 <= sim < 0.07, f"the pair must score inside the band to pin the floor: {sim}")
                board_cases = (reader.get_ticket(probe_board).get("routing") or {}).get("similar_cases")
                check(board_cases == [], f"below the 0.07 floor, no case: {board_cases}")
                director_w.cancel(probe_board, reason="probe done")

                # C. Weak surprise ABOVE the 0.07 floor (< 0.5 * max_fit_sim) must NOT hide a strong confirmed fit:
                #    Build a surprise that shares "webhook" + "billing" (so sim >= 0.07) alongside other words,
                #    and a near-identical confirmed fit (so fit_sim > 2 * surprise_sim).
                weak_above_floor = _create_and_route(
                    director_w,
                    "Billing webhook retry backoff",
                    "Configure exponential retry backoff for billing webhook delivery failures.",
                )
                _router_assign(router_w, reader, weak_above_floor, complexity=1, complexity_reason="config")
                _complete_ticket(main_w, audit_w, director_w, weak_above_floor,
                                 needed_complexity=3, needed_reason="idempotency race on retry")

                strong_fit = _create_and_route(
                    director_w,
                    "Verify billing invoice webhook HMAC signature header",
                    "Validate billing invoice webhook HMAC signature header before processing events.",
                )
                _router_assign(router_w, reader, strong_fit, complexity=2, complexity_reason="crypto check")
                _complete_ticket(main_w, audit_w, director_w, strong_fit,
                                 needed_complexity=2, needed_reason="standard HMAC header check")
                probe_wh = _create_and_route(
                    director_w,
                    "Verify billing invoice webhook HMAC signature header",
                    "Validate billing invoice webhook HMAC signature header on incoming events.",
                )
                # Confirm weak_above_floor genuinely clears the 0.07 floor so the 0.5*fit rule is what excludes it!
                sims = _similarities(admin_dsn, probe_wh, [weak_above_floor, strong_fit])
                check(sims[weak_above_floor] >= 0.07,
                      f"weak surprise must be >= 0.07 floor to pin the 0.5*fit rule: {sims}")
                check(sims[weak_above_floor] < 0.5 * sims[strong_fit],
                      f"weak surprise must be < 0.5 * fit_sim: {sims}")
                wh_cases = (reader.get_ticket(probe_wh).get("routing") or {}).get("similar_cases") or []
                check(len(wh_cases) == 1 and wh_cases[0]["ticket_id"] == strong_fit and wh_cases[0]["direction"] == "fit",
                      f"strong confirmed fit not hidden by above-floor weak surprise: {wh_cases}")
                director_w.cancel(probe_wh, reason="probe done")

                # D. Never mix fits in with surprises (1 surprise + 2 fits -> ONLY the 1 surprise):
                tls_s = _create_and_route(director_w, "Rotate TLS certificate daemon reload",
                                          "Hot-reload TLS certificate rotation daemon without dropping sockets.")
                _router_assign(router_w, reader, tls_s, complexity=1, complexity_reason="config reload")
                _complete_ticket(main_w, audit_w, director_w, tls_s, needed_complexity=3, needed_reason="zero-downtime fd handoff")
                for i in (1, 2):
                    tf = _create_and_route(director_w, f"TLS certificate rotation daemon check {i}",
                                           f"Check TLS certificate rotation daemon expiry warning {i}.")
                    _router_assign(router_w, reader, tf, complexity=2, complexity_reason="check")
                    _complete_ticket(main_w, audit_w, director_w, tf, needed_complexity=2, needed_reason="fit")
                probe_tls = _create_and_route(director_w, "Fix TLS certificate rotation daemon reload",
                                              "Reload TLS certificate rotation daemon cleanly.")
                tls_cases = (reader.get_ticket(probe_tls).get("routing") or {}).get("similar_cases") or []
                check(len(tls_cases) == 1 and tls_cases[0]["ticket_id"] == tls_s and tls_cases[0]["is_surprise"] is True,
                      f"fits never mixed with surprises: {tls_cases}")
                director_w.cancel(probe_tls, reason="probe done")

                # E. Older higher-similarity surprise beats 6 newer lower-similarity surprises (7 > 5 cap; never recency):
                older_high = _create_and_route(director_w, "Migrate postgres connection pool idle timeout",
                                               "Tune postgres connection pool idle timeout and max connections.")
                _router_assign(router_w, reader, older_high, complexity=1, complexity_reason="config")
                _complete_ticket(main_w, audit_w, director_w, older_high, needed_complexity=3, needed_reason="pool starvation")
                for idx in range(1, 7):
                    newer_low = _create_and_route(director_w, f"Postgres timeout warning log {idx}",
                                                  f"Format postgres timeout warning log message variant {idx}.")
                    _router_assign(router_w, reader, newer_low, complexity=3, complexity_reason="db")
                    _complete_ticket(main_w, audit_w, director_w, newer_low, needed_complexity=1, needed_reason="log format")
                probe_pg = _create_and_route(director_w, "Update postgres connection pool idle timeout",
                                             "Adjust postgres connection pool idle timeout and max connections.")
                pg_cases = (reader.get_ticket(probe_pg).get("routing") or {}).get("similar_cases") or []
                check(len(pg_cases) == 5 and pg_cases[0]["ticket_id"] == older_high,
                      f"oldest highest-similarity surprise beats 6 newer lower-similarity surprises (cap 5): {pg_cases}")
                director_w.cancel(probe_pg, reason="probe done")

                # F. Cancelled ticket with Audit verdict is excluded from catalog & similar_cases:
                cancelled_t = _create_and_route(director_w, "Cancelled zeppelin telemetry parser",
                                                "Parse zeppelin telemetry packets from serial port.")
                _router_assign(router_w, reader, cancelled_t, complexity=1, complexity_reason="parser")
                main_w.submit_to_audit_without_commit(cancelled_t, reason="draft")
                audit_w.audit_kick_back(cancelled_t, reason="Needs state machine", needed_complexity=3,
                                        raise_complexity=True, raise_complexity_reason="packet framing race", problems=0, review_effort="normal")
                director_w.cancel(cancelled_t, reason="obsolete")
                probe_zep = _create_and_route(director_w, "Fix zeppelin telemetry parser",
                                              "Parse zeppelin telemetry packets from serial port.")
                zep_cases = (reader.get_ticket(probe_zep).get("routing") or {}).get("similar_cases") or []
                check(all(c["ticket_id"] != cancelled_t for c in zep_cases), f"cancelled excluded: {zep_cases}")
                director_w.cancel(probe_zep, reason="probe done")

                # G. Low-token estimate bounds: Audit-only tokens ignored, <3 samples ignored, >50% ignored, kickback ignored:
                # 4 level-3 tickets with ONLY audit tokens (0 implementer tokens, like agy) -> NO estimate!
                audit_only_low = None
                for idx, atok in enumerate((50000, 50000, 50000, 1000), start=1):
                    t_ao = _create_and_route(director_w, f"Agy implementer audit-only token case {idx}",
                                             f"Agy implementer audit-only token measurement {idx}.")
                    _router_assign(router_w, reader, t_ao, complexity=3, complexity_reason="hard")
                    _record_tokens(listener_dsn, t_ao, atok, role="audit", complexity=3)
                    _complete_ticket(main_w, audit_w, director_w, t_ao, needed_complexity=None)
                    if atok == 1000:
                        audit_only_low = t_ao
                cat_ao = _get_json(f"{url}/api/complexity-catalog?q=audit-only")
                check(all(c["ticket_id"] != audit_only_low for c in cat_ao["cases"]),
                      f"audit-only tokens must NOT produce low-token estimate: {cat_ao['cases']}")

                # With only 2 implementer samples (50k, 50k) + 1 low (5k) -> wait: 3 total! Test at 2 total first (1 norm + 1 low):
                t_s1 = _create_and_route(director_w, "Sample bound normal one", "Sample bound normal one.")
                _router_assign(router_w, reader, t_s1, complexity=3, complexity_reason="hard")
                _record_tokens(listener_dsn, t_s1, 50000, role="main", complexity=3)
                _complete_ticket(main_w, audit_w, director_w, t_s1, needed_complexity=None)

                t_low = _create_and_route(director_w, "Sample bound low candidate", "Sample bound low candidate.")
                _router_assign(router_w, reader, t_low, complexity=3, complexity_reason="hard")
                _record_tokens(listener_dsn, t_low, 5000, role="main", complexity=3)
                _complete_ticket(main_w, audit_w, director_w, t_low, needed_complexity=None)
                cat_2 = _get_json(f"{url}/api/complexity-catalog?q=Sample+bound")
                check(all(c["ticket_id"] != t_low for c in cat_2["cases"]),
                      f"fewer than 3 samples must NOT trigger low-token estimate: {cat_2['cases']}")

                # Add 3rd sample (50k) + 4th above-threshold (35k > 50% of 50k) + 5th kicked-back low (5k):
                t_s2 = _create_and_route(director_w, "Sample bound normal two", "Sample bound normal two.")
                _router_assign(router_w, reader, t_s2, complexity=3, complexity_reason="hard")
                _record_tokens(listener_dsn, t_s2, 50000, role="main", complexity=3)
                _complete_ticket(main_w, audit_w, director_w, t_s2, needed_complexity=None)

                t_mid = _create_and_route(director_w, "Sample bound mid tokens", "Sample bound mid tokens.")
                _router_assign(router_w, reader, t_mid, complexity=3, complexity_reason="hard")
                _record_tokens(listener_dsn, t_mid, 35000, role="main", complexity=3)
                _complete_ticket(main_w, audit_w, director_w, t_mid, needed_complexity=None)

                t_kb = _create_and_route(director_w, "Sample bound kicked back low", "Sample bound kicked back low.")
                _router_assign(router_w, reader, t_kb, complexity=3, complexity_reason="hard")
                main_w.submit_to_audit_without_commit(t_kb, reason="first try")
                audit_w.audit_kick_back(t_kb, reason="Rework needed", problems=0, review_effort="normal")
                _record_tokens(listener_dsn, t_kb, 5000, role="main", complexity=3)
                _complete_ticket(main_w, audit_w, director_w, t_kb, needed_complexity=None)

                # Mixed ticket: round 1 has low implementer tokens (5k), round 2 is agy with NULL tokens -> NO estimate!
                before = _past_case_token_totals(url)
                t_mixed = _create_and_route(director_w, "Sample bound mixed fallback tokens",
                                            "Sample bound mixed fallback tokens.")
                _router_assign(router_w, reader, t_mixed, complexity=3, complexity_reason="hard")
                _record_tokens(listener_dsn, t_mixed, 5000, role="main", round_no=1, complexity=3)
                with psycopg.connect(listener_dsn, autocommit=True) as lconn:
                    lconn.execute(
                        "SELECT ticket_board.record_ticket_token_usage("
                        "%s, 'main', 2, 'in_progress', 'agy', 'gemini-4-neon-medium', '', 3, 'agy-sess', "
                        "NULL, NULL, NULL, NULL, NULL, NULL, 'agy:gemini', 'allowance')",
                        (t_mixed,),
                    )
                _complete_ticket(main_w, audit_w, director_w, t_mixed, needed_complexity=None)

                # A ticket with one implementer session unmeasured is one more ticket, and no more tokens (SYRD-1069).
                after = _past_case_token_totals(url)
                check(tuple(a - b for a, b in zip(after, before)) == (1, 0, 0),
                      f"partly recorded tokens stay out of the past-cases comparison: {before} -> {after}")
                usage = router_canary.report(
                    reader, {"tickets": {t_low: {"expect": "main"}, t_mixed: {"expect": "main"}}},
                    router_turn=1.0, director_turn=4.0, interruption=8.0)["usage"]
                check((usage["total_tokens"], usage["tickets_with_tokens"]) == (5000, 1),
                      f"canary counts only the ticket whose implementer tokens are all recorded: {usage}")

                cat_all = _get_json(f"{url}/api/complexity-catalog?q=Sample+bound")
                est_ids = {c["ticket_id"] for c in cat_all["cases"] if c.get("is_estimate")}
                check(est_ids == {t_low},
                      f"only complete-token first-pass <=50% with >=3 samples is estimated (not >50%, kicked-back, or mixed-NULL): {est_ids}")

                # H. Hand-off snapshot fidelity: adding a new matching surprise AFTER hand-off does not alter shown_cases:
                dns1 = _create_and_route(director_w, "DNS resolver failover cache ttl",
                                         "Fix DNS resolver failover cache TTL expiration bug.")
                _router_assign(router_w, reader, dns1, complexity=1, complexity_reason="small")
                _complete_ticket(main_w, audit_w, director_w, dns1, needed_complexity=3, needed_reason="failover race")

                probe_dns = _create_and_route(director_w, "Debug DNS resolver failover cache ttl",
                                              "Investigate DNS resolver failover cache TTL expiration.")
                clearer = nsc.NotificationSessionClear(
                    logger=logging.getLogger("test"), ledger=None,  # type: ignore[arg-type]
                    role_runtimes=lambda: {"router": "claude"}, ephemeral_roles=lambda: {"router"},
                    announced_queue_identity=lambda _p: None, sender=lambda: (lambda _t, _m: None),
                    failure_reason=lambda _e, _d: "", sleeper=lambda _s: None, settle_seconds=lambda: 0.0,
                )
                with psycopg.connect(listener_dsn, autocommit=True) as lconn:
                    clearer.announced(lconn, probe_dns, "router", "transition", f"{probe_dns} entered Implementation")

                # Add a 2nd matching surprise AFTER hand-off snapshot, BEFORE router_assign:
                dns2 = _create_and_route(director_w, "DNS resolver failover cache ttl retry",
                                         "Fix DNS resolver failover cache TTL retry loop.")
                _router_assign(router_w, reader, dns2, complexity=1, complexity_reason="small")
                _complete_ticket(main_w, audit_w, director_w, dns2, needed_complexity=3, needed_reason="retry storm")

                _router_assign(router_w, reader, probe_dns, complexity=3, complexity_reason="matches dns1")
                dns_dec = ((reader.get_ticket(probe_dns).get("routing") or {}).get("decisions") or [])[0]
                shown_ids = [c["ticket_id"] for c in (dns_dec.get("shown_cases") or [])]
                check(shown_ids == [dns1], f"router_decisions records exact hand-off snapshot [dns1], not [dns1, dns2]: {shown_ids}")
            finally:
                srv.shutdown()
                srv.server_close()


def main() -> int:
    test_end_to_end()
    test_audit_invariants_and_mutant_pins()
    print(f"router_complexity_catalog_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
