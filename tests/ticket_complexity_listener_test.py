#!/usr/bin/env python3
"""SYRD-1036: real-listener & regression coverage for F2–F9 and mutation pins.

Covers through the real `TicketBoardNotifyListener`, real `TicketBoardServer`, real Postgres,
and real `PaneHookStateStore` + `Gate`:
* F8: Claude local model catalog (`~/.claude/cache/model-catalog/*.json`) resolves latest versions
  (e.g. `claude-sonnet-5-6`, `claude-opus-5-6`) at session start with zero network probes.
* F9: Per-ticket `allow_fable=True` (User-only) actually selects latest available Fable (`claude-fable-5-2`)
  on Claude, while project `fable_enabled=True` alone never alters default levels without a mapping.
* F5: Pre-feature historical Done tickets (created before `project_complexity_config.tracking_since`)
  are excluded from the unrated baseline's first-pass rate.
* F6: Audit verdict + transition are atomic in ONE Postgres transaction: raising on a level-3 ticket
  returns HTTP 400 and leaves the ticket in `audit` with zero verdicts recorded.
* F2: On a pull board, a complexity pane relaunch (`SessionStart(source="startup")`) binds cleanly
  in `session_context.bind_pass`, so the ticket can be reworked later instead of parking as unconfirmed.
* F3: Complexity is enforced at EVERY hand-off:
  - Audit's raise on kick-back switches the pane to the raised model (and restores the conversation on pull boards).
  - Returning deferred ticket on a non-pull board switches back to its own complexity model after another ticket moved the pane.
  - Continued package ticket (shared `parent_id`) skips sibling continuation when its complexity requires a different model,
    and continues + records complexity when models match.
* F4: Token usage is captured on non-pull boards (discovering `session_id` from hook state without manual DB inserts),
  for Router, implementers, AND persistent Audit (windowed per round), and `agy` allowance rows deduplicate in Postgres
  across multiple listener restarts.
* F7: Failed relaunch (`status="failed", pane_killed=True`) NEVER falls through to `/clear` or delivers to the dead pane,
  alerts the Director once via `note_provider_fallback_failure`, and non-blocking `Popen` helper never stalls the listener.
* Mutation pins on `complexity_session.before_clear`: active provider fallback family (both `agy:claude` & `agy:gemini`),
  project's own mapping override, transient busy refusal requeueing, different effort triggers switch,
  and `provider_record` populates `effort` + `complexity`.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

# Hermetic: strip live pane variables before importing board/listener modules.
for _k in [k for k in os.environ if k.startswith(("TICKET_BOARD_", "PGU_", "SWITCHYARD_")) or k in ("TMUX", "TMUX_PANE")]:
    del os.environ[_k]

import psycopg  # noqa: E402
import ticket_context_restore_test as ctx  # noqa: F401, E402
from pull_claim_postgres_test import build as pull_build  # noqa: E402
from pull_pickup_test import Gate, proc_entry  # noqa: E402
from pull_scheduling_policy_test import pull_document  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402
from ticket_context_restore_test import IDENTITY, TARGETS, Panes, fixture  # noqa: E402
from scripts.ticket_board import (  # noqa: E402
    complexity_session,
    notification_session_clear as nsc,
    provider_fallback,
    read_client,
    router_setup,
    session_context,
    ticket_complexity as tc,
    write_client,
)
from scripts.ticket_board.notify_listener import PaneHookStateStore, TicketBoardNotifyListener  # noqa: E402
from scripts.ticket_board.peer_identity import SessionIdentity  # noqa: E402

CHECKS = 0
AUTHOR = "app"
CLAUDE_POOL = ["claude-haiku-5-5", "claude-sonnet-5-6", "claude-opus-5-6", "claude-fable-5-2"]


def check(cond: object, detail: object) -> None:
    global CHECKS
    assert cond, detail
    CHECKS += 1


def _get_json(url: str) -> Any:
    with urllib.request.urlopen(url, timeout=5) as resp:
        return json.loads(resp.read().decode("utf-8"))


def test_claude_local_catalog_and_per_ticket_fable() -> None:
    with tempfile.TemporaryDirectory(prefix="syrd1036-cat-") as tmp:
        cat_dir = Path(tmp) / "model-catalog"
        cat_dir.mkdir()
        (cat_dir / "acct-cc.json").write_text(json.dumps({
            "version": 2,
            "fetchedAt": 1797948317956,
            "catalog": {"config": {
                "models": [
                    {"id": "claude-opus-5-6", "section": "main"},
                    {"id": "claude-fable-5-2", "section": "main"},
                    {"id": "claude-sonnet-5-6", "section": "main"},
                    {"id": "claude-haiku-5-5", "section": "main"},
                    {"id": "claude-opus-5-5", "section": "overflow"},
                    {"id": "claude-sonnet-5-5", "section": "overflow"},
                    {"id": "claude-sonnet-4-6", "section": "deprecated", "disabled": True},
                ],
                "provider_alias_targets": {
                    "haiku": {"default": "claude-haiku-5-5"},
                    "sonnet": {"default": "claude-sonnet-5-6"},
                    "opus": {"default": "claude-opus-5-6"},
                    "fable": {"default": "claude-fable-5-2"},
                },
            }},
        }), encoding="utf-8")

        models, aliases = tc.read_claude_available_models(cat_dir)
        check("claude-sonnet-5-6" in models and "claude-opus-5-6" in models
              and "claude-sonnet-4-6" not in models and aliases.get("opus") == "claude-opus-5-6",
              f"F8 local claude catalog parsed: models={models}, aliases={aliases}")

        # F8: resolves latest available (5-6, not hardcoded 5-5).
        r1 = tc.resolve_for_role("claude", "claude-opus-5-5", 1, claude_cache_dir=cat_dir)
        r2 = tc.resolve_for_role("claude", "claude-opus-5-5", 2, claude_cache_dir=cat_dir)
        r3 = tc.resolve_for_role("claude", "claude-opus-5-5", 3, claude_cache_dir=cat_dir)
        check(r1.model == "claude-haiku-5-5" and r1.effort == "high", f"F8 L1: {r1}")
        check(r2.model == "claude-sonnet-5-6" and r2.effort == "high", f"F8 L2: {r2}")
        check(r3.model == "claude-opus-5-6" and r3.effort == "high", f"F8 L3: {r3}")

        # F9: project_fable_enabled=True alone does NOT change defaults without a project mapping.
        p3 = tc.resolve_for_role("claude", "claude-opus-5-5", 3, project_fable_enabled=True, claude_cache_dir=cat_dir)
        check(p3.model == "claude-opus-5-6", f"F9 project_fable_enabled alone keeps Opus: {p3}")

        # F9: per-ticket allow_fable=True (User enabled Fable for ONE ticket) selects latest Fable!
        tf3 = tc.resolve_for_role("claude", "claude-opus-5-5", 3, allow_fable=True, claude_cache_dir=cat_dir)
        tf2 = tc.resolve_for_role("claude", "claude-opus-5-5", 2, allow_fable=True, available_models=CLAUDE_POOL)
        tfu = tc.resolve_for_role("claude", "claude-opus-5-5", None, allow_fable=True, claude_cache_dir=cat_dir)
        check(tf3.applied and tf3.model == "claude-fable-5-2" and tf3.effort == "high", f"F9 ticket Fable L3: {tf3}")
        check(tf2.applied and tf2.model == "claude-fable-5-2" and tf2.effort == "high", f"F9 ticket Fable L2: {tf2}")
        check(tfu.applied and tfu.model == "claude-fable-5-2" and tfu.effort == "high", f"F9 ticket Fable unrated: {tfu}")


def test_before_clear_mutation_pins_and_atomic_f5_f6() -> None:
    with tempfile.TemporaryDirectory(prefix="syrd1036-pins-") as work_tmp, \
         temporary_cluster(prefix="syrd1036p-", shutdown="immediate") as cluster:
        tmp = Path(work_tmp)
        admin = pull_build(cluster, "pins", "fresh")
        service_url = fixture.conninfo(cluster.socket_dir, cluster.port, "pins", fixture.SERVICE_ROLE)
        listener_url = fixture.conninfo(cluster.socket_dir, cluster.port, "pins", "ticket_board_listener")
        app = fixture.TicketBoardApp(
            cluster.root / "frames", cluster.root / "assets",
            project="pgu", ticket_prefix="PGU", database_url=service_url,
        )
        server = fixture.TicketBoardServer(("127.0.0.1", 0), app, director_notifier=fixture.QuietNotifier())
        fixture.TEST_WRITE_TOKEN = server.write_token
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_port}"
        try:
            doc = pull_document()
            doc["project"] = "pgu"
            doc.pop("scheduling", None)
            for role in doc["roles"]:
                if role.get("target"):
                    role["target"] = role["target"].replace("cerulean-", "pgu-", 1)
                if role["name"] == "app":
                    role["runtime"] = "agy"
                    role["ephemeral"] = True
                    role["fallbacks"] = [
                        {"runtime": "agy", "model": "claude-opus-5-5-high"},
                        {"runtime": "agy", "model": "gemini-4-neon-high"},
                    ]
                elif role["name"] == "audit":
                    role["runtime"] = "claude"
                    role["ephemeral"] = False
            app.apply_workflow(doc, expected_revision=0, dry_run=False, caller_role="director")

            director = write_client.TicketBoardWriteClient(url, "director", socket_disabled=True, write_token=server.write_token)
            audit = write_client.TicketBoardWriteClient(url, "audit", socket_disabled=True, write_token=server.write_token)
            app_w = write_client.TicketBoardWriteClient(url, "app", socket_disabled=True, write_token=server.write_token)
            reader = read_client.TicketBoardReadClient(url)

            # F5: Pre-feature Done tickets (created before tracking_since) MUST NOT inflate baseline first-pass rate!
            for idx in range(5):
                old_t = director.create_ticket(title=f"Pre-feature {idx}", body="Old ticket.", state="analysis", assignee="director")["ticket"]
                fixture.psql(
                    admin,
                    f"SET session_replication_role = replica; "
                    f"UPDATE ticket_board.tickets SET state = 'done', created_at = clock_timestamp() - interval '2 days' "
                    f"WHERE id = '{old_t['id']}';",
                )
            rep_pre = _get_json(f"{url}/api/complexity-report")
            check(rep_pre["by_level"]["unrated"]["completed"] == 0
                  and rep_pre["by_level"]["unrated"]["first_pass_rate"] is None,
                  f"F5 pre-feature Done tickets excluded from baseline: {rep_pre['by_level']['unrated']}")

            # Post-feature unrated tickets: 1 first-pass + 1 kicked back -> first_pass_rate = 0.5.
            post1 = director.create_ticket(title="Post unrated 1", body="Clean.", state="analysis", assignee="director")["ticket"]
            director.workflow_action(post1["id"], "admit", {})
            director.workflow_action(post1["id"], "director_start", {"assignee": "app"})
            app_w.workflow_action(post1["id"], "submit_to_audit_without_commit", {"reason": "ok"})
            audit.audit_sign_off(post1["id"], text="ok", needed_complexity=2, problems=0, review_effort="normal")
            director.workflow_action(post1["id"], "mark_done", {})

            post2 = director.create_ticket(title="Post unrated 2", body="Rework.", state="analysis", assignee="director")["ticket"]
            director.workflow_action(post2["id"], "admit", {})
            director.workflow_action(post2["id"], "director_start", {"assignee": "app"})
            app_w.workflow_action(post2["id"], "submit_to_audit_without_commit", {"reason": "r1"})
            audit.audit_kick_back(post2["id"], reason="needs fix", needed_complexity=2, problems=0, review_effort="normal")
            app_w.workflow_action(post2["id"], "submit_to_audit_without_commit", {"reason": "r2"})
            audit.audit_sign_off(post2["id"], text="ok", needed_complexity=2, problems=0, review_effort="normal")
            director.workflow_action(post2["id"], "mark_done", {})

            rep_post = _get_json(f"{url}/api/complexity-report")
            check(rep_post["by_level"]["unrated"]["completed"] == 2
                  and rep_post["by_level"]["unrated"]["first_pass_rate"] == 0.5,
                  f"F5 post-feature unrated baseline exact (0.5): {rep_post['by_level']['unrated']}")

            # F6: Audit raise on level-3 ticket MUST refuse atomically WITHOUT moving the ticket!
            t_l3 = director.create_ticket(
                title="Already level 3", body="Hard race.", state="analysis", assignee="director",
                complexity=3, complexity_reason="Subtle lock ordering invariant.",
            )["ticket"]
            director.workflow_action(t_l3["id"], "admit", {})
            director.workflow_action(t_l3["id"], "director_start", {"assignee": "app"})
            app_w.workflow_action(t_l3["id"], "submit_to_audit_without_commit", {"reason": "done"})
            refused_l3 = False
            try:
                audit.audit_kick_back(
                    t_l3["id"], reason="Still wrong.", needed_complexity=3,
                    raise_complexity=True, raise_complexity_reason="Try raising above 3.", problems=0, review_effort="normal",
                )
            except write_client.TicketBoardWriteError as exc:
                refused_l3 = "maximum level 3" in str(exc).lower()
            check(refused_l3, "F6 raise on level-3 ticket refused")
            t_l3_after = reader.get_ticket(t_l3["id"])
            check(t_l3_after["state"] == "audit" and len(t_l3_after["complexity"]["verdicts"]) == 0,
                  f"F6 refusal rolled back atomically (stayed in audit, 0 verdicts): {t_l3_after['state']}, {t_l3_after['complexity']}")

            # Mutation pins on complexity_session.before_clear:
            class _FakeLedger:
                def __init__(self) -> None:
                    self.requeued: list[str] = []
                    self.traces: list[dict[str, Any]] = []
                def trace(self, _conn: Any, **kw: Any) -> None:
                    self.traces.append(kw)
                def requeue(self, _conn: Any, _nid: int, _att: int, reason: str, **_kw: Any) -> None:
                    self.requeued.append(reason)

            ledger = _FakeLedger()
            sc = nsc.NotificationSessionClear(
                logger=SimpleNamespace(warning=lambda *a: None, error=lambda *a: None, info=lambda *a: None),
                ledger=ledger,
                role_runtimes=lambda: {"app": "agy", "audit": "claude"},
                ephemeral_roles=lambda: {"app"},
                announced_queue_identity=lambda _p: None,
                sender=lambda: (lambda _t, _c: None),
                failure_reason=lambda exc, _t: str(exc),
                sleeper=lambda _s: None,
                settle_seconds=lambda: 0.0,
            )
            calls: list[dict[str, Any]] = []

            def ok_switcher(**kw: Any) -> dict[str, Any]:
                calls.append(kw)
                return {"status": "applied", **kw}

            agy_pool = [
                "gemini-helium-high", "gemini-4-neon-low", "gemini-4-neon-medium", "gemini-4-neon-high",
                "claude-sonnet-5-5-high", "claude-opus-5-5-high",
            ]

            with psycopg.connect(listener_url, autocommit=True) as lconn:
                lconn.execute(
                    "SELECT ticket_board.note_listener_health(%s, clock_timestamp(), clock_timestamp(), 'test', %s::jsonb)",
                    (os.getpid(), json.dumps({"audit": {"pane_up": True, "process_live": True, "model": "claude-opus-5-6"}})),
                )

                # Pin 1a: Active fallback on agy:claude (primary was agy:gemini!) -> level 2 picks claude-sonnet-5-5-high
                #         AND triggers review-independence flag because family changed from gemini -> claude (matches Audit)!
                lconn.execute(
                    "SELECT ticket_board.record_role_fallback_switch("
                    "'app', 1, 'agy', 'gemini-4-neon-high', 'agy', 'gemini-4-neon-high', "
                    "'agy', 'claude-opus-5-5-high', '', NULL, clock_timestamp() + interval '1 hour', 'quota')"
                )
                t_fb2 = director.create_ticket(
                    title="Fallback agy claude L2", body="Spec.", state="analysis", assignee="director",
                    complexity=2, complexity_reason="Moderate logic.",
                )["ticket"]
                res_fb2 = complexity_session.before_clear(
                    sc, lconn, notification_id=10, ticket_id=t_fb2["id"], target_role="app", kind="transition",
                    target="pgu-app:0.0", attempts=1, switcher=ok_switcher, available_models=agy_pool,
                    configured_lookup=lambda _r: ("gemini-4-neon-high", ""),
                    running_lookup=lambda _g, _r: ("claude-opus-5-5-high", ""),
                )
                check(res_fb2 is True and calls[-1]["model"] == "claude-sonnet-5-5-high" and calls[-1]["runtime"] == "agy",
                      f"Pin 1a (agy:claude fallback L2 -> claude-sonnet-5-5-high): {calls[-1]}")
                t_fb2_after = reader.get_ticket(t_fb2["id"])
                prov_fb2 = t_fb2_after.get("provider_record") or {}
                check(any(f.get("source") == "complexity" and f.get("review_role") == "audit"
                          for f in (prov_fb2.get("cross_model_flags") or [])),
                      f"Decision 8 review-independence flag fired when family changed gemini->claude: {prov_fb2}")
                check(any(s.get("complexity") == 2 for s in (prov_fb2.get("sessions") or [])),
                      f"Smaller point 1: provider_record.sessions carries complexity: {prov_fb2}")

                # Pin 1b: Active fallback on agy:claude -> level 1 makes NO change (no Haiku on agy).
                t_fb1 = director.create_ticket(
                    title="Fallback agy claude L1", body="Mechanical.", state="analysis", assignee="director",
                    complexity=1, complexity_reason="Mechanical rename.",
                )["ticket"]
                before_n = len(calls)
                res_fb1 = complexity_session.before_clear(
                    sc, lconn, notification_id=11, ticket_id=t_fb1["id"], target_role="app", kind="transition",
                    target="pgu-app:0.0", attempts=1, switcher=ok_switcher, available_models=agy_pool,
                    configured_lookup=lambda _r: ("gemini-4-neon-high", ""),
                    running_lookup=lambda _g, _r: ("claude-opus-5-5-high", ""),
                )
                check(res_fb1 is None and len(calls) == before_n, f"Pin 1b (agy:claude L1 keeps configured): res={res_fb1}")

                # Pin 1c: Switch active fallback to agy:gemini -> level 1 picks gemini-helium-high!
                lconn.execute("SELECT ticket_board.end_role_fallback('app', 'done', true)")
                lconn.execute(
                    "SELECT ticket_board.record_role_fallback_switch("
                    "'app', 2, 'claude', 'claude-opus-5-6', 'claude', 'claude-opus-5-6', "
                    "'agy', 'gemini-4-neon-high', '', NULL, clock_timestamp() + interval '1 hour', 'quota')"
                )
                t_fbg = director.create_ticket(
                    title="Fallback agy gemini L1", body="Mechanical.", state="analysis", assignee="director",
                    complexity=1, complexity_reason="Simple change.",
                )["ticket"]
                res_fbg = complexity_session.before_clear(
                    sc, lconn, notification_id=12, ticket_id=t_fbg["id"], target_role="app", kind="transition",
                    target="pgu-app:0.0", attempts=1, switcher=ok_switcher, available_models=agy_pool,
                    configured_lookup=lambda _r: ("claude-opus-5-6", "high"),
                    running_lookup=lambda _g, _r: ("gemini-4-neon-high", ""),
                )
                check(res_fbg is True and calls[-1]["model"] == "gemini-helium-high",
                      f"Pin 1c (agy:gemini fallback L1 -> gemini-helium-high): {calls[-1]}")
                lconn.execute("SELECT ticket_board.end_role_fallback('app', 'done', true)")

                # Pin 2: Project's own mapping overrides default!
                director.set_complexity_config(
                    mappings={"claude": {"1": {"model": "claude-sonnet-5-6", "effort": "medium"}}},
                    reason="Custom level-1 mapping for pin 2.",
                )
                sc.role_runtimes = lambda: {"app": "claude", "audit": "claude"}
                t_map = director.create_ticket(
                    title="Project mapping L1", body="Check mapping.", state="analysis", assignee="director",
                    complexity=1, complexity_reason="Mechanical.",
                )["ticket"]
                res_map = complexity_session.before_clear(
                    sc, lconn, notification_id=13, ticket_id=t_map["id"], target_role="app", kind="transition",
                    target="pgu-app:0.0", attempts=1, switcher=ok_switcher, available_models=CLAUDE_POOL,
                    configured_lookup=lambda _r: ("claude-opus-5-6", "high"),
                    running_lookup=lambda _g, _r: ("claude-opus-5-6", "high"),
                )
                check(res_map is True and calls[-1]["model"] == "claude-sonnet-5-6" and calls[-1]["effort"] == "medium",
                      f"Pin 2 (project mapping honored): {calls[-1]}")
                # Smaller point 1: verify effort populated in provider_record.sessions too!
                t_map_after = reader.get_ticket(t_map["id"])
                check(any(s.get("effort") == "medium" and s.get("complexity") == 1
                          for s in ((t_map_after.get("provider_record") or {}).get("sessions") or [])),
                      f"Smaller point 1: effort+complexity stored in provider_record: {t_map_after.get('provider_record')}")
                # Reset project mapping.
                director.set_complexity_config(mappings={}, reason="Reset mapping.")

                # Pin 3: Busy pane transient refusal requeues notification (returns False)!
                t_busy = director.create_ticket(
                    title="Busy pane L1", body="Test busy.", state="analysis", assignee="director",
                    complexity=1, complexity_reason="Mechanical.",
                )["ticket"]
                res_busy = complexity_session.before_clear(
                    sc, lconn, notification_id=14, ticket_id=t_busy["id"], target_role="app", kind="transition",
                    target="pgu-app:0.0", attempts=1,
                    switcher=lambda **_kw: {"status": "refused", "transient": True, "detail": "pane hook state is busy"},
                    available_models=CLAUDE_POOL,
                    configured_lookup=lambda _r: ("claude-opus-5-6", "high"),
                    running_lookup=lambda _g, _r: ("claude-opus-5-6", "high"),
                )
                check(res_busy is False and any("complexity_switch_busy" in r for r in ledger.requeued),
                      f"Pin 3 (busy pane requeues): res={res_busy}, requeued={ledger.requeued}")

                # Pin 4: Same model but DIFFERENT effort triggers switch (NOT treated as match)!
                t_eff = director.create_ticket(
                    title="Different effort L2", body="Test effort mismatch.", state="analysis", assignee="director",
                    complexity=2, complexity_reason="Moderate design.",
                )["ticket"]
                before_eff = len(calls)
                res_eff = complexity_session.before_clear(
                    sc, lconn, notification_id=15, ticket_id=t_eff["id"], target_role="app", kind="transition",
                    target="pgu-app:0.0", attempts=1, switcher=ok_switcher, available_models=CLAUDE_POOL,
                    configured_lookup=lambda _r: ("claude-opus-5-6", "high"),
                    running_lookup=lambda _g, _r: ("claude-sonnet-5-6", "low"),
                )
                check(res_eff is True and len(calls) == before_eff + 1
                      and calls[-1]["model"] == "claude-sonnet-5-6" and calls[-1]["effort"] == "high",
                      f"Pin 4 (different effort triggers switch): res={res_eff}, call={calls[-1]}")
        finally:
            server.shutdown()
            server.server_close()


@contextlib.contextmanager
def _live_board(label: str, *, pull: bool):
    session_context.BIND_SECONDS = 1.0
    session_context.RESUME_WAIT_SECONDS = 0.3
    session_context.CONFIRM_SECONDS = 1.5
    session_context.PREPARE_SECONDS = 1.5
    with temporary_cluster(prefix=f"syrd1036-{label}.", shutdown="immediate") as cluster:
        dbname = f"c1036_{label}"
        admin = pull_build(cluster, dbname, "fresh")
        tmp = Path(tempfile.mkdtemp(prefix=f"syrd1036-{label}."))
        service_url = fixture.conninfo(cluster.socket_dir, cluster.port, dbname, fixture.SERVICE_ROLE)
        listener_url = fixture.conninfo(cluster.socket_dir, cluster.port, dbname, "ticket_board_listener")
        app = fixture.TicketBoardApp(
            cluster.root / "frames", cluster.root / "assets",
            project="pgu", ticket_prefix="PGU", database_url=service_url,
        )
        server = fixture.TicketBoardServer(("127.0.0.1", 0), app, director_notifier=fixture.QuietNotifier())
        fixture.TEST_WRITE_TOKEN = server.write_token
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_port}"
        try:
            cfg = pull_document()
            cfg["project"] = "pgu"
            for role in cfg["roles"]:
                if role.get("target"):
                    role["target"] = role["target"].replace("cerulean-", "pgu-", 1)
                if role["name"] == AUTHOR:
                    role["runtime"] = "claude"
                    role["ephemeral"] = True
                elif role["name"] == "audit":
                    role["runtime"] = "claude"
                    role["ephemeral"] = False  # persistent Audit!
                elif role["name"] == "ops":
                    role["runtime"] = "agy"
                    role["ephemeral"] = pull  # non-ephemeral on non-pull board; ephemeral on pull board
            if not pull:
                cfg.pop("scheduling", None)
                cfg = router_setup.with_router(cfg, runtime="claude", template_role=AUTHOR)
                # Keep router ephemeral.
                for role in cfg["roles"]:
                    if role["name"] == "router":
                        role["ephemeral"] = True
            app.apply_workflow(cfg, expected_revision=0, dry_run=False, caller_role="director")

            role_ids: dict[str, tuple[int, int]] = {}

            class _RolePanes(Panes):
                def session_start(self, role: str, session_id: str, source: str, *, identity: tuple | None = None,
                                  cwd: str | None = None, checkout: bool = True) -> None:
                    super().session_start(role, session_id, source, identity=identity or role_ids.get(role),
                                          cwd=cwd, checkout=checkout)

            state_dir = tmp / "state"
            panes = _RolePanes(state_dir)
            gate = Gate(state_store=PaneHookStateStore(state_dir))
            gate.proc_root = tmp / "proc"
            targets = dict(TARGETS)
            gate.role_models = {AUTHOR: "claude-opus-5-6", "audit": "claude-opus-5-6", "ops": "gemini-4-neon-high", "router": "claude-sonnet-5-6"}
            gate.role_efforts = {AUTHOR: "high", "audit": "high", "ops": "", "router": "high"}
            if not pull:
                TARGETS["router"] = "pgu-router:0.0"
                targets["router"] = "pgu-router:0.0"
                ctx.ROLE_BY_TARGET["pgu-router:0.0"] = "router"
                ctx.WORKTREE["router"] = "/work/router"
                app.runtime_process_live = staticmethod(lambda *_a: True)
                for idx, (rname, rrt) in enumerate((("director", "claude"), ("router", "claude"), (AUTHOR, "claude"), ("audit", "claude"), ("ops", "agy"))):
                    ident = (IDENTITY[0] + idx, IDENTITY[1])
                    role_ids[rname] = ident
                    proc_entry(gate.proc_root, *ident)
                    app.register_runtime_assignment(
                        role=rname, runtime=rrt, target=targets[rname],
                        worktree=str(tmp), session_dir=str(tmp / "sess"),
                        process_pid=ident[0], process_start_time=ident[1], process_uid=os.getuid(),
                        expected_generation=0,
                    )
                gate.role_identities = {r: SessionIdentity(*ident) for r, ident in role_ids.items()}
                # Also make sure notify_listener.session_is_live sees these synthetic processes as live.
                from scripts.ticket_board import notify_listener as nl_mod
                orig_session_is_live = nl_mod.session_is_live
                live_set = set(role_ids.values())
                nl_mod.session_is_live = lambda s: (s.pid, s.start_time) in live_set or orig_session_is_live(s)
            else:
                orig_session_is_live = None
                proc_entry(gate.proc_root, *IDENTITY)
                gate.role_identities = {
                    AUTHOR: SessionIdentity(*IDENTITY),
                    "audit": SessionIdentity(*IDENTITY),
                    "ops": SessionIdentity(*IDENTITY),
                }

            gate.role_targets = dict(targets)
            gate.busy = set()

            panes.session_start(AUTHOR, f"{AUTHOR}-launch", "startup", identity=role_ids.get(AUTHOR))
            panes.session_start("audit", "audit-persistent-sess", "startup", identity=role_ids.get("audit"))
            if not pull:
                panes.session_start("director", "director-launch", "startup", identity=role_ids.get("director"))
                panes.session_start("ops", "ops-launch", "startup", identity=role_ids.get("ops"))
                panes.session_start("router", "router-launch", "startup", identity=role_ids.get("router"))

            switches: list[dict[str, Any]] = []
            switch_behavior: dict[str, Any] = {"mode": "ok", "seq": 0}

            def sim_switcher(**kw: Any) -> dict[str, Any]:
                switches.append(dict(kw))
                mode = switch_behavior["mode"]
                if mode == "fail_killed":
                    return {"status": "failed", "pane_killed": True, "detail": "replacement pane did not register"}
                role = kw["role"]
                gate.role_models[role] = kw["model"]
                gate.role_efforts[role] = kw["effort"]
                switch_behavior["seq"] += 1
                # Simulated pane relaunch emits SessionStart(source="startup") like a real relaunched process!
                new_sid = f"{role}-relaunch-{switch_behavior['seq']}"
                panes.session_start(role, new_sid, "startup", identity=role_ids.get(role))
                return {"status": "applied", **kw, "session_id": new_sid}

            def make_listener() -> TicketBoardNotifyListener:
                made = TicketBoardNotifyListener(
                    conninfo=listener_url, sender=panes, activity_gate=gate.is_working,
                    target_exists=lambda _t: True, submission_witness=lambda *_a: True,
                    poll_seconds=0, session_clear_settle_seconds=0,
                    project="pgu", logger=logging.getLogger(f"syrd1036.{label}"),
                )
                made.role_targets = dict(targets)
                made.session_clear.complexity_switcher = sim_switcher
                made.session_clear.complexity_available_models = list(CLAUDE_POOL)
                made.session_clear.complexity_configured_lookup = lambda r: (
                    ("claude-opus-5-6", "high") if r == AUTHOR else ("", "")
                )
                return made

            w = SimpleNamespace(
                admin=admin, app=app, base=base, tmp=tmp, panes=panes, gate=gate,
                listener=make_listener(), make_listener=make_listener,
                switches=switches, switch_behavior=switch_behavior,
                listener_url=listener_url,
                director=write_client.TicketBoardWriteClient(base, "director", socket_disabled=True, write_token=server.write_token),
                author=write_client.TicketBoardWriteClient(base, AUTHOR, socket_disabled=True, write_token=server.write_token),
                audit=write_client.TicketBoardWriteClient(base, "audit", socket_disabled=True, write_token=server.write_token),
                router=write_client.TicketBoardWriteClient(base, "router", socket_disabled=True, write_token=server.write_token),
                reader=read_client.TicketBoardReadClient(base),
            )

            def settle(passes: int = 5, delay: float = 0.05) -> None:
                for _ in range(passes):
                    w.listener.listen_once(max_notifications=w.listener.delivered_count + 10)
                    time.sleep(delay)
            w.settle = settle
            yield w
        finally:
            if orig_session_is_live is not None:
                from scripts.ticket_board import notify_listener as nl_mod
                nl_mod.session_is_live = orig_session_is_live
            server.shutdown()
            server.server_close()
            shutil.rmtree(tmp, ignore_errors=True)


def test_real_listener_pull_board_f2_f3a_f3c() -> None:
    with _live_board("pull", pull=True) as w:
        # F2: PGU-1 at level 1 relaunches pane to Haiku (SessionStart startup), binds cleanly,
        #     worker moves to PGU-2 (unrated -> relaunches back to Opus), then PGU-1 is kicked back and restored!
        t1 = w.director.create_ticket(
            title="Pull L1 ticket", body="Mechanical change.", state="analysis", assignee="director",
            complexity=1, complexity_reason="Simple rename.",
        )["ticket"]["id"]
        w.director.workflow_action(t1, "admit", {})
        w.settle(6)
        check(any(s["model"] == "claude-haiku-5-5" for s in w.switches), f"F2 PGU-1 switched to Haiku: {w.switches}")
        ctx1 = json.loads(fixture.psql(
            w.listener_url, f"SELECT ticket_board.ticket_context_status('{t1}', '{AUTHOR}')::text;"
        ).strip())
        check((ctx1.get("context") or {}).get("state") == "bound",
              f"F2 relaunched ticket bound cleanly (not unconfirmed): {ctx1}")
        t1_sid = ctx1["context"]["session_id"]

        # Submit PGU-1 to audit and pass Audit (releases pull slot so app can pull PGU-2!).
        w.panes.turn_end(AUTHOR)
        w.author.workflow_action(t1, "submit_to_audit_without_commit", {"reason": "r1"})
        w.audit.audit_sign_off(t1, text="passed first pass", needed_complexity=1, problems=0, review_effort="normal")
        w.settle(4)

        # Pull PGU-2 (unrated -> relaunches back to configured Opus!).
        t2 = w.director.create_ticket(title="Pull unrated", body="General work.", state="analysis", assignee="director")["ticket"]["id"]
        w.director.workflow_action(t2, "admit", {})
        w.settle(6)
        check(w.gate.role_models[AUTHOR] == "claude-opus-5-6",
              f"F2 unrated PGU-2 relaunched back to Opus: {w.gate.role_models[AUTHOR]}")
        ctx2 = json.loads(fixture.psql(
            w.listener_url, f"SELECT ticket_board.ticket_context_status('{t2}', '{AUTHOR}')::text;"
        ).strip())
        check((ctx2.get("context") or {}).get("state") == "bound",
              f"F2 unrated relaunched ticket bound cleanly too: {ctx2}")

        # Finish PGU-2 so PGU-1 can return to app!
        w.panes.turn_end(AUTHOR)
        w.author.workflow_action(t2, "submit_to_audit_without_commit", {"reason": "done2"})
        w.audit.audit_sign_off(t2, text="ok2", needed_complexity=2, problems=0, review_effort="normal")
        w.director.workflow_action(t2, "mark_done", {})
        w.settle(3)

        # F2: PGU-1 is kicked back from director_review (still level 1) -> listener MUST switch pane
        #     back from Opus to Haiku, restore bound conversation t1_sid via /resume, and deliver (NOT park)!
        sent_before = len(w.panes.to(AUTHOR))
        w.director.workflow_action(t1, "director_kick_back", {"reason": "Rework needed on edge case.", "missed_problems": 0})
        w.settle(8, delay=0.15)
        sent_after = w.panes.to(AUTHOR)[sent_before:]
        check(w.gate.role_models[AUTHOR] == "claude-haiku-5-5",
              f"F2 returning L1 ticket switched pane from Opus back to Haiku: {w.gate.role_models[AUTHOR]}")
        check(any(f"/resume {t1_sid}" in msg for msg in sent_after),
              f"F2 bound conversation {t1_sid} resumed on Haiku pane: {sent_after}")
        check(any(t1 in msg and not msg.startswith("/") for msg in sent_after),
              f"F2 PGU-1 delivered (not parked!): {sent_after}")

        # F3a: Now submit PGU-1 to Audit and let Audit kick back WITH raise_complexity (1 -> 2, Sonnet)!
        #      Real listener MUST switch pane from Haiku to Sonnet, restore t1_sid, and update complexity.applied!
        w.panes.turn_end(AUTHOR)
        w.author.workflow_action(t1, "submit_to_audit_without_commit", {"reason": "r2"})
        sent_before_raise = len(w.panes.to(AUTHOR))
        w.audit.audit_kick_back(
            t1, reason="Reasoning gap in edge case.", needed_complexity=2,
            raise_complexity=True, raise_complexity_reason="Needs level 2 reasoning.", problems=0, review_effort="normal",
        )
        w.settle(8, delay=0.15)
        sent_after_raise = w.panes.to(AUTHOR)[sent_before_raise:]
        check(w.gate.role_models[AUTHOR] == "claude-sonnet-5-6",
              f"F3a Audit raise switched pane to Sonnet: {w.gate.role_models[AUTHOR]}, switches={w.switches}")
        check(any(f"/resume {t1_sid}" in msg for msg in sent_after_raise),
              f"F3a bound conversation {t1_sid} resumed on new Sonnet pane: {sent_after_raise}")
        check(any(t1 in msg and not msg.startswith("/") for msg in sent_after_raise),
              f"F3a PGU-1 delivered on Sonnet: {sent_after_raise}")
        t1_doc = w.reader.get_ticket(t1)
        check(t1_doc["complexity"]["applied"]["model"] == "claude-sonnet-5-6",
              f"F3a ticket complexity.applied updated to Sonnet: {t1_doc['complexity']['applied']}")

        # Close PGU-1 so worker is free for F3c (package continuation!).
        w.author.workflow_action(t1, "submit_to_audit_without_commit", {"reason": "fixed"})
        w.audit.audit_sign_off(t1, text="ok1", needed_complexity=2, problems=0, review_effort="normal")
        w.director.workflow_action(t1, "mark_done", {})
        w.settle(3)

        # F3c: Package parent + sibling L1 (Haiku) -> child L3 (Opus) MUST NOT continue Haiku!
        parent = w.director.create_ticket(title="Package root", body="Parent.", state="analysis", assignee="director")["ticket"]["id"]
        sib1 = w.director.create_ticket(
            title="Sibling L1", body="Simple step.", state="analysis", assignee="director",
            parent_id=parent, complexity=1, complexity_reason="Simple step.",
        )["ticket"]["id"]
        w.director.workflow_action(sib1, "admit", {})
        w.settle(6)
        check(w.gate.role_models[AUTHOR] == "claude-haiku-5-5", f"F3c sibling 1 on Haiku: {w.gate.role_models[AUTHOR]}")
        w.panes.turn_end(AUTHOR)
        w.author.workflow_action(sib1, "submit_to_audit_without_commit", {"reason": "sib1"})
        w.audit.audit_sign_off(sib1, text="ok", needed_complexity=1, problems=0, review_effort="normal")
        w.director.workflow_action(sib1, "mark_done", {})
        w.settle(3)

        sib2 = w.director.create_ticket(
            title="Sibling L3", body="Hard race.", state="analysis", assignee="director",
            parent_id=parent, complexity=3, complexity_reason="Concurrency invariant.",
        )["ticket"]["id"]
        w.director.workflow_action(sib2, "admit", {})
        w.settle(6)
        check(w.gate.role_models[AUTHOR] == "claude-opus-5-6",
              f"F3c L3 child did NOT silently run on sibling's Haiku (switched to Opus): {w.gate.role_models[AUTHOR]}")
        sib2_doc = w.reader.get_ticket(sib2)
        check(sib2_doc["complexity"]["applied"]["model"] == "claude-opus-5-6",
              f"F3c L3 child applied model recorded as Opus: {sib2_doc['complexity']['applied']}")
        w.panes.turn_end(AUTHOR)
        w.author.workflow_action(sib2, "submit_to_audit_without_commit", {"reason": "sib2"})
        w.audit.audit_sign_off(sib2, text="ok", needed_complexity=3, problems=0, review_effort="normal")
        w.director.workflow_action(sib2, "mark_done", {})
        w.settle(3)

        # Sibling L3 following L3 (models match!) DOES continue the Opus conversation and records applied=True!
        sib3 = w.director.create_ticket(
            title="Sibling L3 cont", body="Follow-up invariant.", state="analysis", assignee="director",
            parent_id=parent, complexity=3, complexity_reason="Same hard invariant.",
        )["ticket"]["id"]
        switches_before_sib3 = len(w.switches)
        w.director.workflow_action(sib3, "admit", {})
        w.settle(6)
        check(len(w.switches) == switches_before_sib3, f"F3c matching L3 child continued without respawn: {w.switches}")
        sib3_doc = w.reader.get_ticket(sib3)
        cc_decs = (sib3_doc.get("context_continuation") or {}).get("decisions") or []
        check(cc_decs and cc_decs[0].get("decision") == "continue"
              and sib3_doc["complexity"]["applied"]["model"] == "claude-opus-5-6",
              f"F3c matching child continued AND recorded complexity: {sib3_doc.get('context_continuation')}, {sib3_doc['complexity']}")


def test_real_listener_non_pull_f3b_f4_f7() -> None:
    with _live_board("nonpull", pull=False) as w:
        home = w.tmp / "fakehome"
        cproj = home / ".claude" / "projects" / "pgu"
        cproj.mkdir(parents=True)

        # F3b: Returning deferred ticket on non-pull board switches back from Haiku to Opus!
        t_hi = w.director.create_ticket(
            title="Non-pull L3", body="Hard security.", state="analysis", assignee="director",
            complexity=3, complexity_reason="Security boundary.",
        )["ticket"]["id"]
        w.director.route(t_hi, state="in_progress")
        w.settle(4)
        # Router gets t_hi -> let router assign it to AUTHOR!
        rev_hi = w.reader.get_ticket(t_hi)["routing"]["revision"]
        # Write Router's Claude JSONL transcript for its live session!
        router_sid = session_context.last_session_start(w.gate, "router")["session_id"]
        (cproj / f"{router_sid}.jsonl").write_text(json.dumps({
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "effort": "high",
            "message": {"id": "r_m1", "model": "claude-sonnet-5-6",
                        "usage": {"input_tokens": 300, "cache_read_input_tokens": 100, "output_tokens": 50}},
        }) + "\n", encoding="utf-8")
        w.router.router_assign(t_hi, assignee=AUTHOR, revision=rev_hi, complexity=3, complexity_reason="Security boundary.")
        w.settle(5)
        check(w.gate.role_models[AUTHOR] == "claude-opus-5-6", f"F3b t_hi started on Opus: {w.gate.role_models[AUTHOR]}")
        hi_sid = session_context.last_session_start(w.gate, AUTHOR)["session_id"]
        (cproj / f"{hi_sid}.jsonl").write_text(json.dumps({
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "effort": "high",
            "message": {"id": "hi_m1", "model": "claude-opus-5-6",
                        "usage": {"input_tokens": 2000, "cache_read_input_tokens": 500, "output_tokens": 400}},
        }) + "\n", encoding="utf-8")

        # Defer t_hi, run t_lo (L1 -> moves pane to Haiku!), close t_lo, then bring t_hi back!
        w.director.workflow_action(t_hi, "defer", {})
        t_lo = w.director.create_ticket(
            title="Non-pull L1", body="Copy fix.", state="analysis", assignee="director",
            complexity=1, complexity_reason="Typo fix.",
        )["ticket"]["id"]
        w.director.workflow_action(t_lo, "admit", {})
        w.director.workflow_action(t_lo, "director_start", {"assignee": AUTHOR})
        w.settle(5)
        check(w.gate.role_models[AUTHOR] == "claude-haiku-5-5", f"F3b t_lo moved pane to Haiku: {w.gate.role_models[AUTHOR]}")
        lo_sid = session_context.last_session_start(w.gate, AUTHOR)["session_id"]
        (cproj / f"{lo_sid}.jsonl").write_text(json.dumps({
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "effort": "high",
            "message": {"id": "lo_m1", "model": "claude-haiku-5-5",
                        "usage": {"input_tokens": 400, "cache_read_input_tokens": 100, "output_tokens": 80}},
        }) + "\n", encoding="utf-8")
        w.author.workflow_action(t_lo, "submit_to_audit_without_commit", {"reason": "done"})
        w.settle(4)
        # Persistent Audit reviews t_lo! Write a timestamped entry in audit-persistent-sess.jsonl for t_lo's round!
        t_audit_lo = datetime.now(timezone.utc) + timedelta(seconds=1)
        audit_jsonl = cproj / "audit-persistent-sess.jsonl"
        audit_jsonl.write_text(json.dumps({
            "timestamp": t_audit_lo.isoformat(),
            "effort": "high",
            "message": {"id": "aud_lo_1", "model": "claude-opus-5-6",
                        "usage": {"input_tokens": 600, "cache_read_input_tokens": 0, "output_tokens": 150}},
        }) + "\n", encoding="utf-8")
        w.audit.audit_sign_off(t_lo, text="ok", needed_complexity=1, problems=0, review_effort="normal")
        w.director.workflow_action(t_lo, "mark_done", {})
        w.settle(3)

        # Bring t_hi (L3) back to AUTHOR while pane is on Haiku -> MUST switch pane back to Opus!
        w.director.route(t_hi, state="analysis")
        w.director.route(t_hi, state="in_progress", assignee=AUTHOR)
        w.settle(6)
        check(w.gate.role_models[AUTHOR] == "claude-opus-5-6",
              f"F3b returning deferred L3 ticket switched pane from Haiku back to Opus: {w.gate.role_models[AUTHOR]}")
        t_hi_doc = w.reader.get_ticket(t_hi)
        check(t_hi_doc["complexity"]["applied"]["model"] == "claude-opus-5-6",
              f"F3b returning ticket applied model is Opus: {t_hi_doc['complexity']['applied']}")

        # F4: Run usage pass on non-pull board WITHOUT manually inserting any session_id!
        with psycopg.connect(w.listener_url, autocommit=True) as lconn:
            w.listener.__dict__.pop("_complexity_usage_state", None)
            rec_count = complexity_session.run_usage(w.listener, lconn, now=100.0, home=home)
            check(rec_count >= 3, f"F4 recorded usage on non-pull board (router + impls + persistent audit): {rec_count}")

        hi_usage = w.reader.get_ticket(t_hi)["complexity"]["usage"]
        lo_usage = w.reader.get_ticket(t_lo)["complexity"]["usage"]
        check(any(u["role"] == "router" and u["total_tokens"] == 450 for u in hi_usage),
              f"F4 Router tokens captured automatically: {hi_usage}")
        check(any(u["role"] == AUTHOR and u["total_tokens"] == 2900 for u in hi_usage),
              f"F4 non-pull implementer t_hi tokens captured automatically: {hi_usage}")
        check(any(u["role"] == AUTHOR and u["total_tokens"] == 580 for u in lo_usage),
              f"F4 non-pull implementer t_lo tokens captured automatically: {lo_usage}")
        check(any(u["role"] == "audit" and u["total_tokens"] == 750 for u in lo_usage),
              f"F4 persistent Audit tokens captured automatically: {lo_usage}")

        # F4 bullet 4: agy allowance rows deduplicate in Postgres across 3 fresh listener instances!
        t_agy = w.director.create_ticket(
            title="Non-ephemeral agy", body="Ops task.", state="analysis", assignee="director",
            complexity=1, complexity_reason="Simple ops edit.",
        )["ticket"]["id"]
        with psycopg.connect(w.listener_url, autocommit=True) as lconn:
            provider_fallback.note_session(lconn, ticket_id=t_agy, role="ops", runtime="agy",
                                           model="gemini-4-neon-high", session_id="")
            lconn.execute("SELECT ticket_board.record_role_session_handed(max(id), clock_timestamp(), '') "
                          "FROM ticket_board.ticket_role_sessions WHERE ticket_id = %s", (t_agy,))
            for i in range(3):
                fresh_l = w.make_listener()
                complexity_session.run_usage(fresh_l, lconn, now=100.0 + i * 30.0, home=home)
        agy_usage = w.reader.get_ticket(t_agy)["complexity"]["usage_summary"]
        check(agy_usage["sessions"] == 1 and agy_usage["allowance_buckets"] == {"agy:gemini": 1},
              f"F4 agy allowance deduped across 3 listener restarts: {agy_usage}")

        # Close t_hi so F7 can test a fresh failed relaunch on AUTHOR!
        w.author.workflow_action(t_hi, "submit_to_audit_without_commit", {"reason": "done"})
        w.audit.audit_sign_off(t_hi, text="ok", needed_complexity=3, problems=0, review_effort="normal")
        w.director.workflow_action(t_hi, "mark_done", {})
        w.settle(3)

        # F7: Failed relaunch with pane_killed=True MUST NOT send `/clear` or the ticket to the dead pane,
        #     and MUST alert the Director ONCE!
        w.switch_behavior["mode"] = "fail_killed"
        t_fail = w.director.create_ticket(
            title="Failed relaunch L1", body="Will fail relaunch.", state="analysis", assignee="director",
            complexity=1, complexity_reason="Simple fix.",
        )["ticket"]["id"]
        author_before = len(w.panes.to(AUTHOR))
        director_before = len(w.panes.to("director"))
        w.director.workflow_action(t_fail, "admit", {})
        w.director.workflow_action(t_fail, "director_start", {"assignee": AUTHOR})
        w.settle(5)
        author_after = w.panes.to(AUTHOR)[author_before:]
        director_after = w.panes.to("director")[director_before:]
        check(not author_after, f"F7 dead pane received NO /clear and NO ticket notice: {author_after}")
        check(any("failed" in m.lower() and AUTHOR in m and t_fail in m and "restart-role" in m for m in director_after),
              f"F7 Director alerted once with recovery command: {director_after}")
        fail_alerts = [m for m in director_after if t_fail in m and "restart-role" in m]
        check(len(fail_alerts) == 1, f"F7 Director alerted exactly once (not spammed): {fail_alerts}")

        # F7 async non-blocking Popen check: spawning returns False immediately without waiting on child!
        class _FakeProc:
            def __init__(self) -> None:
                self._done = False
                self.returncode: int | None = None
            def poll(self) -> int | None:
                return 0 if self._done else None
            def wait(self, timeout: float | None = None) -> int:
                self.returncode = 0
                return 0

        fake_proc = _FakeProc()
        requeued_reasons: list[str] = []
        sc_stub = SimpleNamespace(
            ledger=SimpleNamespace(
                requeue=lambda _c, _nid, _a, r, **_kw: requeued_reasons.append(r),
                trace=lambda *_a, **_kw: None,
            ),
            logger=SimpleNamespace(warning=lambda *a: None, info=lambda *a: None),
            gate=lambda: w.gate,
            settle_seconds=lambda: 0.0,
            sleeper=lambda _s: None,
            cleared=set(),
            _record_session_clear=lambda *_a: True,
            refresh_workflow=lambda _c: None,
        )
        # Real registry entry pointing to cfg.json (no team_launcher import needed).
        reg_dir = w.tmp / "registry"
        reg_dir.mkdir(exist_ok=True)
        (reg_dir / "pgu.json").write_text(json.dumps({"config_path": str(w.tmp / "cfg.json")}), encoding="utf-8")
        meta = {
            "ticket_id": t_fail, "target_role": AUTHOR, "notification_id": 999,
            "kind": "transition", "target": TARGETS[AUTHOR], "attempts": 1, "first_handoff": True,
            "base_rt": "claude", "target_model": "claude-haiku-5-5", "target_effort": "high",
            "cur_model": "claude-opus-5-6", "cur_effort": "high", "level": 1,
            "res": tc.ComplexityResolution(True, False, "claude", "claude-haiku-5-5", "high", 1, "claude"),
            "primary_family": "claude", "started_at": datetime.now(timezone.utc), "started_epoch": time.time(),
        }
        with psycopg.connect(w.listener_url, autocommit=True) as lconn:
            r_async = complexity_session._launch_switch(
                sc_stub, lconn, meta,
                environ={
                    "TICKET_BOARD_PROCESS_AUTHORITY": "1",
                    "TICKET_BOARD_PROJECT": "pgu",
                    "SWITCHYARD_PROJECT_REGISTRY_DIR": str(reg_dir),
                },
                spawn=lambda *_a, **_kw: fake_proc,
            )
            check(r_async is False and requeued_reasons == ["complexity_switch_in_flight"],
                  f"F7 async helper returns immediately without blocking listener: {r_async}, {requeued_reasons}")
            # Simulate helper completing with applied status and reap!
            fake_proc.outputs[0].write(json.dumps({"status": "applied", "model": "claude-haiku-5-5"}) + "\n")
            fake_proc.outputs[0].flush()
            fake_proc._done = True
            still, fin = complexity_session._reap_child(sc_stub, lconn, AUTHOR, from_background=True)
            check(not still and fin is True, f"F7 background reap finalized switch cleanly: still={still}, fin={fin}")


def main() -> int:
    test_claude_local_catalog_and_per_ticket_fable()
    test_before_clear_mutation_pins_and_atomic_f5_f6()
    test_real_listener_pull_board_f2_f3a_f3c()
    test_real_listener_non_pull_f3b_f4_f7()
    print(f"ticket_complexity_listener_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
