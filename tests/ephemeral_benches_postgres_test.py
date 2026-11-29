#!/usr/bin/env python3
"""SYRD-915: ephemeral benches on a real board, through the app's own workflow apply and the database's own claim.

What the composition (`ephemeral_benches.py`) promises, asked of the board that enforces it:
- the board accepts every document the composer makes: enable, grow, shrink, disable;
- with a concurrency of 2 and three admitted tickets, two workers claim one each and the third waits in `ready`,
  unassigned; a worker holding a ticket claims nothing more; growing to 3 lets the new worker take the third;
- the board itself refuses to take a role out of service while it owns active work: a persistent implementer at
  enable, and a bench member when shrinking. `switchyard ephemeral` refuses first and names the ticket (its own
  suite); this is the database's guard under it, so no ticket can be stranded either way;
- disable restores the persistent roles, removes the ready stage it added, and leaves the Director as it was.
"""

from __future__ import annotations

import copy
import json
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for extra in (ROOT, ROOT / "tests"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))
sys.dont_write_bytecode = True

import psycopg  # noqa: E402

import ticket_board_write_api_test as fixture  # noqa: E402
from scripts import ephemeral_benches as benches  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402

EXAMPLE = ROOT / "examples" / "workflows" / "inspection.json"
CHECKS = 0


def check(condition: object, detail: object) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


def base_document() -> dict:
    doc = json.loads(EXAMPLE.read_text())
    doc["project"] = "pgu"
    for role in doc["roles"]:
        if role.get("target"):
            role["target"] = role["target"].replace("cerulean-", "pgu-", 1)
    return doc


def main() -> int:
    with temporary_cluster(prefix="syrd915-") as cluster:
        admin = fixture.conninfo(cluster.socket_dir, cluster.port, "bench")
        fixture.run(["createdb", "-h", str(cluster.socket_dir), "-p", str(cluster.port), "-U", "postgres", "bench"])
        fixture.psql(admin, fixture.SCHEMA_PATH.read_text())
        fixture.create_roles(admin)
        fixture.psql(admin, fixture.RBAC_PATH.read_text())
        app = fixture.TicketBoardApp(cluster.root / "frames", cluster.root / "assets", project="pgu",
                                     ticket_prefix="PGU",
                                     database_url=fixture.conninfo(cluster.socket_dir, cluster.port, "bench",
                                                                   fixture.SERVICE_ROLE))
        server = fixture.TicketBoardServer(("127.0.0.1", 0), app, director_notifier=fixture.QuietNotifier())
        fixture.TEST_WRITE_TOKEN = server.write_token
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_port}"
        listener = fixture.conninfo(cluster.socket_dir, cluster.port, "bench", "ticket_board_listener")
        def revision() -> int:
            return int(sql("SELECT coalesce(max(revision), 0) FROM ticket_board.workflow_configuration;") or 0)

        def apply(document: dict) -> None:
            app.apply_workflow(document, expected_revision=revision(), dry_run=False, caller_role="director")

        def refused(document: dict) -> str:
            try:
                app.apply_workflow(copy.deepcopy(document), expected_revision=revision(), dry_run=True,
                                   caller_role="director")
            except Exception as exc:  # noqa: BLE001 - the board's refusal, in its own words
                return str(exc)
            return ""

        def act(ticket: str, operation: str, actor: str, **payload):
            return fixture.post_json(base, f"/api/tickets/{ticket}/actions/{operation}", payload, caller=actor)

        def sql(statement: str) -> str:
            return fixture.psql(admin, statement).strip()

        def where(ticket: str) -> str:
            return sql(f"SELECT state || '/' || assignee FROM ticket_board.tickets WHERE id='{ticket}';")

        def claim(role: str):
            with psycopg.connect(listener, autocommit=True) as conn:
                return conn.execute("SELECT ticket_board.claim_ready_ticket(%s)", (role,)).fetchone()[0]

        def admitted(ticket: str) -> None:
            fixture.seed_postgres_ticket(admin, ticket, title=ticket, state="analysis", assignee="director",
                                         needs_inspection=True, commit_exempt=True)
            act(ticket, "admit", "director")

        original = base_document()
        apply(original)
        director_before = json.loads(sql("SELECT document::text FROM ticket_board.workflow_configuration;"))
        director_role = next(r for r in director_before["roles"] if r["name"] == "director")

        # 1. A persistent implementer holding work cannot be taken out of service: the board refuses it.
        fixture.seed_postgres_ticket(admin, "PGU-1", title="held by main", state="in_progress", assignee="main",
                                     commit_exempt=True)
        enabled = benches.enable(original, project="pgu", concurrency=2)
        why = refused(enabled.document)
        check(why, f"the board refuses to deactivate main while it owns PGU-1: {why!r}")
        act("PGU-1", "cancel", "director")
        check(where("PGU-1").startswith("cancelled"), f"PGU-1 is out of the way: {where('PGU-1')}")

        # 2. Enable at 2: the board accepts it, and two of three admitted tickets are claimed, one per worker.
        apply(enabled.document)
        stored = json.loads(sql("SELECT document::text FROM ticket_board.workflow_configuration;"))
        status = benches.status(stored)
        check(status.enabled and status.implementers == ["impl-1", "impl-2"]
              and status.auditors == ["auditor-1", "auditor-2"], f"the board stores both benches of 2: {status}")
        check(next(r for r in stored["roles"] if r["name"] == "director") == director_role,
              "the persistent Director is exactly as it was")
        for ticket in ("PGU-2", "PGU-3", "PGU-4"):
            admitted(ticket)
            check(where(ticket) == "ready/unassigned", f"{ticket} waits in ready, unassigned: {where(ticket)}")
        first, second = claim("impl-1"), claim("impl-2")
        check(first["claimed"] and second["claimed"] and first["ticket"] != second["ticket"],
              f"two workers claim two different tickets: {first}, {second}")
        again = claim("impl-1")
        check(again == {"claimed": False, "ticket": first["ticket"], "reason": "holding"},
              f"a worker holding a ticket claims nothing more (one ticket at a time): {again}")
        waiting = [t for t in ("PGU-2", "PGU-3", "PGU-4") if where(t) == "ready/unassigned"]
        check(len(waiting) == 1, f"the third ticket waits for a free worker: {[where(t) for t in ('PGU-2', 'PGU-3', 'PGU-4')]}")
        held = {where(t).split("/")[1]: t for t in ("PGU-2", "PGU-3", "PGU-4") if where(t).startswith("in_progress")}
        check(set(held) == {"impl-1", "impl-2"}, f"each claimed ticket is in progress on its own worker: {held}")

        # 3. Grow to 3: the new worker takes the waiting ticket.
        grown = benches.set_concurrency(stored, 3, project="pgu")
        apply(grown.document)
        # The bench is one cohort, so the board can drain a worker: what a shrink's --wait does to the ones it waits
        # for, so they claim nothing new. Drained, impl-3 claims nothing; undrained, it takes the waiting ticket.
        from scripts.ticket_board import cohort_ops
        drained = cohort_ops.perform(app, "begin_cohort_drain", {"role": "impl-3", "reason": "proof", "seconds": 600},
                                     caller_role="director", ticket_id=None)
        refused_claim = claim("impl-3")
        check(not refused_claim["claimed"] and where(waiting[0]) == "ready/unassigned",
              f"a drained worker claims nothing: {refused_claim} ({drained})")
        cohort_ops.perform(app, "end_cohort_drain", {"role": "impl-3"}, caller_role="director", ticket_id=None)
        check(claim("impl-3")["claimed"] and where(waiting[0]) == "in_progress/impl-3",
              f"impl-3 claims the waiting ticket: {where(waiting[0])}")

        # 4. Shrinking past busy workers is refused by the board; once they are free it is accepted.
        stored = json.loads(sql("SELECT document::text FROM ticket_board.workflow_configuration;"))
        shrunk = benches.set_concurrency(stored, 1, project="pgu")
        check(set(shrunk.retiring) == {"impl-3", "impl-2", "auditor-3", "auditor-2"},
              f"shrinking retires the highest numbers: {shrunk.retiring}")
        why = refused(shrunk.document)
        check(why, f"the board refuses to retire impl-2 and impl-3 while they hold tickets: {why!r}")
        for role in ("impl-2", "impl-3"):
            act(held.get(role) or waiting[0], "cancel", "director")
        apply(shrunk.document)
        stored = json.loads(sql("SELECT document::text FROM ticket_board.workflow_configuration;"))
        check(benches.status(stored).implementers == ["impl-1"] and benches.status(stored).auditors == ["auditor-1"],
              f"one of each is left: {benches.status(stored)}")

        # 5. Disable: impl-1 still holds a ticket, so the board refuses; once it is free, the persistent roles return.
        back = benches.disable(stored, enabled.snapshot)
        check(refused(back.document), "the board refuses to retire impl-1 while it holds a ticket")
        act(held["impl-1"], "cancel", "director")
        apply(back.document)
        stored = json.loads(sql("SELECT document::text FROM ticket_board.workflow_configuration;"))
        status = benches.status(stored)
        check(not status.enabled and status.persistent_implementers == ["main", "app", "ops"]
              and status.persistent_auditors == ["audit"], f"the persistent roles are back: {status}")
        check("scheduling" not in stored and not any(s["name"] == "ready" for s in stored["stages"]),
              "pull scheduling and the ready stage it added are gone")
        check(next(r for r in stored["roles"] if r["name"] == "director") == director_role,
              "the persistent Director is still exactly as it was")
        # And again: a board that has been through it all can switch to benches once more.
        again = benches.enable(stored, project="pgu", concurrency=1)
        apply(again.document)
        check(benches.status(json.loads(sql("SELECT document::text FROM ticket_board.workflow_configuration;")))
              .implementers == ["impl-4"], "re-enabled, with a fresh number past every earlier member")
    print(f"ephemeral_benches_postgres_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
