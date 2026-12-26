#!/usr/bin/env python3
"""SYRD-1039: Ranked provider fallbacks from SYRD-1036 levels.

Covers every deliverable and test requirement:
* Validation parity: Python and Postgres accept and reject the exact same workflow documents
  (provider_ranking, role fallbacks="ranked" / {mode:"ranked", exclude?, entries?}, fallback_level 1-3,
  unknown providers, duplicate providers, level outside 1-3, level on role that cannot fall back).
* `role_allows_runtime` parity between Python and SQL for ranked fallbacks + exclusions + entries.
* Ranked walk at levels 1, 2, and 3 using SYRD-1036's single-source level table: follows ranking,
  picks the table's model/effort, skips held allowances, current provider, excluded providers,
  and skips agy-claude at level 1 (agy has no Haiku).
* Reordering `provider_ranking` changes every ranked role's next switch without editing any role.
* Level selection: implementer from ticket complexity (`ticket_complexity`), Router (2) & Librarian (3)
  from `fallback_level` (`role_level`), unrated ticket / no level -> model-form `entries` or no fallback.
* Bidirectional review-independence demotion (never exclusion) against what the other side runs
  AT THE SWITCH (not configured primary): other families first by ranking, then same-family by ranking,
  with `ticket_cross_model_flags` raised when a same-family pick is taken.
* Status (`GET /api/provider-fallbacks` + `provider_fallback_status`) shows `provider_ranking`,
  `fallback_level`, and `fallback_level_source`; `ticket_role_sessions` records actual runtime/model/effort/level.
* `scripts/provider_fallback_switch.py` accepts ranked targets and refuses excluded/unranked targets.
"""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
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
from scripts import provider_fallback_status, provider_fallback_switch, team_launcher  # noqa: E402
from scripts.ticket_board import (  # noqa: E402
    documentation_gate,
    notify_listener as nl,
    pane_activity_gate as gate_mod,
    provider_fallback,
    provider_fallback_ranked,
    router_setup,
    workflow_config,
)
from temporary_cluster import temporary_cluster  # noqa: E402

CHECKS = 0

DETERMINISTIC_MODELS: dict[str, list[str]] = {
    "claude": ["claude-haiku-5-5", "claude-sonnet-5-6", "claude-opus-5-6"],
    "agy-gemini": ["gemini-helium-high", "gemini-4-neon-low", "gemini-4-neon-medium"],
    "agy-claude": ["claude-sonnet-5-5-high", "claude-opus-5-5-high"],
    "codex": ["gpt-6-luna", "gpt-6.1-terra", "gpt-6.1-sol"],
}


def check(cond: object, msg: object) -> None:
    global CHECKS
    assert cond, msg
    CHECKS += 1


def _dec(val: Any) -> Any:
    if isinstance(val, (bytes, bytearray, memoryview)):
        return val.decode("utf-8", errors="replace")
    return val


def _dec_json(val: Any) -> Any:
    val = _dec(val)
    return json.loads(val) if isinstance(val, str) else val


def _get_json(url: str) -> Any:
    with urllib.request.urlopen(url, timeout=5) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _base_ranked_workflow() -> dict[str, Any]:
    doc = workflow(ROOT)
    doc["provider_ranking"] = ["claude", "agy-gemini", "codex", "agy-claude"]
    for role in doc["roles"]:
        if role.get("kind") == "implementer" and role.get("active") and role.get("runtime"):
            role["runtime"] = "agy"
            role["ephemeral"] = True
            role["fallbacks"] = "ranked"
        elif role["name"] == "audit":
            role["runtime"] = "claude"
            role["ephemeral"] = True
            role["fallbacks"] = "ranked"
            role["fallback_level"] = 3
        elif role["name"] == "inspector":
            role["runtime"] = "agy"
            role["ephemeral"] = True
            role["fallbacks"] = {"mode": "ranked", "exclude": ["agy-claude"]}
            role["fallback_level"] = 2
    return doc


def _assert_validation_parity(conn: psycopg.Connection[Any], doc: dict[str, Any], *, expect_valid: bool, label: str) -> None:
    py_ok = True
    py_err = ""
    try:
        workflow_config.validate(copy.deepcopy(doc))
    except Exception as exc:
        py_ok = False
        py_err = str(exc)

    sql_ok = True
    sql_err = ""
    with conn.transaction():
        try:
            conn.execute("SAVEPOINT sp_val")
            conn.execute("SELECT ticket_board.validate_declared_workflow(%s::jsonb)", (json.dumps(doc),))
            conn.execute("RELEASE SAVEPOINT sp_val")
        except Exception as exc:
            conn.execute("ROLLBACK TO SAVEPOINT sp_val")
            sql_ok = False
            sql_err = str(exc)

    check(py_ok == expect_valid, f"{label}: Python expected valid={expect_valid}, got {py_ok} ({py_err})")
    check(sql_ok == expect_valid, f"{label}: SQL expected valid={expect_valid}, got {sql_ok} ({sql_err})")
    check(py_ok == sql_ok, f"{label}: Python/SQL parity mismatch: py={py_ok} ({py_err}) vs sql={sql_ok} ({sql_err})")


def test_validation_and_runtime_parity(conn: psycopg.Connection[Any]) -> None:
    # 1. Valid ranked workflow
    base = _base_ranked_workflow()
    _assert_validation_parity(conn, base, expect_valid=True, label="valid ranked workflow")

    # Valid with ranked object + exclude + model-form fallback entries
    with_entries = copy.deepcopy(base)
    for r in with_entries["roles"]:
        if r["name"] == "main":
            r["fallbacks"] = {
                "mode": "ranked",
                "exclude": ["agy-claude"],
                "entries": [{"runtime": "codex", "model": "gpt-6.1-terra", "effort": "high"}],
            }
    _assert_validation_parity(conn, with_entries, expect_valid=True, label="valid ranked with exclude + entries")

    # Valid without provider_ranking (uses default)
    no_rank = copy.deepcopy(base)
    no_rank.pop("provider_ranking", None)
    _assert_validation_parity(conn, no_rank, expect_valid=True, label="valid default ranking omitted")

    # 2. Invalid provider_ranking cases
    for label, bad_ranking in [
        ("empty provider_ranking", []),
        ("non-list provider_ranking", "claude"),
        ("unknown provider in ranking", ["claude", "deepseek"]),
        ("duplicate provider in ranking", ["claude", "claude"]),
        ("non-string provider in ranking", ["claude", 123]),
    ]:
        bad = copy.deepcopy(base)
        bad["provider_ranking"] = bad_ranking
        _assert_validation_parity(conn, bad, expect_valid=False, label=label)

    # 3. Invalid exclusions and ranked object cases
    for label, bad_fb in [
        ("unknown excluded provider", {"mode": "ranked", "exclude": ["openai"]}),
        ("duplicate excluded provider", {"mode": "ranked", "exclude": ["codex", "codex"]}),
        ("non-list exclude", {"mode": "ranked", "exclude": "codex"}),
        ("unknown key in ranked object", {"mode": "ranked", "extra": True}),
        ("wrong mode in ranked object", {"mode": "auto"}),
        ("unknown string fallbacks", "auto"),
        ("bad entries in ranked object", {"mode": "ranked", "entries": "bad"}),
    ]:
        bad = copy.deepcopy(base)
        for r in bad["roles"]:
            if r["name"] == "main":
                r["fallbacks"] = bad_fb
        _assert_validation_parity(conn, bad, expect_valid=False, label=label)

    # 4. Invalid fallback_level cases (outside 1-3, wrong type, or role cannot fall back)
    for label, bad_lvl in [
        ("fallback_level 0", 0),
        ("fallback_level 4", 4),
        ("fallback_level -1", -1),
        ("fallback_level float", 1.5),
        ("fallback_level string", "2"),
        ("fallback_level bool", True),
        ("fallback_level None", None),
    ]:
        bad = copy.deepcopy(base)
        for r in bad["roles"]:
            if r["name"] == "audit":
                r["fallback_level"] = bad_lvl
        _assert_validation_parity(conn, bad, expect_valid=False, label=label)

    # fallback_level on role that cannot fall back (non-ephemeral)
    non_eph = copy.deepcopy(base)
    for r in non_eph["roles"]:
        if r["name"] == "audit":
            r["ephemeral"] = False
            r.pop("fallbacks", None)
            r["fallback_level"] = 3
    _assert_validation_parity(conn, non_eph, expect_valid=False, label="fallback_level on non-ephemeral role")

    # fallback_level on ephemeral role without fallbacks
    no_fb = copy.deepcopy(base)
    for r in no_fb["roles"]:
        if r["name"] == "audit":
            r.pop("fallbacks", None)
            r["fallback_level"] = 3
    _assert_validation_parity(conn, no_fb, expect_valid=False, label="fallback_level without fallbacks")

    # fallback_level on ephemeral role with model-form array fallbacks (not ranked)
    arr_fb = copy.deepcopy(base)
    for r in arr_fb["roles"]:
        if r["name"] == "audit":
            r["fallbacks"] = [{"runtime": "codex", "model": "gpt-6.1-sol"}]
            r["fallback_level"] = 3
    _assert_validation_parity(conn, arr_fb, expect_valid=False, label="fallback_level on model-form array role")

    # 5. role_allows_runtime parity between Python and SQL
    role_cases = [
        ({"runtime": "agy", "ephemeral": True, "fallbacks": "ranked"}, "claude", True),
        ({"runtime": "agy", "ephemeral": True, "fallbacks": "ranked"}, "codex", True),
        ({"runtime": "agy", "ephemeral": True, "fallbacks": "ranked"}, "agy", True),
        ({"runtime": "agy", "ephemeral": True, "fallbacks": "ranked"}, "hermes", False),
        ({"runtime": "agy", "ephemeral": True, "fallbacks": {"mode": "ranked", "exclude": ["codex"]}}, "codex", False),
        ({"runtime": "agy", "ephemeral": True, "fallbacks": {"mode": "ranked", "exclude": ["codex"]}}, "claude", True),
        ({"runtime": "claude", "ephemeral": True, "fallbacks": {"mode": "ranked", "exclude": ["agy-gemini", "agy-claude"]}}, "agy", False),
        ({"runtime": "claude", "ephemeral": True, "fallbacks": {"mode": "ranked", "exclude": ["agy-gemini"]}}, "agy", True),
        ({"runtime": "claude", "ephemeral": True, "fallbacks": {"mode": "ranked", "exclude": ["codex"], "entries": [{"runtime": "hermes", "model": "qwen-2.5"}]}}, "hermes", True),
        ({"runtime": "agy", "ephemeral": False, "fallbacks": "ranked"}, "codex", False),
    ]
    for rdef, rt, expected in role_cases:
        py_ok = provider_fallback.role_allows_runtime(rdef, rt)
        sql_ok = bool(conn.execute("SELECT ticket_board.role_allows_runtime(%s::jsonb, %s)", (json.dumps(rdef), rt)).fetchone()[0])
        check(py_ok is expected, f"Python role_allows_runtime({rdef}, {rt})={py_ok} != {expected}")
        check(sql_ok is expected, f"SQL role_allows_runtime({rdef}, {rt})={sql_ok} != {expected}")


def test_ranked_candidate_resolution_levels() -> None:
    ranking = ["claude", "agy-gemini", "codex", "agy-claude"]

    # Level 1 from agy-gemini: claude > codex (agy-claude skipped at level 1: no Haiku on agy!)
    c1 = provider_fallback.resolve_ranked_candidates(
        ranking=ranking, level=1, cur_provider="agy-gemini",
        available_models_by_provider=DETERMINISTIC_MODELS,
    )
    check([c["provider"] for c in c1] == ["claude", "codex"], f"level 1 providers: {c1}")
    check(c1[0]["model"] == "claude-haiku-5-5" and c1[0]["effort"] == "high", f"level 1 claude: {c1[0]}")
    check(c1[1]["model"] == "gpt-6-luna" and c1[1]["effort"] == "xhigh", f"level 1 codex: {c1[1]}")

    # Level 2 from agy-gemini: claude > codex > agy-claude
    c2 = provider_fallback.resolve_ranked_candidates(
        ranking=ranking, level=2, cur_provider="agy-gemini",
        available_models_by_provider=DETERMINISTIC_MODELS,
    )
    check([c["provider"] for c in c2] == ["claude", "codex", "agy-claude"], f"level 2 providers: {c2}")
    check(c2[0]["model"] == "claude-sonnet-5-6" and c2[0]["effort"] == "high", f"level 2 claude: {c2[0]}")
    check(c2[1]["model"] == "gpt-6.1-terra" and c2[1]["effort"] == "high", f"level 2 codex: {c2[1]}")
    check(c2[2]["model"] == "claude-sonnet-5-5-high" and c2[2]["effort"] == "", f"level 2 agy-claude: {c2[2]}")

    # Level 3 from agy-gemini with claude family demoted (Audit on Claude): codex > claude > agy-claude
    c3 = provider_fallback.resolve_ranked_candidates(
        ranking=ranking, level=3, cur_provider="agy-gemini",
        demoted_families={"claude"},
        available_models_by_provider=DETERMINISTIC_MODELS,
    )
    check([c["provider"] for c in c3] == ["codex", "claude", "agy-claude"], f"level 3 demoted claude: {c3}")
    check(c3[0]["model"] == "gpt-6.1-sol" and c3[0]["effort"] == "high" and not c3[0]["demoted"], f"level 3 codex: {c3[0]}")
    check(c3[1]["model"] == "claude-opus-5-6" and c3[1]["demoted"], f"level 3 claude: {c3[1]}")
    check(c3[2]["model"] == "claude-opus-5-5-high" and c3[2]["demoted"], f"level 3 agy-claude: {c3[2]}")

    # Level 3 for Audit on claude reviewing agy-gemini ticket (gemini demoted): codex > agy-claude > agy-gemini
    ca = provider_fallback.resolve_ranked_candidates(
        ranking=ranking, level=3, cur_provider="claude",
        demoted_families={"gemini"},
        available_models_by_provider=DETERMINISTIC_MODELS,
    )
    check([c["provider"] for c in ca] == ["codex", "agy-claude", "agy-gemini"], f"audit demoted gemini: {ca}")
    check(not ca[0]["demoted"] and not ca[1]["demoted"] and ca[2]["demoted"], f"audit demoted flags: {ca}")

    # Exclusions respected
    cx = provider_fallback.resolve_ranked_candidates(
        ranking=ranking, level=2, cur_provider="agy-gemini",
        exclude=frozenset({"codex"}),
        available_models_by_provider=DETERMINISTIC_MODELS,
    )
    check([c["provider"] for c in cx] == ["claude", "agy-claude"], f"excluded codex: {cx}")


def _write_hook(state_dir: Path, target: str, state: str = "idle", source: str = "test") -> None:
    safe = target.replace(":", "_")
    (state_dir / f"{safe}.json").write_text(
        json.dumps({"target": target, "state": state, "source": source, "updated_at": time.time()}),
        encoding="utf-8",
    )


def _create_hold(conn: psycopg.Connection[Any], role: str, runtime: str, *, limit: str = "", minutes: int = 30) -> int:
    row = conn.execute("SELECT generation FROM ticket_board.role_runtime_assignments WHERE role = %s", (role,)).fetchone()
    gen = int(row[0])
    deadline = datetime.now(timezone.utc) + timedelta(minutes=minutes)
    evidence = {"limit": limit, "message": "quota held"} if limit else {"message": "quota held"}
    hid = conn.execute(
        "INSERT INTO ticket_board.provider_quota_holds (role, runtime, generation, state, deadline, reset_at, evidence, evidence_at) "
        "VALUES (%s, %s, %s, 'held', %s, %s, %s::jsonb, clock_timestamp()) RETURNING id",
        (role, runtime, gen, deadline, deadline, json.dumps(evidence)),
    ).fetchone()[0]
    return int(hid)


def test_end_to_end_ranked_fallbacks(cluster: Any, tmp: Path) -> None:
    wf_doc = router_setup.with_router(_base_ranked_workflow(), runtime="agy")
    wf_doc = documentation_gate.with_documentation_gate(wf_doc, librarian={"runtime": "agy", "target": "pgu-librarian:0.0"})
    for r in wf_doc["roles"]:
        if r["name"] == "router":
            r["ephemeral"] = True
            r["fallbacks"] = "ranked"
            r["fallback_level"] = 2
        elif r["name"] == "librarian":
            r["ephemeral"] = True
            r["fallbacks"] = "ranked"
            r["fallback_level"] = 3

    admin_url = build_board(fixture, cluster, ROOT, "board")
    service_url = fixture.conninfo(cluster.socket_dir, cluster.port, "board", fixture.SERVICE_ROLE)
    listener_url = fixture.conninfo(cluster.socket_dir, cluster.port, "board", "ticket_board_listener")
    with psycopg.connect(admin_url, autocommit=True) as admin_conn:
        test_validation_and_runtime_parity(admin_conn)

    git_dir = Path(subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "--path-format=absolute", "--git-common-dir"], text=True).strip())
    app = fixture.TicketBoardApp(
        cluster.root / "frames", cluster.root / "assets",
        repo_root=ROOT, commit_git_dir=git_dir,
        project="pgu", ticket_prefix="PGU", database_url=service_url,
    )
    server = fixture.TicketBoardServer(("127.0.0.1", 0), app, director_notifier=fixture.QuietNotifier())
    fixture.TEST_WRITE_TOKEN = server.write_token
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base_url = f"http://127.0.0.1:{server.server_port}"
    wf_rev = 0
    app.apply_workflow(wf_doc, expected_revision=wf_rev, dry_run=False, caller_role="director")
    wf_rev += 1

    try:
        live_pids: set[tuple[int, int]] = set()
        app.runtime_process_live = staticmethod(lambda pid, start: (int(pid), int(start)) in live_pids)
        targets = {r["name"]: r["target"] for r in wf_doc["roles"] if r.get("target")}
        gens: dict[str, int] = {}

        def reg(role: str, runtime: str, pid: int, start: int = 100) -> dict[str, Any]:
            live_pids.add((pid, start))
            res = app.register_runtime_assignment(
                role=role, runtime=runtime, target=targets[role],
                worktree=str(tmp), session_dir=str(tmp / "sess"),
                process_pid=pid, process_start_time=start, process_uid=os.getuid(),
                expected_generation=gens.get(role, 0),
            )
            gens[role] = int(res["generation"])
            return res

        reg("director", "claude", 41000)
        reg("main", "agy", 41001)
        reg("audit", "claude", 41002)
        reg("router", "agy", 41003)
        reg("librarian", "agy", 41004)

        with psycopg.connect(listener_url, autocommit=True) as lconn:
            lconn.execute(
                "SELECT ticket_board.note_listener_health(%s, clock_timestamp(), clock_timestamp(), 'test', %s::jsonb)",
                (os.getpid(), json.dumps({
                    "director": {"pane_up": True, "process_live": True, "model": "claude-opus-5-6"},
                    "main": {"pane_up": True, "process_live": True, "model": "gemini-4-neon-medium"},
                    "audit": {"pane_up": True, "process_live": True, "model": "claude-opus-5-6"},
                    "router": {"pane_up": True, "process_live": True, "model": "gemini-4-neon-low"},
                    "librarian": {"pane_up": True, "process_live": True, "model": "gemini-4-neon-medium"},
                })),
            )

        # Create ticket T-1 in_progress assigned to main with complexity 2
        c1 = fixture.post_json(
            base_url, "/api/tickets/actions/create_ticket",
            {"title": "Ranked fallback ticket", "body": "Implementer ticket", "assignee": "director", "needs_audit": True},
            caller="director", expect=201,
        )
        t1 = c1["ticket"]["id"] if "ticket" in c1 else c1["id"]
        fixture.post_json(base_url, f"/api/tickets/{t1}/actions/route", {"assignee": "main"}, caller="director")
        fixture.post_json(
            base_url, f"/api/tickets/{t1}/actions/set_complexity",
            {"complexity": 2, "reason": "moderate design"}, caller="director",
        )

        state_dir = tmp / "listener-state"
        state_dir.mkdir(parents=True, exist_ok=True)
        for target in targets.values():
            _write_hook(state_dir, target, "idle", "test")
        store = nl.PaneHookStateStore(state_dir)
        gate = gate_mod.PaneActivityGate(state_store=store, process_table_reader=lambda: [])
        listener = nl.TicketBoardNotifyListener(
            conninfo=listener_url,
            sender=lambda _t, _m: None,
            activity_gate=gate.is_working,
            target_exists=lambda _t: True,
        )
        listener.ranked_available_models = DETERMINISTIC_MODELS
        switches: list[dict[str, Any]] = []
        next_pid = [42000]

        def fake_switcher(meta: dict[str, Any]) -> dict[str, Any]:
            switches.append(meta)
            next_pid[0] += 1
            if meta["action"] == "switch":
                reg(meta["role"], meta["fallback_runtime"], next_pid[0])
                return {"status": "switched", "runtime": meta["fallback_runtime"], "model": meta["fallback_model"]}
            reg(meta["role"], meta["primary_runtime"], next_pid[0])
            return {"status": "restored"}

        listener.fallback_switcher = fake_switcher
        orig_sess_live = nl.session_is_live
        nl.session_is_live = lambda ident: (ident.pid, ident.start_time) in live_pids
        env = {**os.environ, "TICKET_BOARD_FALLBACK_SWITCH_BACKOFF_SECONDS": "0"}
        try:
            with psycopg.connect(admin_url, autocommit=True) as aconn, psycopg.connect(listener_url, autocommit=True) as lconn:
                listener.refresh_workflow(lconn)
                # main is working on its ticket: only that moves with it (SYRD-1167).
                lconn.execute("SELECT ticket_board.record_role_session_clear(%s, 'main')", (t1,))

                # 1. Implementer on agy-gemini, Audit on claude -> demotes claude -> picks codex at level 2 (gpt-6.1-terra high)
                _create_hold(aconn, "main", "agy", limit="gemini")
                n = provider_fallback.run(listener, lconn, environ=env, clock=lambda: 1000.0)
                check(n == 1 and len(switches) == 1, f"expected 1 switch for main, got n={n}, switches={switches}")
                sw1 = switches[-1]
                check(sw1["fallback_runtime"] == "codex" and sw1["fallback_model"] == "gpt-6.1-terra", f"main should pick codex level 2: {sw1}")
                check(sw1["fallback_effort"] == "high", f"codex level 2 effort should be high: {sw1}")
                check(sw1["fallback_level"] == 2 and sw1["fallback_level_source"] == "ticket_complexity", f"level/source: {sw1}")

                # Verify GET /api/provider-fallbacks shows provider_ranking, fallback_level, fallback_level_source
                st = _get_json(f"{base_url}/api/provider-fallbacks")
                check(st.get("provider_ranking") == ["claude", "agy-gemini", "codex", "agy-claude"], f"provider_ranking in status: {st}")
                main_st = next(r for r in st["roles"] if r["role"] == "main")
                check(main_st["mode"] == "fallback" and main_st["fallback_level"] == 2 and main_st["fallback_level_source"] == "ticket_complexity", f"main status: {main_st}")
                active_main = next(a for a in st["active"] if a["role"] == "main")
                check(active_main["fallback_level"] == 2 and active_main["fallback_level_source"] == "ticket_complexity", f"active status: {active_main}")
                lines = provider_fallback_status.format_project_lines("pgu", st)
                check(any("level 2 from ticket complexity" in line for line in lines), f"status CLI lines: {lines}")

                # Verify ticket_role_sessions recorded actual runtime/model/effort/complexity for SYRD-1037
                prov = _dec_json(lconn.execute("SELECT ticket_board.ticket_provider_record(%s)", (t1,)).fetchone()[0])
                check(prov is not None and any(
                    s["role"] == "main" and s["runtime"] == "codex" and s["model"] == "gpt-6.1-terra"
                    and s["effort"] == "high" and s["complexity"] == 2 and s["provider_mode"] == "fallback"
                    for s in prov["sessions"]
                ), f"session record missing fallback runtime/model/effort/complexity: {prov}")
                check(not prov["cross_model_fallback"], f"codex vs claude should NOT raise cross_model flag: {prov}")

                # 2. Now codex ALSO hits a hold while main is on codex -> main must take same-family claude (rather than waiting)
                # AND raise ticket_cross_model_flags!
                _create_hold(aconn, "main", "codex")
                n2 = provider_fallback.run(listener, lconn, environ=env, clock=lambda: 2000.0)
                check(n2 == 1, f"main should fall back from codex to claude (same family), got {n2}")
                sw2 = switches[-1]
                check(sw2["fallback_runtime"] == "claude" and sw2["fallback_model"] == "claude-sonnet-5-6", f"expected claude level 2: {sw2}")
                prov2 = _dec_json(lconn.execute("SELECT ticket_board.ticket_provider_record(%s)", (t1,)).fetchone()[0])
                check(prov2["cross_model_fallback"] is True, f"same-family pick claude vs audit claude must raise flag: {prov2}")

                # 3. Router (fixed fallback_level=2) and Librarian (fixed fallback_level=3)
                # Return main to agy-gemini and clear codex hold so claude is top-ranked and un-demoted.
                aconn.execute("UPDATE ticket_board.provider_quota_holds SET state = 'ended', end_reason = 'test_clear', deadline = clock_timestamp() - interval '1 minute' WHERE runtime = 'codex'")
                lconn.execute("SELECT ticket_board.end_role_fallback('main', 'test_reset', false)")
                reg("main", "agy", 43501)
                _create_hold(aconn, "router", "agy", limit="gemini")
                nr = provider_fallback.run(listener, lconn, environ=env, clock=lambda: 3000.0)
                check(nr == 1, f"router switch expected, got {nr}")
                sw_r = switches[-1]
                check(sw_r["role"] == "router" and sw_r["fallback_runtime"] == "claude" and sw_r["fallback_model"] == "claude-sonnet-5-6", f"router level 2: {sw_r}")
                check(sw_r["fallback_level"] == 2 and sw_r["fallback_level_source"] == "role_level", f"router level/source: {sw_r}")

                _create_hold(aconn, "librarian", "agy", limit="gemini")
                nl_res = provider_fallback.run(listener, lconn, environ=env, clock=lambda: 4000.0)
                check(nl_res == 1, f"librarian switch expected, got {nl_res}")
                sw_l = switches[-1]
                check(sw_l["role"] == "librarian" and sw_l["fallback_runtime"] == "claude" and sw_l["fallback_model"] == "claude-opus-5-6", f"librarian level 3: {sw_l}")
                check(sw_l["fallback_level"] == 3 and sw_l["fallback_level_source"] == "role_level", f"librarian level/source: {sw_l}")

                # 4. Reordering provider_ranking changes every ranked role's next switch WITHOUT editing any role!
                wf_reordered = copy.deepcopy(wf_doc)
                wf_reordered["provider_ranking"] = ["codex", "agy-gemini", "claude", "agy-claude"]
                app.apply_workflow(wf_reordered, expected_revision=wf_rev, dry_run=False, caller_role="director")
                wf_rev += 1
                listener.refresh_workflow(lconn)
                lconn.execute("SELECT ticket_board.end_role_fallback('librarian', 'test_reset', false)")
                reg("librarian", "agy", 44001)
                _create_hold(aconn, "librarian", "agy", limit="gemini")
                nl_re = provider_fallback.run(listener, lconn, environ=env, clock=lambda: 5000.0)
                check(nl_re == 1, f"librarian reordered switch expected, got {nl_re}")
                sw_l2 = switches[-1]
                check(sw_l2["role"] == "librarian" and sw_l2["fallback_runtime"] == "codex" and sw_l2["fallback_model"] == "gpt-6.1-sol",
                      f"reordered ranking should send librarian to codex level 3 without editing role: {sw_l2}")

                # 5. Reverse direction: Audit on claude reviewing a ticket implemented on agy-gemini -> demotes gemini -> codex > agy-claude > agy-gemini
                fixture.post_json(base_url, f"/api/tickets/{t1}/actions/cancel", {}, caller="director")
                app.apply_workflow(wf_doc, expected_revision=wf_rev, dry_run=False, caller_role="director")
                wf_rev += 1
                listener.refresh_workflow(lconn)
                c2 = fixture.post_json(
                    base_url, "/api/tickets/actions/create_ticket",
                    {"title": "Audit fallback ticket", "body": "Implemented on agy-gemini", "assignee": "director", "needs_audit": True, "needs_documentation": False},
                    caller="director", expect=201,
                )
                t2 = c2["ticket"]["id"] if "ticket" in c2 else c2["id"]
                fixture.post_json(base_url, f"/api/tickets/{t2}/actions/route", {"assignee": "main"}, caller="director")
                fixture.post_json(
                    base_url, f"/api/tickets/{t2}/actions/submit_to_audit_without_commit",
                    {"reason": "move to audit for SYRD-1039 test"}, caller="main",
                )
                aconn.execute("UPDATE ticket_board.provider_quota_holds SET state = 'ended', end_reason = 'test_clear', deadline = clock_timestamp() - interval '1 minute'")
                lconn.execute(
                    "SELECT ticket_board.note_ticket_role_session(%s, 'main', 'agy', 'gemini-4-neon-medium', '', 1, NULL)",
                    (t2,),
                )
                lconn.execute("SELECT ticket_board.record_role_session_clear(%s, 'audit')", (t2,))  # audit is reviewing it
                _create_hold(aconn, "audit", "claude")
                na1 = provider_fallback.run(listener, lconn, environ=env, clock=lambda: 6000.0)
                check(na1 == 1, f"audit should switch to codex (gemini demoted), got {na1}")
                sw_a1 = switches[-1]
                check(sw_a1["role"] == "audit" and sw_a1["fallback_runtime"] == "codex" and sw_a1["fallback_model"] == "gpt-6.1-sol",
                      f"audit should pick codex level 3 ahead of agy-gemini: {sw_a1}")
                check(sw_a1["fallback_level"] == 3 and sw_a1["fallback_level_source"] == "role_level", f"audit level/source: {sw_a1}")

                # Now hold codex and agy-claude so Audit MUST take same-family agy-gemini -> raises cross-model flag!
                _create_hold(aconn, "audit", "codex")
                _create_hold(aconn, "router", "agy", limit="claude")
                na2 = provider_fallback.run(listener, lconn, environ=env, clock=lambda: 7000.0)
                check(na2 == 1, f"audit should take same-family agy-gemini when others held, got {na2}")
                sw_a2 = switches[-1]
                check(sw_a2["role"] == "audit" and sw_a2["fallback_runtime"] == "agy" and sw_a2["fallback_model"] == "gemini-4-neon-medium",
                      f"audit same-family pick should be agy-gemini level 3: {sw_a2}")
                prov_t2 = _dec_json(lconn.execute("SELECT ticket_board.ticket_provider_record(%s)", (t2,)).fetchone()[0])
                check(prov_t2["cross_model_fallback"] is True, f"audit same-family pick matching main's agy-gemini must raise flag: {prov_t2}")

                # 6. Dynamic "at the switch" demotion: Audit's configured primary is claude, but at the switch
                # Audit is currently running on a fallback to codex (openai) -> main on agy-gemini must demote openai
                # and pick claude FIRST (not codex)!
                fixture.post_json(base_url, f"/api/tickets/{t2}/actions/defer", {}, caller="director")
                c_dyn = fixture.post_json(
                    base_url, "/api/tickets/actions/create_ticket",
                    {"title": "Dynamic demotion ticket", "body": "Audit currently on codex fallback", "assignee": "director", "needs_audit": True, "needs_documentation": False},
                    caller="director", expect=201,
                )
                t_dyn = c_dyn["ticket"]["id"] if "ticket" in c_dyn else c_dyn["id"]
                fixture.post_json(base_url, f"/api/tickets/{t_dyn}/actions/route", {"assignee": "main"}, caller="director")
                fixture.post_json(
                    base_url, f"/api/tickets/{t_dyn}/actions/set_complexity",
                    {"complexity": 2, "reason": "moderate design"}, caller="director",
                )
                aconn.execute("UPDATE ticket_board.provider_quota_holds SET state = 'ended', end_reason = 'test_clear', deadline = clock_timestamp() - interval '1 minute'")
                lconn.execute("SELECT ticket_board.end_role_fallback('main', 'test_reset', false)")
                lconn.execute("SELECT ticket_board.end_role_fallback('audit', 'test_reset', false)")
                reg("main", "agy", 44501)
                reg("audit", "codex", 44502)
                lconn.execute(
                    "SELECT ticket_board.record_role_fallback_switch("
                    "'audit', 1, 'claude', 'claude-opus-5-6', 'claude', 'claude-opus-5-6', "
                    "'codex', 'gpt-6.1-sol', 'high', NULL, clock_timestamp() + interval '30 minutes', 'provider_quota_hold', 3, 'role_level')"
                )
                _create_hold(aconn, "main", "agy", limit="gemini")
                n_dyn = provider_fallback.run(listener, lconn, environ=env, clock=lambda: 7500.0)
                check(n_dyn == 1, f"main dynamic demotion switch expected, got {n_dyn}")
                sw_dyn = switches[-1]
                check(sw_dyn["role"] == "main" and sw_dyn["fallback_runtime"] == "claude" and sw_dyn["fallback_model"] == "claude-sonnet-5-6",
                      f"when audit is on codex fallback at switch, main should demote openai and pick claude: {sw_dyn}")

                # 7. Unrated ticket for implementer with no model-form entries -> no fallback; with entries -> uses entries
                fixture.post_json(base_url, f"/api/tickets/{t_dyn}/actions/cancel", {}, caller="director")
                c3 = fixture.post_json(
                    base_url, "/api/tickets/actions/create_ticket",
                    {"title": "Unrated ticket", "body": "No complexity set", "assignee": "director", "needs_audit": True},
                    caller="director", expect=201,
                )
                t3 = c3["ticket"]["id"] if "ticket" in c3 else c3["id"]
                fixture.post_json(base_url, f"/api/tickets/{t3}/actions/route", {"assignee": "main"}, caller="director")
                aconn.execute("UPDATE ticket_board.provider_quota_holds SET state = 'ended', end_reason = 'test_clear', deadline = clock_timestamp() - interval '1 minute'")
                for rname in ("main", "audit", "router", "librarian"):
                    lconn.execute("SELECT ticket_board.end_role_fallback(%s, 'test_reset', false)", (rname,))
                reg("main", "agy", 45001)
                _create_hold(aconn, "main", "agy", limit="gemini")
                n_unrated = provider_fallback.run(listener, lconn, environ=env, clock=lambda: 8000.0)
                check(n_unrated == 0, f"unrated ticket with fallbacks='ranked' (no entries) should not switch, got {n_unrated}")

                wf_with_entries = copy.deepcopy(wf_doc)
                for r in wf_with_entries["roles"]:
                    if r["name"] == "main":
                        r["fallbacks"] = {
                            "mode": "ranked",
                            "entries": [{"runtime": "codex", "model": "gpt-6.1-terra", "effort": "high"}],
                        }
                app.apply_workflow(wf_with_entries, expected_revision=wf_rev, dry_run=False, caller_role="director")
                wf_rev += 1
                listener.refresh_workflow(lconn)
                n_entries = provider_fallback.run(listener, lconn, environ=env, clock=lambda: 9000.0)
                check(n_entries == 1, f"unrated ticket with model-form entries should fall back to entries, got {n_entries}")
                sw_e = switches[-1]
                check(sw_e["role"] == "main" and sw_e["fallback_runtime"] == "codex" and sw_e["fallback_model"] == "gpt-6.1-terra",
                      f"unrated entries pick: {sw_e}")
                check(sw_e["fallback_level"] is None and sw_e["fallback_level_source"] == "", f"unrated entries have no level: {sw_e}")

                # 8. Ranked role's `entries` preserve `billing: "api_credits"` in record_role_fallback_switch & status (Audit #3)
                # SYRD-1180: Hermes on a commercial project needs a known allowed host in its configuration.
                hermes_cfg = tmp / ".hermes"
                hermes_cfg.mkdir(parents=True, exist_ok=True)
                (hermes_cfg / "config.yaml").write_text("model:\n  provider: ollama-cloud\n", encoding="utf-8")
                wf_credits = copy.deepcopy(wf_doc)
                for r in wf_credits["roles"]:
                    if r["name"] == "main":
                        r["fallbacks"] = {
                            "mode": "ranked",
                            "entries": [{"runtime": "hermes", "model": "claude-opus-5-6", "billing": "api_credits"}],
                        }
                app.apply_workflow(wf_credits, expected_revision=wf_rev, dry_run=False, caller_role="director")
                wf_rev += 1
                listener.refresh_workflow(lconn)
                aconn.execute("UPDATE ticket_board.provider_quota_holds SET state = 'ended', end_reason = 'test_clear', deadline = clock_timestamp() - interval '1 minute'")
                lconn.execute("SELECT ticket_board.end_role_fallback('main', 'test_reset', false)")
                reg("main", "agy", 45501)
                _create_hold(aconn, "main", "agy", limit="gemini")
                prev_home = os.environ.get("HOME")
                os.environ["HOME"] = str(tmp)
                try:
                    n_cred = provider_fallback.run(listener, lconn, environ=env, clock=lambda: 9500.0)
                finally:
                    if prev_home is None:
                        os.environ.pop("HOME", None)
                    else:
                        os.environ["HOME"] = prev_home
                check(n_cred == 1, f"unrated api_credits entry switch expected, got {n_cred}")
                st_cred = _get_json(f"{base_url}/api/provider-fallbacks")
                main_cred = next(r for r in st_cred["roles"] if r["role"] == "main")
                check(main_cred["active_billing"] == "api_credits", f"ranked entries lost billing: {main_cred}")
                check(main_cred["active_allowance"] == "anthropic_api_credits", f"ranked entries lost allowance: {main_cred}")
                check(isinstance(main_cred.get("credits_allowance"), dict) and main_cred["credits_allowance"]["position"] == "fallback",
                      f"ranked entries lost credits_allowance: {main_cred}")

                # 9. Listener RBAC: gate check (`needs_inspection=False` must NOT demote Inspector's Gemini) (Audit #1 & #5)
                fixture.post_json(base_url, f"/api/tickets/{t3}/actions/cancel", {}, caller="director")
                wf_gate = copy.deepcopy(wf_doc)
                for r in wf_gate["roles"]:
                    if r["name"] == "main":
                        r["runtime"] = "codex"
                        r["fallbacks"] = "ranked"
                    elif r["name"] == "inspector":
                        r["runtime"] = "agy"
                        r["active"] = True
                app.apply_workflow(wf_gate, expected_revision=wf_rev, dry_run=False, caller_role="director")
                wf_rev += 1
                listener.refresh_workflow(lconn)
                c_gate = fixture.post_json(
                    base_url, "/api/tickets/actions/create_ticket",
                    {"title": "No inspection ticket", "body": "Only needs audit", "assignee": "director",
                     "needs_inspection": False, "needs_audit": True, "needs_documentation": False},
                    caller="director", expect=201,
                )
                t_gate = c_gate["ticket"]["id"] if "ticket" in c_gate else c_gate["id"]
                fixture.post_json(base_url, f"/api/tickets/{t_gate}/actions/route", {"assignee": "main"}, caller="director")
                fixture.post_json(
                    base_url, f"/api/tickets/{t_gate}/actions/set_complexity",
                    {"complexity": 2, "reason": "moderate design"}, caller="director",
                )
                aconn.execute("UPDATE ticket_board.provider_quota_holds SET state = 'ended', end_reason = 'test_clear', deadline = clock_timestamp() - interval '1 minute'")
                for rname in ("main", "audit", "router", "librarian"):
                    lconn.execute("SELECT ticket_board.end_role_fallback(%s, 'test_reset', false)", (rname,))
                reg("main", "codex", 46001)
                reg("audit", "claude", 46002)
                reg("inspector", "agy", 46003)
                listener.refresh_workflow(lconn)
                _create_hold(aconn, "main", "codex")
                n_gate = provider_fallback.run(listener, lconn, environ=env, clock=lambda: 10000.0)
                check(n_gate == 1, f"gate check switch expected, got {n_gate}")
                sw_gate = switches[-1]
                check(sw_gate["fallback_runtime"] == "agy" and sw_gate["fallback_model"] == "gemini-4-neon-low",
                      f"needs_inspection=False must not demote inspector's gemini (should pick agy-gemini, not claude): {sw_gate}")

                # 10. Listener RBAC: review_scope check (out-of-scope sec_inspector on agy-gemini must NOT demote gemini) (Audit #1 & #5)
                wf_scope = copy.deepcopy(wf_gate)
                wf_scope["flags"]["security_review"] = {"kind": "gate", "default": False}
                for r in wf_scope["roles"]:
                    if r["name"] == "inspector":
                        r["runtime"] = "claude"
                wf_scope["roles"].append({
                    "name": "sec_inspector",
                    "label": "Security Inspector",
                    "kind": "reviewer",
                    "active": True,
                    "capabilities": ["add_comment"],
                    "runtime": "agy",
                    "target": "pgu-sec_inspector:0.0",
                    "review_scope": {"flag": "security_review"},
                })
                for s in wf_scope["stages"]:
                    if s["name"] == "inspection":
                        s["owners"] = list(dict.fromkeys([*s["owners"], "sec_inspector"]))
                targets["sec_inspector"] = "pgu-sec_inspector:0.0"
                _write_hook(state_dir, "pgu-sec_inspector:0.0", "idle", "test")
                app.apply_workflow(wf_scope, expected_revision=wf_rev, dry_run=False, caller_role="director")
                wf_rev += 1
                reg("inspector", "claude", 46100)
                reg("sec_inspector", "agy", 46102)
                listener.refresh_workflow(lconn)
                fixture.post_json(base_url, f"/api/tickets/{t_gate}/actions/cancel", {}, caller="director")
                c_sc = fixture.post_json(
                    base_url, "/api/tickets/actions/create_ticket",
                    {"title": "Scoped ticket", "body": "Inspection on, security_review off", "assignee": "director",
                     "needs_inspection": True, "needs_audit": True, "needs_documentation": False},
                    caller="director", expect=201,
                )
                t_sc = c_sc["ticket"]["id"] if "ticket" in c_sc else c_sc["id"]
                fixture.post_json(base_url, f"/api/tickets/{t_sc}/actions/route", {"assignee": "main"}, caller="director")
                fixture.post_json(
                    base_url, f"/api/tickets/{t_sc}/actions/set_complexity",
                    {"complexity": 2, "reason": "moderate design"}, caller="director",
                )
                aconn.execute("UPDATE ticket_board.provider_quota_holds SET state = 'ended', end_reason = 'test_clear', deadline = clock_timestamp() - interval '1 minute'")
                lconn.execute("SELECT ticket_board.end_role_fallback('main', 'test_reset', false)")
                reg("main", "codex", 46101)
                listener.refresh_workflow(lconn)
                _create_hold(aconn, "main", "codex")
                n_sc = provider_fallback.run(listener, lconn, environ=env, clock=lambda: 10500.0)
                check(n_sc == 1, f"review_scope switch expected, got {n_sc}")
                sw_sc = switches[-1]
                check(sw_sc["fallback_runtime"] == "agy" and sw_sc["fallback_model"] == "gemini-4-neon-low",
                      f"out-of-scope sec_inspector must not demote gemini: {sw_sc}")

                # 11. Listener RBAC: Audit with single ticket implemented on Codex while active implementers run Gemini (Audit #1 & #5)
                fixture.post_json(base_url, f"/api/tickets/{t_sc}/actions/cancel", {}, caller="director")
                wf_doc["flags"]["security_review"] = {"kind": "gate", "default": False}
                wf_doc["roles"].append({
                    "name": "sec_inspector",
                    "label": "Security Inspector",
                    "kind": "reviewer",
                    "active": False,
                    "capabilities": ["add_comment"],
                    "runtime": None,
                    "target": None,
                })
                app.apply_workflow(wf_doc, expected_revision=wf_rev, dry_run=False, caller_role="director")
                wf_rev += 1
                listener.refresh_workflow(lconn)
                reg("main", "agy", 46201)
                reg("audit", "claude", 46202)
                c_cod = fixture.post_json(
                    base_url, "/api/tickets/actions/create_ticket",
                    {"title": "Codex-implemented ticket", "body": "Impl on codex", "assignee": "director",
                     "needs_audit": True, "needs_documentation": False},
                    caller="director", expect=201,
                )
                t_cod = c_cod["ticket"]["id"] if "ticket" in c_cod else c_cod["id"]
                fixture.post_json(base_url, f"/api/tickets/{t_cod}/actions/route", {"assignee": "main"}, caller="director")
                fixture.post_json(
                    base_url, f"/api/tickets/{t_cod}/actions/submit_to_audit_without_commit",
                    {"reason": "move to audit"}, caller="main",
                )
                aconn.execute("UPDATE ticket_board.provider_quota_holds SET state = 'ended', end_reason = 'test_clear', deadline = clock_timestamp() - interval '1 minute'")
                lconn.execute("SELECT ticket_board.end_role_fallback('main', 'test_reset', false)")
                lconn.execute("SELECT ticket_board.end_role_fallback('audit', 'test_reset', false)")
                lconn.execute(
                    "SELECT ticket_board.note_ticket_role_session(%s, 'main', 'codex', 'gpt-6.1-sol', '', 1, NULL)",
                    (t_cod,),
                )
                _create_hold(aconn, "audit", "claude")
                n_cod = provider_fallback.run(listener, lconn, environ=env, clock=lambda: 11000.0)
                check(n_cod == 1, f"audit codex-ticket switch expected, got {n_cod}")
                sw_cod = switches[-1]
                check(sw_cod["role"] == "audit" and sw_cod["fallback_runtime"] == "agy" and sw_cod["fallback_model"] == "gemini-4-neon-medium",
                      f"audit must demote ticket's codex session (not active implementer's gemini) and pick agy-gemini: {sw_cod}")

                # 12. Audit with MULTIPLE tickets in queue uses the ticket Audit has its latest session on (Audit #4)
                fixture.post_json(base_url, f"/api/tickets/{t_cod}/actions/defer", {}, caller="director")
                c_lo = fixture.post_json(
                    base_url, "/api/tickets/actions/create_ticket",
                    {"title": "Lower audit ticket (gemini)", "body": "Impl on gemini", "assignee": "director",
                     "needs_audit": True, "needs_documentation": False},
                    caller="director", expect=201,
                )
                t_lo = c_lo["ticket"]["id"] if "ticket" in c_lo else c_lo["id"]
                fixture.post_json(base_url, f"/api/tickets/{t_lo}/actions/route", {"assignee": "main"}, caller="director")
                fixture.post_json(
                    base_url, f"/api/tickets/{t_lo}/actions/submit_to_audit_without_commit",
                    {"reason": "to audit"}, caller="main",
                )
                c_hi = fixture.post_json(
                    base_url, "/api/tickets/actions/create_ticket",
                    {"title": "Higher audit ticket (codex)", "body": "Impl on codex", "assignee": "director",
                     "needs_audit": True, "needs_documentation": False},
                    caller="director", expect=201,
                )
                t_hi = c_hi["ticket"]["id"] if "ticket" in c_hi else c_hi["id"]
                fixture.post_json(base_url, f"/api/tickets/{t_hi}/actions/route", {"assignee": "app"}, caller="director")
                fixture.post_json(
                    base_url, f"/api/tickets/{t_hi}/actions/submit_to_audit_without_commit",
                    {"reason": "to audit"}, caller="app",
                )
                aconn.execute("UPDATE ticket_board.provider_quota_holds SET state = 'ended', end_reason = 'test_clear', deadline = clock_timestamp() - interval '1 minute'")
                lconn.execute("SELECT ticket_board.end_role_fallback('audit', 'test_reset', false)")
                reg("audit", "claude", 46301)
                lconn.execute("SELECT ticket_board.note_ticket_role_session(%s, 'main', 'agy', 'gemini-4-neon-medium', '', 1, NULL)", (t_lo,))
                lconn.execute("SELECT ticket_board.note_ticket_role_session(%s, 'app', 'codex', 'gpt-6.1-sol', '', 1, NULL)", (t_hi,))
                # 12a. Audit has NO session on either ticket: BOTH tickets' families (gemini + openai) must be demoted -> picks agy-claude
                _create_hold(aconn, "audit", "claude")
                n_nosess = provider_fallback.run(listener, lconn, environ=env, clock=lambda: 11400.0)
                check(n_nosess == 1, f"multi-ticket audit (no session) switch expected, got {n_nosess}")
                sw_nosess = switches[-1]
                check(sw_nosess["role"] == "audit" and sw_nosess["fallback_runtime"] == "agy" and sw_nosess["fallback_model"] == "claude-opus-5-5-high",
                      f"audit with no session must demote BOTH t_lo(gemini) and t_hi(openai) and pick agy-claude: {sw_nosess}")
                # 12b. Audit has sessions on BOTH tickets, latest on t_hi (higher ticket): demotes only t_hi's codex -> picks agy-gemini
                aconn.execute("UPDATE ticket_board.provider_quota_holds SET state = 'ended', end_reason = 'test_clear', deadline = clock_timestamp() - interval '1 minute'")
                lconn.execute("SELECT ticket_board.end_role_fallback('audit', 'test_reset', false)")
                reg("audit", "claude", 46302)
                lconn.execute("SELECT ticket_board.note_ticket_role_session(%s, 'audit', 'claude', 'claude-opus-5-6', 'sess-lo', 1, NULL)", (t_lo,))
                lconn.execute("SELECT ticket_board.note_ticket_role_session(%s, 'audit', 'claude', 'claude-opus-5-6', 'sess-hi', 1, NULL)", (t_hi,))
                _create_hold(aconn, "audit", "claude")
                n_multi = provider_fallback.run(listener, lconn, environ=env, clock=lambda: 11500.0)
                check(n_multi == 1, f"multi-ticket audit switch expected, got {n_multi}")
                sw_multi = switches[-1]
                check(sw_multi["role"] == "audit" and sw_multi["fallback_runtime"] == "agy" and sw_multi["fallback_model"] == "gemini-4-neon-medium",
                      f"audit must demote t_hi's codex family (latest of both sessions) and pick agy-gemini: {sw_multi}")
                fixture.post_json(base_url, f"/api/tickets/{t_lo}/actions/defer", {}, caller="director")
                fixture.post_json(base_url, f"/api/tickets/{t_hi}/actions/defer", {}, caller="director")
                # 12c. Commit-matching implementer session is preferred over a later non-matching session
                c_cm = fixture.post_json(
                    base_url, "/api/tickets/actions/create_ticket",
                    {"title": "Commit-match ticket", "body": "Impl commit on codex", "assignee": "director",
                     "needs_audit": True, "needs_documentation": False},
                    caller="director", expect=201,
                )
                t_cm = c_cm["ticket"]["id"] if "ticket" in c_cm else c_cm["id"]
                commit_sha = subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True).strip()
                reg("app", "codex", 46303)
                fixture.post_json(base_url, f"/api/tickets/{t_cm}/actions/route", {"assignee": "app"}, caller="director")
                fixture.post_json(base_url, f"/api/tickets/{t_cm}/actions/submit_to_audit", {"commit_hash": commit_sha}, caller="app")
                lconn.execute("SELECT ticket_board.note_ticket_role_session(%s, 'app', 'agy', 'gemini-4-neon-medium', '', 1, NULL)", (t_cm,))
                demoted_commit = provider_fallback_ranked.review_independence_demoted_families(
                    lconn, wf_doc, {"name": "audit"}, "audit", {}, {}, {}, [t_cm],
                    model_family_fn=provider_fallback.model_family, live_model_fn=provider_fallback._live_model,
                )
                check(demoted_commit == {"openai"}, f"commit-matching codex session must win over later gemini session: {demoted_commit}")
                fixture.post_json(base_url, f"/api/tickets/{t_cm}/actions/defer", {}, caller="director")

                # 13. `run()` respects exclusions, project_complexity_config mappings, allow_fable, and reserved ticket (Audit #5)

                # 13a. Exclusions in run(): main excludes codex -> skips codex and picks claude
                wf_excl = copy.deepcopy(wf_doc)
                for r in wf_excl["roles"]:
                    if r["name"] == "main":
                        r["fallbacks"] = {"mode": "ranked", "exclude": ["codex"]}
                app.apply_workflow(wf_excl, expected_revision=wf_rev, dry_run=False, caller_role="director")
                wf_rev += 1
                listener.refresh_workflow(lconn)
                c_ex = fixture.post_json(
                    base_url, "/api/tickets/actions/create_ticket",
                    {"title": "Excl ticket", "body": "Test exclude", "assignee": "director",
                     "needs_audit": True, "needs_documentation": False},
                    caller="director", expect=201,
                )
                t_ex = c_ex["ticket"]["id"] if "ticket" in c_ex else c_ex["id"]
                fixture.post_json(base_url, f"/api/tickets/{t_ex}/actions/route", {"assignee": "main"}, caller="director")
                fixture.post_json(base_url, f"/api/tickets/{t_ex}/actions/set_complexity", {"complexity": 2, "reason": "moderate"}, caller="director")
                aconn.execute("UPDATE ticket_board.provider_quota_holds SET state = 'ended', end_reason = 'test_clear', deadline = clock_timestamp() - interval '1 minute'")
                lconn.execute("SELECT ticket_board.end_role_fallback('main', 'test_reset', false)")
                lconn.execute("SELECT ticket_board.end_role_fallback('audit', 'test_reset', false)")
                reg("main", "agy", 46401)
                reg("audit", "claude", 46402)
                _create_hold(aconn, "main", "agy", limit="gemini")
                n_ex = provider_fallback.run(listener, lconn, environ=env, clock=lambda: 12000.0)
                check(n_ex == 1 and switches[-1]["fallback_runtime"] == "claude",
                      f"exclude=['codex'] must skip codex in run(): {switches[-1]}")

                # 13b. project_complexity_config mapping override in run()
                app.apply_workflow(wf_doc, expected_revision=wf_rev, dry_run=False, caller_role="director")
                wf_rev += 1
                listener.refresh_workflow(lconn)
                fixture.post_json(
                    base_url, "/api/tickets/actions/set_complexity_config",
                    {"mappings": {"codex": {"2": {"model": "gpt-6.1-custom-terra", "effort": "medium"}}}, "reason": "test override"},
                    caller="director",
                )
                aconn.execute("UPDATE ticket_board.provider_quota_holds SET state = 'ended', end_reason = 'test_clear', deadline = clock_timestamp() - interval '1 minute'")
                lconn.execute("SELECT ticket_board.end_role_fallback('main', 'test_reset', false)")
                reg("main", "agy", 46501)
                _create_hold(aconn, "main", "agy", limit="gemini")
                n_map = provider_fallback.run(listener, lconn, environ=env, clock=lambda: 12500.0)
                check(n_map == 1 and switches[-1]["fallback_model"] == "gpt-6.1-custom-terra" and switches[-1]["fallback_effort"] == "medium",
                      f"project_complexity_config mapping must apply in run(): {switches[-1]}")
                fixture.post_json(base_url, "/api/tickets/actions/set_complexity_config", {"mappings": {}, "reason": "clear override"}, caller="director")

                # 13c. allow_fable in run() (User opt-in -> picks Fable on claude)
                fixture.post_json(
                    base_url, f"/api/tickets/{t_ex}/actions/set_complexity",
                    {"allow_fable": True, "reason": "User enables Fable"}, caller="user",
                )
                listener.ranked_available_models = {**DETERMINISTIC_MODELS, "claude": ["claude-sonnet-5-6", "claude-fable-1"]}
                aconn.execute("UPDATE ticket_board.provider_quota_holds SET state = 'ended', end_reason = 'test_clear', deadline = clock_timestamp() - interval '1 minute'")
                lconn.execute("SELECT ticket_board.end_role_fallback('main', 'test_reset', false)")
                reg("main", "agy", 46601)
                # Put audit on codex fallback so claude is top-ranked and un-demoted
                reg("audit", "codex", 46602)
                lconn.execute(
                    "SELECT ticket_board.record_role_fallback_switch("
                    "'audit', 1, 'claude', 'claude-opus-5-6', 'claude', 'claude-opus-5-6', "
                    "'codex', 'gpt-6.1-sol', 'high', NULL, clock_timestamp() + interval '30 minutes', 'provider_quota_hold', 3, 'role_level')"
                )
                _create_hold(aconn, "main", "agy", limit="gemini")
                n_fab = provider_fallback.run(listener, lconn, environ=env, clock=lambda: 13000.0)
                check(n_fab == 1 and switches[-1]["fallback_runtime"] == "claude" and switches[-1]["fallback_model"] == "claude-fable-1",
                      f"allow_fable=True must pick Fable on claude in run(): {switches[-1]}")
                listener.ranked_available_models = DETERMINISTIC_MODELS

                # 13d. Reserved ticket complexity used when in_flight is empty (serial_focus)
                fixture.post_json(base_url, f"/api/tickets/{t_ex}/actions/set_complexity", {"complexity": 3, "reason": "hard"}, caller="director")
                fixture.post_json(
                    base_url, f"/api/tickets/{t_ex}/actions/submit_to_audit_without_commit",
                    {"reason": "in audit while reserved for main"}, caller="main",
                )
                aconn.execute("UPDATE ticket_board.provider_quota_holds SET state = 'ended', end_reason = 'test_clear', deadline = clock_timestamp() - interval '1 minute'")
                lconn.execute("SELECT ticket_board.end_role_fallback('main', 'test_reset', false)")
                lconn.execute("SELECT ticket_board.end_role_fallback('audit', 'test_reset', false)")
                reg("main", "agy", 46701)
                reg("audit", "claude", 46702)
                _create_hold(aconn, "main", "agy", limit="gemini")
                n_res = provider_fallback.run(listener, lconn, environ=env, clock=lambda: 13500.0)
                check(n_res == 1 and switches[-1]["fallback_level"] == 3 and switches[-1]["fallback_model"] == "gpt-6.1-sol",
                      f"reserved ticket in serial_focus must supply level 3: {switches[-1]}")

                # 14. Lazy + non-blocking `agy models` cache in listener loop (Audit #2)
                spawn_count = [0]

                class FakeSlowProc:
                    pid = 0

                    def poll(self) -> None:
                        return None  # still running!

                    def kill(self) -> None:
                        pass

                    def wait(self, timeout: float | None = None) -> int:
                        return 0

                def fake_spawn(*_a: Any, **_kw: Any) -> FakeSlowProc:
                    spawn_count[0] += 1
                    return FakeSlowProc()

                listener.ranked_available_models = None
                listener.agy_models_reader = None
                listener._agy_models_cache = provider_fallback_ranked.AgyModelsCache(spawn=fake_spawn)
                # 14a. When Codex is picked first, `agy models` is NEVER even spawned!
                aconn.execute("UPDATE ticket_board.provider_quota_holds SET state = 'ended', end_reason = 'test_clear', deadline = clock_timestamp() - interval '1 minute'")
                lconn.execute("SELECT ticket_board.end_role_fallback('main', 'test_reset', false)")
                reg("main", "agy", 46801)
                _create_hold(aconn, "main", "agy", limit="gemini")
                t0 = time.monotonic()
                n_lazy = provider_fallback.run(listener, lconn, environ=env, clock=lambda: 14000.0)
                elapsed = time.monotonic() - t0
                check(n_lazy == 1 and switches[-1]["fallback_runtime"] == "codex", f"lazy pick codex: {switches[-1]}")
                check(spawn_count[0] == 0, f"picking codex must not spawn `agy models`, got {spawn_count[0]}")
                check(elapsed < 0.5, f"listener pass took too long: {elapsed:.3f}s")

                # 14b. When an agy candidate IS reached, it spawns at most once non-blockingly and falls back to default immediately!
                aconn.execute("UPDATE ticket_board.provider_quota_holds SET state = 'ended', end_reason = 'test_clear', deadline = clock_timestamp() - interval '1 minute'")
                lconn.execute("SELECT ticket_board.end_role_fallback('main', 'test_reset', false)")
                lconn.execute("SELECT ticket_board.end_role_fallback('audit', 'test_reset', false)")
                reg("main", "agy", 46803)
                reg("audit", "claude", 46802)
                _create_hold(aconn, "audit", "claude")
                _create_hold(aconn, "main", "codex")  # hold codex so audit reaches agy-claude
                t1_nb = time.monotonic()
                n_nb = provider_fallback.run(listener, lconn, environ=env, clock=lambda: 14500.0)
                elapsed_nb = time.monotonic() - t1_nb
                check(n_nb == 1 and switches[-1]["fallback_runtime"] == "agy", f"non-blocking agy pick: {switches[-1]}")
                check(spawn_count[0] == 1, f"expected 1 non-blocking agy models spawn, got {spawn_count[0]}")
                check(elapsed_nb < 0.5, f"non-blocking agy pass stalled: {elapsed_nb:.3f}s")
                listener.ranked_available_models = DETERMINISTIC_MODELS
        finally:
            nl.session_is_live = orig_sess_live
    finally:
        server.shutdown()
        server.server_close()


def test_switch_helper_ranked_acceptance() -> None:
    """scripts/provider_fallback_switch.py accepts valid ranked targets and refuses excluded/unranked ones."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        role_cfg = team_launcher.RoleConfig(
            role="main",
            slot=1,
            detached=False,
            tmux_session="syrd-main",
            target="syrd:0.1",
            workdir=str(tmp_path),
            cli=["agy"],
            model="gemini-4-neon-medium",
            model_arg="--model",
            effort="",
            yolo=True,
            extra_args=[],
            resume_mode="flag",
            resume_flag="",
            resume_subcommand="",
            fresh_session_per_ticket=True,
            live_commands=["agy"],
            env={},
            unset_env=(),
        )
        proj_cfg = SimpleNamespace(
            project="syrd",
            board_url="http://127.0.0.1:1",
            run_as_user=os.environ.get("USER", "switchyard-agent"),
            role_state_isolation=False,
            roles=[role_cfg],
            session_dir=tmp_path / "sessions",
            session_root=tmp_path / "sessions",
            runtime_dir=tmp_path / "runtime",
        )
        wf_doc = {
            "provider_ranking": ["claude", "agy-gemini", "codex"],
            "roles": [{
                "name": "main",
                "active": True,
                "ephemeral": True,
                "runtime": "agy",
                "target": "syrd:0.1",
                "fallbacks": {"mode": "ranked", "exclude": ["claude"]},
            }],
        }

        class FakeResp:
            def __init__(self, payload: dict[str, Any]) -> None:
                self._data = json.dumps(payload).encode("utf-8")

            def read(self) -> bytes:
                return self._data

            def __enter__(self) -> "FakeResp":
                return self

            def __exit__(self, *args: Any) -> None:
                pass

        def fake_opener(url: str, timeout: float = 5.0) -> FakeResp:
            if url.endswith("/api/workflow"):
                return FakeResp({"document": wf_doc})
            if url.endswith("/api/runtime-assignments"):
                return FakeResp({"assignments": {}})
            if url.endswith("/api/reservations"):
                return FakeResp({"reservations": {}})
            if url.endswith("/api/execution-leases"):
                return FakeResp({"leases": []})
            if url.endswith("/api/provider-holds"):
                return FakeResp({"holds": []})
            return FakeResp({})

        # Excluded provider ('claude') must be refused before preflight/launch
        res_excl = provider_fallback_switch.switch_role(
            proj_cfg, config_path=tmp_path / "cfg.json", role_name="main", action="switch",
            runtime="claude", model="claude-opus-5-6", effort="high",
            opener=fake_opener, pane_state_dir=tmp_path / "state",
        )
        check(res_excl["status"] == "refused" and "ranked fallbacks" in res_excl["detail"],
              f"excluded provider should be refused: {res_excl}")

        # Unranked provider ('agy-claude' omitted from provider_ranking) must be refused
        res_unranked = provider_fallback_switch.switch_role(
            proj_cfg, config_path=tmp_path / "cfg.json", role_name="main", action="switch",
            runtime="agy", model="claude-opus-5-5-high",
            opener=fake_opener, pane_state_dir=tmp_path / "state",
        )
        check(res_unranked["status"] == "refused" and "ranked fallbacks" in res_unranked["detail"],
              f"unranked provider should be refused: {res_unranked}")

        # Positive tests: ranked targets (codex + effort, claude + effort, agy-claude) succeed and preserve effort (Audit #5)
        wf_all = {
            "provider_ranking": ["claude", "agy-gemini", "codex", "agy-claude"],
            "roles": [{
                "name": "main",
                "active": True,
                "ephemeral": True,
                "runtime": "agy",
                "target": "syrd:0.1",
                "fallbacks": "ranked",
            }],
        }
        reg_seq = [100]

        def ok_opener(url: str, timeout: float = 5.0) -> FakeResp:
            if url.endswith("/api/workflow"):
                return FakeResp({"document": wf_all})
            if url.endswith("/api/runtime-assignments"):
                return FakeResp({"assignments": {"main": {"role": "main", "process_pid": reg_seq[0], "process_start_time": 999}}})
            if url.endswith("/api/reservations"):
                return FakeResp({"reservations": {}})
            if url.endswith("/api/execution-leases"):
                return FakeResp({"leases": []})
            if url.endswith("/api/provider-holds"):
                return FakeResp({"holds": []})
            return FakeResp({})

        from scripts import role_restart
        orig_preflight = role_restart.launch_preflight
        orig_await = role_restart._await_registration
        orig_reconn = role_restart.reconnect_slots
        orig_pane_pid = team_launcher.pane_pid_for_role
        started_roles: list[Any] = []

        def fake_ensure(target_role: Any, **_kw: Any) -> int:
            started_roles.append(target_role)
            reg_seq[0] += 1
            return 0

        role_restart.launch_preflight = lambda *_a, **_kw: []
        role_restart._await_registration = lambda *_a, **_kw: {"process_pid": reg_seq[0]}
        role_restart.reconnect_slots = lambda *_a, **_kw: None
        team_launcher.pane_pid_for_role = lambda *_a, **_kw: None
        try:
            for rt, md, eff in [
                ("codex", "gpt-6.1-sol", "high"),
                ("claude", "claude-opus-5-6", "high"),
                ("agy", "claude-opus-5-5-high", ""),
            ]:
                ans = provider_fallback_switch.switch_role(
                    proj_cfg, config_path=tmp_path / "cfg.json", role_name="main", action="switch",
                    runtime=rt, model=md, effort=eff,
                    opener=ok_opener, ensure=fake_ensure, pane_state_dir=tmp_path / "state",
                )
                check(ans["status"] == "switched" and ans["runtime"] == rt and ans["model"] == md and ans["effort"] == eff,
                      f"ranked switch helper failed for {rt}/{md}/{eff}: {ans}")
                launched = started_roles[-1]
                check(launched.cli == [rt] and launched.model == md and launched.effort == eff,
                      f"launched RoleConfig mismatch for {rt}/{md}/{eff}: {launched}")
        finally:
            role_restart.launch_preflight = orig_preflight
            role_restart._await_registration = orig_await
            role_restart.reconnect_slots = orig_reconn
            team_launcher.pane_pid_for_role = orig_pane_pid


def test_agy_models_cache_and_lookup_warning() -> None:
    """AgyModelsCache timeout (8s), failure backoff (60s), refresh (300s), and lookup-failure warning."""
    procs: list[Any] = []

    class FakeProc:
        def __init__(self, rc: int | None, out_file: Any, text: str = "") -> None:
            self.pid = 0
            self.rc = rc
            self.killed = False
            if text:
                out_file.write(text)
                out_file.flush()

        def poll(self) -> int | None:
            return self.rc

        def kill(self) -> None:
            self.killed = True

        def wait(self, timeout: float | None = None) -> int:
            return -9 if self.killed else (self.rc or 0)

    plan = iter([
        (None, ""),  # 1: hangs -> killed at +8s
        (0, "gemini-4-neon-medium\nclaude-opus-5-5-high\n"),  # 2: succeeds at +60s
        (0, "gemini-4-neon-high\n"),  # 3: refreshes at +300s
    ])

    def fake_spawn(_cmd: Any, **kw: Any) -> FakeProc:
        rc, txt = next(plan)
        p = FakeProc(rc, kw["stdout"], txt)
        procs.append(p)
        return p

    cache = provider_fallback_ranked.AgyModelsCache(spawn=fake_spawn)
    check(cache.get_models(100.0) == [] and len(procs) == 1, "initial trigger spawns once")
    cache.reap(107.9)
    check(not procs[0].killed, "must not kill before 8s timeout")
    cache.reap(108.0)
    check(procs[0].killed, "must kill hung `agy models` at 8s timeout")
    cache.get_models(167.9)
    check(len(procs) == 1, "must wait 60s backoff after failure")
    cache.get_models(168.0)
    check(len(procs) == 2, "must respawn after 60s backoff")
    check(cache.get_models(169.0) == ["gemini-4-neon-medium", "claude-opus-5-5-high"], "must parse completed models")
    cache.get_models(468.9)
    check(len(procs) == 2, "must not refresh before 300s")
    cache.get_models(469.0)
    check(len(procs) == 3, "must refresh at 300s")
    check(cache.get_models(470.0) == ["gemini-4-neon-high"], "must return refreshed models")

    # Lookup failure must log a warning and return empty set
    warnings: list[str] = []

    class BrokenConn:
        def execute(self, *_a: Any, **_kw: Any) -> Any:
            raise RuntimeError("db unavailable")

    class CaptureLog:
        def warning(self, msg: str, *args: Any) -> None:
            warnings.append(msg % args if args else msg)

    got = provider_fallback_ranked.review_independence_demoted_families(
        BrokenConn(), {}, {"name": "audit"}, "audit", {}, {}, {}, ["SYRD-1"],
        model_family_fn=provider_fallback.model_family, live_model_fn=provider_fallback._live_model,
        logger=CaptureLog(),
    )
    check(got == set() and len(warnings) == 1 and "context lookup failed" in warnings[0].lower(),
          f"lookup failure must log warning and return empty set: got={got}, warnings={warnings}")


def main() -> int:
    test_ranked_candidate_resolution_levels()
    test_switch_helper_ranked_acceptance()
    test_agy_models_cache_and_lookup_warning()
    with tempfile.TemporaryDirectory(prefix="syrd1039-") as raw_tmp:
        tmp = Path(raw_tmp)
        with temporary_cluster(prefix="syrd1039-", shutdown="immediate") as cluster:
            test_end_to_end_ranked_fallbacks(cluster, tmp / "e2e")
    print(f"OK: SYRD-1039 ranked provider fallback suite ({CHECKS} checks passed)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
