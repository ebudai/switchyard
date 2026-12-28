#!/usr/bin/env python3
"""SYRD-1036: per-ticket complexity (1 to 3), model/effort selection, calibration, and token usage.

Covers every requirement from SYRD-1036 and the User's 2026-12-21 decisions:
* Per-runtime & per-family model/effort resolution (`claude`, `agy` Gemini, `agy` Claude including
  level-1 no-change, `codex` preferring GPT-6.1 over 6/5.6); Fable strictly blocked unless User-enabled.
* Router sets complexity (1-3) + required one-line reason inside `router-assign` in a single write;
  bare number refused; undefined ticket left unrated (no default); `router-return` sets no complexity;
  Director override recorded as a correction; User edits from Board UI & alone may enable Fable.
* Ephemeral implementers only: listener switches model/effort at fresh-session boundary (and returns
  to configured baseline on unrated ticket); non-ephemeral implementers record why complexity was
  ignored; reviewers (`audit`, `inspector`, `librarian`, `router`, `director`, `research`) untouched.
* Review independence: same-family check triggers a visible ticket flag + one Director notice when
  a complexity-selected model shares a family with an applicable reviewer.
* Audit calibration verdicts (`fit`, `too_high`, `too_low`, `unrated`) on sign-off/kick-back +
  optional +1 raise (max 3) on kick-back (undoable by Director); refused on sign-off or at level 3.
* Anti-anchoring pattern & warning on `/api/complexity-report`, `ticket-board-read director`,
  `ticket-board-read complexity`; not printed by `switchyard status` (SYRD-1140), not on the Board UI.
* Token usage capture from Claude JSONL (deduped by message.id), Codex JSONL (`token_count`), and
  agy allowance bucket fallback, aggregated per complexity level vs unrated baseline.
* `scripts/router_canary.py` scoring optional `expect_complexity` + token usage.
* RBAC & privilege boundaries (Fable refused for Director; listener-only RPCs refused for service).
"""

from __future__ import annotations

import copy
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import urllib.request
from datetime import timedelta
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
from scripts import complexity_status, provider_fallback_switch, router_canary  # noqa: E402
from scripts.ticket_board import (  # noqa: E402
    complexity_session,
    frontend,
    listener_health,
    notification_session_clear as nsc,
    provider_fallback,
    read_client,
    router_setup,
    ticket_complexity as tc,
    write_cli,
    write_client,
)
from temporary_cluster import temporary_cluster  # noqa: E402

CHECKS = 0


def check(cond: object, msg: object) -> None:
    global CHECKS
    assert cond, msg
    CHECKS += 1


def _dec(val: Any) -> Any:
    return val.decode("utf-8", errors="replace") if isinstance(val, (bytes, bytearray, memoryview)) else val


def _dec_json(val: Any) -> Any:
    val = _dec(val)
    return json.loads(val) if isinstance(val, str) else val


def _get_json(url: str) -> Any:
    with urllib.request.urlopen(url, timeout=5) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _workflow_for_complexity() -> dict[str, Any]:
    doc = workflow(ROOT)
    doc = router_setup.with_router(doc, runtime="claude", template_role="main")
    for role in doc["roles"]:
        if role["name"] == "main":
            role["runtime"] = "claude"
            role["ephemeral"] = True
        elif role["name"] == "app":
            role["runtime"] = "agy"
            role["ephemeral"] = False  # non-ephemeral implementer -> must ignore complexity with reason
        elif role["name"] == "audit":
            role["runtime"] = "claude"
            role["ephemeral"] = True
    return doc


def test_model_and_effort_resolution() -> None:
    # 1. Claude: 1=Haiku high, 2=Sonnet high, 3=Opus high; latest version chosen, Fable filtered out.
    claude_pool = ["claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5", "claude-opus-6-fable"]
    r1 = tc.resolve_for_role("claude", "claude-opus-5-5", 1, available_models=claude_pool)
    r2 = tc.resolve_for_role("claude", "claude-opus-5-5", 2, available_models=claude_pool)
    r3 = tc.resolve_for_role("claude", "claude-opus-5-5", 3, available_models=claude_pool)
    check(r1.applied and r1.model == "claude-haiku-5-5" and r1.effort == "high", f"claude L1: {r1}")
    check(r2.applied and r2.model == "claude-sonnet-5-5" and r2.effort == "high", f"claude L2: {r2}")
    check(r3.applied and r3.model == "claude-opus-5-5" and r3.effort == "high", f"claude L3 (fable filtered): {r3}")
    check(not tc.is_fable_model(r3.model), "fable never chosen by default on claude")

    # 2. agy Gemini family: full variant IDs, NEVER passes effort.
    agy_pool = [
        "gemini-helium-high",
        "gemini-4-neon-low",
        "gemini-4-neon-medium",
        "gemini-4-neon-high",
        "claude-sonnet-5-5-high",
        "claude-opus-5-5-high",
    ]
    g1 = tc.resolve_for_role("agy", "gemini-4-neon-high", 1, available_models=agy_pool)
    g2 = tc.resolve_for_role("agy", "gemini-4-neon-high", 2, available_models=agy_pool)
    g3 = tc.resolve_for_role("agy", "gemini-4-neon-high", 3, available_models=agy_pool)
    check(g1.applied and g1.model == "gemini-helium-high" and g1.effort == "", f"agy gemini L1: {g1}")
    check(g2.applied and g2.model == "gemini-4-neon-low" and g2.effort == "", f"agy gemini L2: {g2}")
    check(g3.applied and g3.model == "gemini-4-neon-medium" and g3.effort == "", f"agy gemini L3: {g3}")

    # 3. agy Claude family: level 1 makes NO change (no Haiku on agy); 2=Sonnet high, 3=Opus high, no --effort.
    ac1 = tc.resolve_for_role("agy", "claude-opus-5-5-high", 1, available_models=agy_pool)
    ac2 = tc.resolve_for_role("agy", "claude-opus-5-5-high", 2, available_models=agy_pool)
    ac3 = tc.resolve_for_role("agy", "claude-opus-5-5-high", 3, available_models=agy_pool)
    check(not ac1.applied and ac1.keep_configured and ac1.model == "claude-opus-5-5-high", f"agy claude L1 no-change: {ac1}")
    check(ac2.applied and ac2.model == "claude-sonnet-5-5-high" and ac2.effort == "", f"agy claude L2: {ac2}")
    check(ac3.applied and ac3.model == "claude-opus-5-5-high" and ac3.effort == "", f"agy claude L3: {ac3}")

    # 4. Codex: 1=Luna xhigh, 2=Terra high, 3=Sol high; prefers GPT-6.1 where available over 6 / 5.6.
    with tempfile.TemporaryDirectory() as tmp:
        cache = Path(tmp) / "models_cache.json"
        cache.write_text(json.dumps({"models": [
            {"slug": "gpt-6.1-sol"}, {"slug": "gpt-6-sol"}, {"slug": "gpt-5.6-sol"},
            {"slug": "gpt-6.1-terra"}, {"slug": "gpt-5.6-terra"},
            {"slug": "gpt-6-luna"}, {"slug": "gpt-5.6-luna"},
            {"slug": "gpt-6.1-sol-fable"},
        ]}), encoding="utf-8")
        c1 = tc.resolve_for_role("codex", "gpt-6.1-sol", 1, codex_cache_path=cache)
        c2 = tc.resolve_for_role("codex", "gpt-6.1-sol", 2, codex_cache_path=cache)
        c3 = tc.resolve_for_role("codex", "gpt-6.1-sol", 3, codex_cache_path=cache)
        check(c1.applied and c1.model == "gpt-6-luna" and c1.effort == "xhigh", f"codex L1: {c1}")
        check(c2.applied and c2.model == "gpt-6.1-terra" and c2.effort == "high", f"codex L2: {c2}")
        check(c3.applied and c3.model == "gpt-6.1-sol" and c3.effort == "high", f"codex L3: {c3}")

    # 5. Unrated ticket -> no change, keeps configured model/effort.
    unr = tc.resolve_for_role("claude", "claude-opus-5-5", None, configured_effort="high", available_models=claude_pool)
    check(not unr.applied and unr.keep_configured and unr.model == "claude-opus-5-5" and unr.effort == "high",
          f"unrated keeps configured: {unr}")

    # 6. Project override with Fable refused unless allow_fable=True.
    fable_map = {"claude": {"3": {"model": "claude-fable-1", "effort": "high"}}}
    refused = False
    try:
        tc.resolve_for_role("claude", "claude-opus-5-5", 3, project_mappings=fable_map, allow_fable=False)
    except PermissionError:
        refused = True
    check(refused, "project Fable mapping refused when allow_fable=False")
    allowed = tc.resolve_for_role("claude", "claude-opus-5-5", 3, project_mappings=fable_map, allow_fable=True)
    check(allowed.applied and allowed.model == "claude-fable-1", f"User-enabled Fable allowed: {allowed}")


def test_usage_parsers_and_cmdline_effort() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        # Claude JSONL: duplicate message.id chunks must be deduplicated, keeping final usage per message.id.
        cfile = root / "claude.jsonl"
        cfile.write_text("\n".join([
            json.dumps({"effort": "high", "message": {"id": "msg_1", "model": "claude-sonnet-5-5",
                        "usage": {"input_tokens": 100, "cache_read_input_tokens": 500, "output_tokens": 10}}}),
            json.dumps({"effort": "high", "message": {"id": "msg_1", "model": "claude-sonnet-5-5",
                        "usage": {"input_tokens": 100, "cache_read_input_tokens": 500, "cache_creation_input_tokens": 200,
                                  "output_tokens": 80, "output_tokens_details": {"thinking_tokens": 30}}}}),
            json.dumps({"effort": "high", "message": {"id": "msg_2", "model": "claude-sonnet-5-5",
                        "usage": {"input_tokens": 50, "cache_read_input_tokens": 1000, "output_tokens": 40}}}),
        ]) + "\n", encoding="utf-8")
        cu = complexity_session.parse_claude_usage(cfile)
        check(cu is not None and cu["input_tokens"] == 150 and cu["cached_input_tokens"] == 1500
              and cu["cache_write_tokens"] == 200 and cu["output_tokens"] == 120
              and cu["reasoning_tokens"] == 30 and cu["total_tokens"] == 1970
              and cu["model"] == "claude-sonnet-5-5" and cu["effort"] == "high", f"claude usage: {cu}")

        # Codex JSONL: takes latest cumulative total_token_usage.
        xfile = root / "codex.jsonl"
        xfile.write_text("\n".join([
            json.dumps({"type": "turn_context", "payload": {"model": "gpt-6.1-terra", "effort": "high"}}),
            json.dumps({"type": "event_msg", "payload": {"type": "token_count", "info": {
                "total_token_usage": {"input_tokens": 400, "cached_input_tokens": 200,
                                      "output_tokens": 100, "reasoning_output_tokens": 60, "total_tokens": 500}}}}),
            json.dumps({"type": "event_msg", "payload": {"type": "token_count", "info": {
                "total_token_usage": {"input_tokens": 900, "cached_input_tokens": 500,
                                      "output_tokens": 250, "reasoning_output_tokens": 120, "total_tokens": 1150}}}}),
        ]) + "\n", encoding="utf-8")
        xu = complexity_session.parse_codex_usage(xfile)
        check(xu is not None and xu["input_tokens"] == 900 and xu["cached_input_tokens"] == 500
              and xu["output_tokens"] == 250 and xu["reasoning_tokens"] == 120
              and xu["total_tokens"] == 1150 and xu["model"] == "gpt-6.1-terra", f"codex usage: {xu}")

        # agy falls back to provider allowance bucket.
        au = complexity_session.usage_for_session("agy", "claude-sonnet-5-5-high", "sid-1")
        check(au is not None and au["allowance_bucket"] == "agy:claude" and au["total_tokens"] is None, f"agy claude: {au}")
        ag = complexity_session.usage_for_session("agy", "gemini-4-neon-low", "sid-2")
        check(ag is not None and ag["allowance_bucket"] == "agy:gemini", f"agy gemini: {ag}")

        # listener_health.effort_of parses both Claude --effort and Codex -c model_reasoning_effort=...
        p1 = root / "101"
        p1.mkdir()
        (p1 / "cmdline").write_bytes(b"claude\0--model\0claude-haiku-5-5\0--effort\0high\0")
        check(listener_health.effort_of(101, proc=root) == "high", "claude --effort parsed")
        p2 = root / "102"
        p2.mkdir()
        (p2 / "cmdline").write_bytes(b"codex\0-m\0gpt-6-luna\0-c\0model_reasoning_effort=xhigh\0")
        check(listener_health.effort_of(102, proc=root) == "xhigh", "codex model_reasoning_effort parsed")


def test_end_to_end_board_router_audit_listener_ui_and_rbac() -> None:
    with tempfile.TemporaryDirectory(prefix="syrd1036-work-") as work_tmp, \
         temporary_cluster(prefix="syrd1036-", shutdown="immediate") as cluster:
        tmp = Path(work_tmp)
        build_board(fixture, cluster, ROOT, "board")
        service_url = fixture.conninfo(cluster.socket_dir, cluster.port, "board", fixture.SERVICE_ROLE)
        listener_url = fixture.conninfo(cluster.socket_dir, cluster.port, "board", "ticket_board_listener")
        app = fixture.TicketBoardApp(
            cluster.root / "frames", cluster.root / "assets",
            project="pgu", ticket_prefix="PGU", database_url=service_url,
        )
        server = fixture.TicketBoardServer(("127.0.0.1", 0), app, director_notifier=fixture.QuietNotifier())
        fixture.TEST_WRITE_TOKEN = server.write_token
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_port}"
        app.apply_workflow(_workflow_for_complexity(), expected_revision=0, dry_run=False, caller_role="director")
        try:
            live_pids: set[tuple[int, int]] = set()
            app.runtime_process_live = staticmethod(lambda pid, start: (int(pid), int(start)) in live_pids)

            def reg(role_name: str, rt: str, pid: int) -> None:
                live_pids.add((pid, 100))
                app.register_runtime_assignment(
                    role=role_name, runtime=rt, target=f"pgu-{role_name}:0.0",
                    worktree=str(tmp), session_dir=str(tmp / "sess"),
                    process_pid=pid, process_start_time=100, process_uid=os.getuid(),
                    expected_generation=0,
                )

            reg("director", "claude", 3001)
            reg("router", "claude", 3002)
            reg("main", "claude", 3003)
            reg("app", "agy", 3004)
            reg("audit", "claude", 3005)

            director = write_client.TicketBoardWriteClient(url, "director", socket_disabled=True, write_token=server.write_token)
            router = write_client.TicketBoardWriteClient(url, "router", socket_disabled=True, write_token=server.write_token)
            user = write_client.TicketBoardWriteClient(url, "user", socket_disabled=True, write_token=server.write_token)
            audit = write_client.TicketBoardWriteClient(url, "audit", socket_disabled=True, write_token=server.write_token)
            main_w = write_client.TicketBoardWriteClient(url, "main", socket_disabled=True, write_token=server.write_token)
            reader = read_client.TicketBoardReadClient(url)

            with psycopg.connect(listener_url, autocommit=True) as lconn:
                lconn.execute(
                    "SELECT ticket_board.note_listener_health(%s, clock_timestamp(), clock_timestamp(), 'test', %s::jsonb)",
                    (os.getpid(), json.dumps({
                        "director": {"pane_up": True, "process_live": True, "model": "claude-opus-5-5"},
                        "router": {"pane_up": True, "process_live": True, "model": "claude-haiku-5-5"},
                        "main": {"pane_up": True, "process_live": True, "model": "claude-opus-5-5"},
                        "app": {"pane_up": True, "process_live": True, "model": "gemini-4-neon-high"},
                        "audit": {"pane_up": True, "process_live": True, "model": "claude-opus-5-5"},
                    })),
                )

            # 1. Router sets complexity + reason in the same single router_assign write; bare number refused!
            t1 = director.create_ticket(title="Mechanical flag rename across files", body="Rename flag X to Y.",
                                        state="analysis", assignee="director")["ticket"]
            t1_id = t1["id"]
            director.route(t1_id, state="in_progress")  # routes to router
            t1_read = reader.get_ticket(t1_id)
            rev1 = t1_read["routing"]["revision"]

            bare_refused = False
            try:
                router.router_assign(t1_id, assignee="main", revision=rev1, complexity=1, complexity_reason="")
            except write_client.TicketBoardWriteError as exc:
                bare_refused = "reason" in str(exc).lower()
            check(bare_refused, "router_assign refuses bare complexity number without a reason")

            assigned1 = router.router_assign(
                t1_id, assignee="main", revision=rev1, complexity=1,
                complexity_reason="Mechanical rename across files; low reasoning demand.",
            )["ticket"]
            check(assigned1["assignee"] == "main", f"t1 assigned to main: {assigned1['assignee']}")
            check(assigned1["complexity"]["level"] == 1 and assigned1["complexity"]["set_by"] == "router",
                  f"t1 complexity recorded: {assigned1['complexity']}")
            check(assigned1["routing"]["decisions"][0]["complexity"] == 1,
                  f"t1 router decision carries complexity: {assigned1['routing']}")

            # 2. Undefined ticket: Router leaves complexity unset with explanation (no default applied!).
            t_undef = director.create_ticket(title="Fix the thing", body="Something feels off.",
                                             state="analysis", assignee="director")["ticket"]
            tu_id = t_undef["id"]
            director.route(tu_id, state="in_progress")
            rev_u = reader.get_ticket(tu_id)["routing"]["revision"]
            assigned_u = router.router_assign(
                tu_id, assignee="main", revision=rev_u, complexity=None,
                complexity_reason="Ticket body is too vague to judge reasoning demand.",
            )["ticket"]
            check(assigned_u["complexity"]["level"] is None
                  and "too vague" in assigned_u["complexity"]["unrated_reason"],
                  f"undefined ticket stayed unrated: {assigned_u['complexity']}")

            # 3. router_return sets no complexity (and refuses complexity fields).
            t_ret = director.create_ticket(title="Needs spec first", body="Write a design spec.",
                                           state="analysis", assignee="director")["ticket"]
            tr_id = t_ret["id"]
            director.route(tr_id, state="in_progress")
            rev_r = reader.get_ticket(tr_id)["routing"]["revision"]
            returned = router.router_return(tr_id, reason="First deliverable is a spec, not code.", revision=rev_r)["ticket"]
            check(returned["state"] == "analysis" and returned.get("complexity") is None,
                  f"router_return sets no complexity: {returned.get('complexity')}")

            # 4. Director override recorded as correction; Director CANNOT enable Fable; User CAN!
            dir_fable_refused = False
            try:
                director._ticket_action(t1_id, "set_complexity",
                                        {"complexity": 2, "reason": "Try fable", "allow_fable": True})
            except write_client.TicketBoardWriteError as exc:
                dir_fable_refused = "user" in str(exc).lower() or "fable" in str(exc).lower()
            check(dir_fable_refused, "Director refused from enabling Fable on ticket")

            dir_cfg_fable_refused = False
            try:
                director._post("/actions/set_complexity_config", {"fable_enabled": True, "reason": "try"})
            except write_client.TicketBoardWriteError:
                dir_cfg_fable_refused = True
            check(dir_cfg_fable_refused, "Director refused from enabling Fable in project config")

            corrected = director._ticket_action(t1_id, "set_complexity",
                                                {"complexity": 2, "reason": "Touches shared config schema too."})["ticket"]
            check(corrected["complexity"]["level"] == 2 and corrected["complexity"]["set_by"] == "director",
                  f"Director overrode complexity: {corrected['complexity']}")
            check(any(h.get("is_correction") for h in corrected["complexity"]["history"]),
                  f"Director override marked is_correction: {corrected['complexity']['history']}")

            user_fable = user._ticket_action(t1_id, "set_complexity",
                                             {"complexity": 2, "reason": "User enables Fable for experiment.",
                                              "allow_fable": True})["ticket"]
            check(user_fable["complexity"]["allow_fable"] is True, f"User enabled Fable: {user_fable['complexity']}")

            # 5. Listener session switching: ephemeral implementer switches model/effort, checks review independence,
            #    unrated ticket returns to baseline, non-ephemeral implementer records ignored_reason, reviewer untouched.
            switched_calls: list[dict[str, Any]] = []
            def fake_switcher(**kwargs: Any) -> dict[str, Any]:
                switched_calls.append(kwargs)
                return {"status": "applied", "role": kwargs["role"], "runtime": kwargs["runtime"],
                        "model": kwargs["model"], "effort": kwargs["effort"]}

            class _FakeLedger:
                def __init__(self) -> None:
                    self.traces: list[dict[str, Any]] = []
                    self.requeued: list[str] = []
                def trace(self, _conn: Any, **kw: Any) -> None:
                    self.traces.append(kw)
                def requeue(self, _conn: Any, _nid: int, _att: int, reason: str, **_kw: Any) -> None:
                    self.requeued.append(reason)

            fake_ledger = _FakeLedger()
            sent_clears: list[tuple[str, str]] = []
            sc = nsc.NotificationSessionClear(
                logger=SimpleNamespace(warning=lambda *a: None, error=lambda *a: None, info=lambda *a: None),
                ledger=fake_ledger,
                role_runtimes=lambda: {"main": "claude", "app": "agy", "audit": "claude"},
                ephemeral_roles=lambda: {"main", "audit"},
                announced_queue_identity=lambda _p: None,
                sender=lambda: (lambda target, cmd: sent_clears.append((target, cmd))),
                failure_reason=lambda exc, _t: str(exc),
                sleeper=lambda _s: None,
                settle_seconds=lambda: 0.0,
            )

            with psycopg.connect(listener_url, autocommit=True) as lconn:
                # 5a. Ephemeral implementer `main` currently running claude-opus-5-5/high receives level-2 ticket t1 -> switches to claude-sonnet-5-5/high!
                res = complexity_session.before_clear(
                    sc, lconn, notification_id=1, ticket_id=t1_id, target_role="main", kind="transition",
                    target="test-main:0.0", attempts=1, switcher=fake_switcher,
                    available_models=["claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5"],
                    configured_lookup=lambda _r: ("claude-opus-5-5", "high"),
                    running_lookup=lambda _g, _r: ("claude-opus-5-5", "high"),
                )
                check(res is True and len(switched_calls) == 1
                      and switched_calls[0]["model"] == "claude-sonnet-5-5" and switched_calls[0]["effort"] == "high",
                      f"ephemeral implementer switched to Sonnet: res={res}, calls={switched_calls}")

                # Primary family is already `claude` (matching Audit `claude`), so complexity staying in `claude`
                # does NOT spam the Director on every ticket (Decision 8 cross-family flagging is verified in
                # ticket_complexity_listener_test.py when complexity/fallback changes the implementer's family).
                t1_after_switch = reader.get_ticket(t1_id)
                check(t1_after_switch["complexity"]["applied"]["applied"] is True
                      and t1_after_switch["complexity"]["applied"]["model"] == "claude-sonnet-5-5",
                      f"applied model recorded on ticket: {t1_after_switch['complexity']}")
                prov = t1_after_switch.get("provider_record") or {}
                flags = prov.get("cross_model_flags") or []
                check(not flags, f"no redundant Director spam when primary family already matches Audit: {prov}")
                check(any(s.get("effort") == "high" and s.get("complexity") == 2 for s in (prov.get("sessions") or [])),
                      f"provider_record.sessions carries effort and complexity: {prov}")

                # 5b. Unrated ticket `tu_id` arriving while pane is still on claude-sonnet-5-5 restores baseline claude-opus-5-5!
                res_u = complexity_session.before_clear(
                    sc, lconn, notification_id=2, ticket_id=tu_id, target_role="main", kind="transition",
                    target="test-main:0.0", attempts=1, switcher=fake_switcher,
                    available_models=["claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5"],
                    configured_lookup=lambda _r: ("claude-opus-5-5", "high"),
                    running_lookup=lambda _g, _r: ("claude-sonnet-5-5", "high"),
                )
                check(res_u is True and len(switched_calls) == 2 and switched_calls[1]["model"] == "claude-opus-5-5",
                      f"unrated ticket restored configured baseline: calls={switched_calls}")

                # 5c. Reviewer (`audit`) is NEVER switched by complexity!
                res_aud = complexity_session.before_clear(
                    sc, lconn, notification_id=3, ticket_id=t1_id, target_role="audit", kind="transition",
                    target="test-audit:0.0", attempts=1, switcher=fake_switcher,
                    configured_lookup=lambda _r: ("claude-opus-5-5", "high"),
                    running_lookup=lambda _g, _r: ("claude-opus-5-5", "high"),
                )
                check(res_aud is None and len(switched_calls) == 2, f"reviewer never driven by complexity: {res_aud}")

                # 5d. Non-ephemeral implementer (`app`) records why complexity was ignored (never switches).
                t_non_eph = director.create_ticket(
                    title="UI polish on app", body="Adjust spacing.", state="analysis", assignee="director",
                    complexity=1, complexity_reason="Simple spacing tweak.",
                )["ticket"]
                tne_id = t_non_eph["id"]
                director.route(tne_id, state="in_progress", assignee="app")
                noted = complexity_session.note_non_ephemeral_if_rated(lconn, tne_id, "app", runtime="agy")
                check(noted is True, "non-ephemeral implementer recorded ignored complexity")
                tne_read = reader.get_ticket(tne_id)
                check(tne_read["complexity"]["applied"]["applied"] is False
                      and "not ephemeral" in tne_read["complexity"]["applied"]["ignored_reason"],
                      f"non-ephemeral ignored_reason recorded: {tne_read['complexity']}")

                # 5e. Token usage recording (Claude JSONL + agy allowance) via listener pass.
                with tempfile.TemporaryDirectory() as home_tmp:
                    home = Path(home_tmp)
                    cproj = home / ".claude" / "projects" / "test"
                    cproj.mkdir(parents=True)
                    provider_fallback.note_session(lconn, ticket_id=t1_id, role="main", runtime="claude",
                                                   model="claude-sonnet-5-5", session_id="sess-t1")
                    lconn.execute("SELECT ticket_board.record_role_session_handed(max(id), clock_timestamp(), '') "
                                  "FROM ticket_board.ticket_role_sessions WHERE ticket_id = %s", (t1_id,))
                    # SYRD-1100: an undated answer is unknown. This test hands main its next ticket milliseconds later, and a
                    # round ends two seconds before the next begins, so the answer is dated a few seconds before the row.
                    handed = lconn.execute("SELECT max(recorded_at) AS at FROM ticket_board.ticket_role_sessions "
                                           "WHERE ticket_id = %s AND role = 'main'", (t1_id,)).fetchone()
                    handed = handed["at"] if isinstance(handed, dict) else handed[0]
                    (cproj / "sess-t1.jsonl").write_text(json.dumps({
                        "effort": "high",
                        "timestamp": (handed - timedelta(seconds=5)).isoformat(),
                        "message": {"id": "m1", "model": "claude-sonnet-5-5",
                                    "usage": {"input_tokens": 1200, "cache_read_input_tokens": 4000,
                                              "output_tokens": 350, "output_tokens_details": {"thinking_tokens": 90}}},
                    }) + "\n", encoding="utf-8")
                    provider_fallback.note_session(lconn, ticket_id=tne_id, role="app", runtime="agy",
                                                   model="gemini-4-neon-high", session_id="sess-agy-1")
                    lconn.execute("SELECT ticket_board.record_role_session_handed(max(id), clock_timestamp(), '') "
                                  "FROM ticket_board.ticket_role_sessions WHERE ticket_id = %s", (tne_id,))
                    stub_gate = SimpleNamespace(state_store=SimpleNamespace(read=lambda _t: None),
                                                role_targets={}, role_identities={})
                    fake_listener = SimpleNamespace(
                        logger=SimpleNamespace(warning=lambda *a: None),
                        activity_gate=SimpleNamespace(__self__=stub_gate),
                        ephemeral_roles={"main"},
                    )
                    count = complexity_session.run_usage(fake_listener, lconn, now=100.0, home=home)
                    check(count >= 2, f"run_usage recorded sessions: {count}")

            t1_with_usage = reader.get_ticket(t1_id)
            check(t1_with_usage["complexity"]["usage_summary"]["total_tokens"] == 5550,
                  f"t1 usage recorded: {t1_with_usage['complexity']['usage_summary']}")

            # 6. Audit calibration verdicts & +1 raise on kick-back; undoable by Director; refused on sign-off!
            main_w.submit_to_audit_without_commit(t1_id, reason="Verified config change only.")
            signoff_raise_refused = False
            try:
                audit._ticket_action(t1_id, "audit_sign_off", {
                    "text": "Looks good.", "needed_complexity": 2,
                    "raise_complexity": True, "raise_complexity_reason": "Should fail on sign-off",
                })
            except write_client.TicketBoardWriteError:
                signoff_raise_refused = True
            check(signoff_raise_refused, "Audit refused from raising complexity on audit_sign_off")

            kicked = audit.audit_kick_back(
                t1_id, reason="Subtle concurrency edge case missed.",
                needed_complexity=3, raise_complexity=True,
                raise_complexity_reason="Hidden race needs level 3 reasoning.", problems=0, review_effort="normal",
            )["ticket"]
            check(kicked["complexity"]["level"] == 3 and kicked["complexity"]["set_by"] == "audit",
                  f"Audit raised complexity 2->3 on kick-back: {kicked['complexity']}")
            check(kicked["complexity"]["verdicts"][-1]["verdict"] == "too_low"
                  and kicked["complexity"]["verdicts"][-1]["delta"] == 1
                  and kicked["complexity"]["verdicts"][-1]["raised_to"] == 3,
                  f"Audit verdict recorded too_low +1: {kicked['complexity']['verdicts']}")

            # Re-submit and sign off with fit verdict, then close t1_id so tu_id becomes active!
            main_w.submit_to_audit_without_commit(t1_id, reason="Fixed concurrency race.")
            signed = audit.audit_sign_off(t1_id, text="Race fixed and verified.", needed_complexity=3, problems=0, review_effort="normal")["ticket"]
            check(signed["complexity"]["verdicts"][-1]["verdict"] == "fit"
                  and signed["complexity"]["verdicts"][-1]["delta"] == 0,
                  f"Audit sign-off fit verdict: {signed['complexity']['verdicts']}")
            director.mark_done(t1_id)

            # Audit calibration on unrated ticket records verdict='unrated' + needed_complexity, and closes first-pass!
            main_w.submit_to_audit_without_commit(tu_id, reason="Done despite vague ticket.")
            signed_u = audit.audit_sign_off(tu_id, text="Clean.", needed_complexity=2, problems=0, review_effort="normal")["ticket"]
            check(signed_u["complexity"]["verdicts"][-1]["verdict"] == "unrated"
                  and signed_u["complexity"]["verdicts"][-1]["needed_complexity"] == 2,
                  f"Audit recorded unrated ticket's needed complexity: {signed_u['complexity']['verdicts']}")
            director.mark_done(tu_id)

            # 7. Anti-anchoring warning when last >= 4 rated tickets share the same complexity level!
            for idx in range(4):
                tx = director.create_ticket(
                    title=f"High-risk ticket {idx}", body="Complex invariant work.",
                    state="analysis", assignee="director",
                    complexity=3, complexity_reason=f"Invariant reasoning {idx}.",
                )["ticket"]
                check(tx["complexity"]["level"] == 3, f"created ticket {tx['id']} with level 3")

            rep = _get_json(f"{url}/api/complexity-report")
            check("all complexity 3" in rep["recent_pattern"]["anchoring_warning"],
                  f"anti-anchoring warning fired: {rep['recent_pattern']}")
            check(rep["by_level"]["3"]["tickets"] >= 4 and rep["totals"]["audit_raises"] == 1,
                  f"complexity_report aggregates levels & raises: {rep['by_level']}")
            check(rep["by_level"]["3"]["completed"] == 1 and rep["by_level"]["3"]["first_pass_rate"] == 0.0,
                  f"reworked L3 ticket first_pass_rate=0: {rep['by_level']['3']}")
            check(rep["by_level"]["unrated"]["completed"] == 1 and rep["by_level"]["unrated"]["first_pass_rate"] == 1.0,
                  f"clean unrated baseline first_pass_rate=1: {rep['by_level']['unrated']}")
            check("WARNING (anti-anchoring):" in tc.format_complexity_report(rep),
                  "CLI text report renders anchoring warning")

            # 8. switchyard status projection (`complexity_status`) while the 4-streak is active (SYRD-1140):
            #    the level rows print, the calibration warning does not, and ticket-board-read complexity still does.
            fake_cfg = SimpleNamespace(project="syrd", board_url=url)
            status_lines = complexity_status.status_lines([fake_cfg])
            check(status_lines and status_lines[0] == "COMPLEXITY & USAGE"
                  and any("level 3" in line for line in status_lines)
                  and not any("all complexity 3" in line or "warning" in line.lower() for line in status_lines),
                  f"switchyard status prints the rows and no calibration warning: {status_lines}")
            import io
            from contextlib import redirect_stdout
            buf_streak = io.StringIO()
            with redirect_stdout(buf_streak):
                rc_streak = read_client.main(["--board-url", url, "complexity"])
            check(rc_streak == 0 and "WARNING (anti-anchoring):" in buf_streak.getvalue()
                  and "all complexity 3" in buf_streak.getvalue(),
                  f"ticket-board-read complexity still prints the warning: rc={rc_streak}")

            # 7b. CLI round-trip: read_client director shows anchoring warning, then set-complexity=2 breaks the streak!
            import io
            from contextlib import redirect_stdout
            with tempfile.TemporaryDirectory() as cli_tmp:
                buf_dir = io.StringIO()
                with redirect_stdout(buf_dir):
                    rc_dir = read_client.main(["--board-url", url, "director"])
                check(rc_dir == 0 and "WARNING (anti-anchoring):" in buf_dir.getvalue(),
                      f"read_client director shows anchoring warning: rc={rc_dir}")
                rf = Path(cli_tmp) / "reason.txt"
                rf.write_text("CLI reason about design scope.", encoding="utf-8")
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = write_cli.main([
                        "--board-url", url, "--socket", "", "--caller-role", "director",
                        f"--write-token={server.write_token}",
                        "set-complexity", tr_id, "--complexity", "2", "--reason-file", str(rf),
                    ])
                check(rc == 0, f"write_cli set-complexity succeeded: rc={rc}")
                check(reader.get_ticket(tr_id)["complexity"]["level"] == 2, "CLI set-complexity persisted")
                rep_after = _get_json(f"{url}/api/complexity-report")
                check(rep_after["recent_pattern"]["anchoring_warning"] == "",
                      f"streak broken -> anchoring warning cleared: {rep_after['recent_pattern']}")
                buf_cx = io.StringIO()
                with redirect_stdout(buf_cx):
                    rc_read = read_client.main(["--board-url", url, "complexity"])
                check(rc_read == 0 and "Complexity & token usage report:" in buf_cx.getvalue(),
                      f"read_client complexity succeeded: rc={rc_read}")

            # 9. router_canary complexity & token usage scoring.
            canary_run = {
                "stage": "in_progress",
                "owners": ["main"],
                "tickets": {
                    t1_id: {"expect": "main", "title": "Mechanical flag rename", "expect_complexity": 1},
                    tu_id: {"expect": "main", "title": "Fix the thing", "expect_complexity": None},
                },
                "skipped": [],
            }
            canary_rep = router_canary.report(reader, canary_run, router_turn=1.0, director_turn=4.0, interruption=8.0)
            check(canary_rep["complexity"]["exact"] == 1
                  and canary_rep["complexity"]["expected_unrated_exact"] == 1
                  and canary_rep["complexity"]["accuracy"] == 1.0
                  and canary_rep["usage"]["total_tokens"] == 5550,
                  f"router_canary complexity + usage report: {canary_rep}")

            # 10. RBAC: ticket_board_service CANNOT call listener-only functions directly.
            svc_refused = False
            with psycopg.connect(service_url, autocommit=True) as sconn:
                try:
                    sconn.execute(
                        "SELECT ticket_board.note_ticket_complexity_applied(%s, 'main', 'claude', 'claude-haiku-5-5', 'high', 1, true, '')",
                        (t1_id,),
                    )
                except psycopg.Error:
                    svc_refused = True
            check(svc_refused, "ticket_board_service cannot execute listener-only note_ticket_complexity_applied")

            # 11. Board UI HTML & JS syntax check (`node --check`) + complexity markers present.
            html = frontend.render_html(project="syrd", project_name="Switchyard", ticket_prefix="SYRD")
            check("complexityReportStrip" in html and "renderComplexityDetail" in html
                  and "Allow Fable (User only)" in html and "/api/complexity-report" in html
                  and "complexityAnchoringBanner" not in html,  # SYRD-1100: the reminder is the Director's notice
                  "Board UI contains complexity controls, Fable opt-in, and the figures")
            scripts = re.findall(r"<script>(.*?)</script>", html, flags=re.S)
            with tempfile.NamedTemporaryFile("w", suffix=".js") as jf:
                jf.write("\n".join(scripts))
                jf.flush()
                proc = subprocess.run(["node", "--check", jf.name], capture_output=True, text=True)
                check(proc.returncode == 0, f"Board UI JS syntax valid: {proc.stderr}")

            # 12. Naming rule: never 'points' in complexity UI/CLI/router prompt/skill!
            for label, text in (
                ("ROUTER_PROMPT", router_setup.ROUTER_PROMPT),
                ("router SKILL.md", (ROOT / "skills" / "switchyard-router" / "SKILL.md").read_text(encoding="utf-8")),
                ("frontend_script_complexity", (ROOT / "scripts" / "ticket_board" / "frontend_script_complexity.py").read_text(encoding="utf-8")),
            ):
                check("points" not in text.lower() or "points router at" in text.lower(),
                      f"{label} uses 'complexity', never 'points'")

            # 13. provider_fallback_switch.py apply-model rejects non-implementer roles.
            from scripts import team_launcher as _tl

            with tempfile.TemporaryDirectory() as lock_tmp:
                orig_state_dir = _tl.DEFAULT_PANE_STATE_DIR
                _tl.DEFAULT_PANE_STATE_DIR = Path(lock_tmp)
                try:
                    cfg_stub = SimpleNamespace(
                        project="pgu", board_url=url, run_as_user="", role_state_isolation=True,
                        state_dir=Path(lock_tmp),
                        roles=[SimpleNamespace(role="audit", cli=["claude"], model="claude-opus-5-5", effort="high",
                                               extra_args=[], target="pgu-audit:0.0", run_as_user=None)],
                    )
                    ref = provider_fallback_switch.switch_role(
                        cfg_stub, config_path=Path(lock_tmp) / "cfg.json", role_name="audit",
                        action="apply-model", runtime="claude", model="claude-haiku-5-5", effort="high",
                        pane_state_dir=Path(lock_tmp),
                    )
                finally:
                    _tl.DEFAULT_PANE_STATE_DIR = orig_state_dir
                check(ref["status"] == "refused" and "implementer" in ref.get("detail", "").lower(),
                      f"apply-model refuses reviewer role: {ref}")
        finally:
            server.shutdown()
            server.server_close()


def main() -> int:
    test_model_and_effort_resolution()
    test_usage_parsers_and_cmdline_effort()
    test_end_to_end_board_router_audit_listener_ui_and_rbac()
    print(f"ticket_complexity_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
