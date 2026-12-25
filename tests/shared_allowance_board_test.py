#!/usr/bin/env python3
"""SYRD-1104 on real boards: `north` and `south` on the host and `east` in a VM, each with its own database, board server,
listener and fallback pass, and the host's real service between them. Only the relaunch of a pane is a stand-in.

The boards answer over loopback HTTP; `east` through the VM transport, which proves the VM account from the kernel.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import router_role_board_test as rrt  # noqa: E402  (isolates the tmux bus)
import psycopg  # noqa: E402
import schema_function_drift  # noqa: E402
from scripts import shared_allowance_status, shared_allowances as service, shared_allowances_store as store, user_notify_transport  # noqa: E402
from scripts.ticket_board import api_credits, complexity_evidence, model_cost, model_policy, openrouter_free, quota_hold, shared_allowance, user_events  # noqa: E402
from model_tries_board import SONNET, Repo, Tries  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402
from ticket_size_fallback_test import Office  # noqa: E402
from ticket_size_test import new_ticket  # noqa: E402
from user_notify_vm_and_delivery_test import make_paths, write_vm_status  # noqa: E402

FREE, CREDITS = store.FREE, store.CREDITS
MODEL = "qwen/qwen3-coder:free"
PLAN = {"runtime": "claude", "model": "claude-opus-5-6"}
ON_CREDITS = {"runtime": "claude-sdk", "model": "claude-opus-5-6"}
ON_FREE = {"runtime": "hermes", "model": MODEL}
CHECKS = 0


def check(cond: object, detail: object = "") -> None:
    global CHECKS
    assert cond, detail
    CHECKS += 1


class Desk(Office):
    """One project whose `main` is ephemeral, and what the host's service sees of it."""

    def __init__(self, cluster, name: str, folder: Path, *, runtime: str = "claude-sdk", fallbacks: Any = (PLAN,)) -> None:
        super().__init__(cluster, name, folder, list(fallbacks), runtime=runtime)
        # No tmux behind these panes: whatever is asked of one, it is idle and its composer empty.
        self.gate.is_busy = self.gate.pre_send_busy = self.gate.anti_clobber_busy = lambda _target: False
        self.listener.session_clear.settle_seconds = lambda: 0.0
        self.name, self.folder = name, folder / name / "store"
        (self.folder / "roles" / "main").mkdir(parents=True)
        self.board.sql(f"UPDATE ticket_board.role_runtime_assignments SET session_dir = '{self.folder}/roles/' || role;")

    def ticket(self, title: str, size: str | None = "small") -> str:
        return self.sized(new_ticket(self.board, title, assignee="main"), size)

    def look(self) -> None:
        """The listener's shared pass, reading everything again."""
        self.listener.__dict__.pop("_shared_allowance_read", None)
        with mock.patch.object(shared_allowance, "TELL_AGAIN_SECONDS", 0.0), psycopg.connect(self.board.listener_url, autocommit=True) as conn:
            self.listener.refresh_workflow(conn)
            shared_allowance.run(self.listener, conn)
        assert not [line for line in self.said.lines if "pass failed" in line or "check failed" in line], self.said.lines

    def known(self) -> dict[str, Any]:
        return json.loads(self.board.sql("SELECT ticket_board.shared_allowance_state()::text;"))

    def asks(self, ticket: str = "") -> list[tuple[str, str, bool]]:
        return [(one["allowance"], one["answer"], one["started"]) for one in self.known()["asks"] if not one["ended"] and ticket in ("", one["ticket_id"])]

    def ended(self, ticket: str) -> str:
        return self.board.sql(f"SELECT coalesce(string_agg(end_reason, ','), '') FROM ticket_board.shared_allowance_asks WHERE ticket_id = '{ticket}' AND ended_at IS NOT NULL;")

    def got(self, ticket: str) -> bool:
        return any(ticket in message for message in self.sent)

    def spend(self, dollars: float, at: float | None = None, session: str = "s1") -> None:
        """A `claude-sdk` turn ends, as the pane writes it."""
        now = at or time.time()
        with mock.patch.object(complexity_evidence.time, "time", lambda: now):
            complexity_evidence.record_turn_cost(str(self.folder / "roles" / "main"), session, dollars)

    def used(self, ticket: str, calls: int, dollars: float | None = None, runtime: str = "claude-sdk") -> None:
        self.board.sql("INSERT INTO ticket_board.ticket_token_usage (ticket_id, role, round, runtime, model_calls, cost_usd) VALUES "
                       f"('{ticket}', 'main', 1, '{runtime}', {calls}, {'NULL' if dollars is None else dollars}) "
                       "ON CONFLICT (ticket_id, role, round) DO UPDATE SET model_calls = EXCLUDED.model_calls, cost_usd = EXCLUDED.cost_usd;")

    def older(self, seconds: float) -> None:
        self.board.sql(f"UPDATE ticket_board.shared_allowance_asks SET asked_at = asked_at - interval '{seconds} seconds', "
                       f"answered_at = answered_at - interval '{seconds} seconds';")

    def proxy(self, *, remaining: int | None = None, **parts: Any) -> None:
        """What the OpenRouter proxy in `main`'s Hermes pane keeps."""
        pid, start = self.board.sql("SELECT process_pid || ' ' || process_start_time FROM ticket_board.role_runtime_assignments WHERE role = 'main';").split()
        openrouter_free.write_record(openrouter_free.record_path(self.state_dir, self.gate.role_targets["main"]), {
            "model": MODEL, "account": "openrouter:x", "pane_pid": int(pid), "pane_start_time": int(start), "refused": None, "answered": None,
            "free_requests": None if remaining is None else {"used": 1000 - remaining, "limit": 1000, "remaining": remaining, "read_at": time.time()}, **parts})

    @property
    def state_dir(self) -> Path:
        return self.gate.state_store.state_dir

    def refused_by_provider(self, allowance: str, runtime: str, hours: float = 5) -> None:
        self.board.sql("INSERT INTO ticket_board.provider_quota_holds (role, runtime, generation, state, deadline, reset_at, evidence, evidence_at) "
                       f"SELECT 'main', '{runtime}', generation, 'held', clock_timestamp() + interval '{hours} hours', clock_timestamp() + interval '{hours} hours', "
                       f"'{{\"message\": \"out\", \"limit\": \"{allowance}\"}}', clock_timestamp() FROM ticket_board.role_runtime_assignments WHERE role = 'main';")

    def told(self) -> list[str]:
        return [line for line in self.board.sql("SELECT message FROM ticket_board.ticket_notification_queue WHERE target_role = 'director' "
                                                "AND message LIKE 'Shared allowances:%';").splitlines() if line]


class Host:
    """The root service, for the boards it finds registered."""

    def __init__(self, folder: Path, **desks: Desk) -> None:
        self.paths, self.desks, self.log = make_paths(folder), desks, []
        for name, desk in desks.items():
            if name == "east":
                write_vm_status(self.paths.vm_status_dir, name, desk.board.server.server_port, "PGU")
            else:
                (self.paths.registry_dir / f"{name}.json").write_text("{}")
        self.service = service.Service(self.paths, reader=self.read, poster=self.post, log=lambda **f: self.log.append(f))

    def read(self, name: str) -> Any:
        if name == "east":
            return user_notify_transport.board_read(name, service.BOARD_PATH, self.paths, limit=service.ANSWER_LIMIT)
        with urllib.request.urlopen(self.desks[name].board.base + service.BOARD_PATH, timeout=10) as answer:
            return json.loads(answer.read())

    def post(self, name: str, body: dict[str, Any]) -> Any:
        if name == "east":
            return user_notify_transport.board_post(name, service.BOARD_PATH, body, self.paths, limit=service.ANSWER_LIMIT)
        return post(self.desks[name], body)

    def credits(self, amount: float, **more: Any) -> None:
        values = {"schema": service.SCHEMA, "credits": {"default": {"amount": amount, "reset_day": 1, **more}}, "projects": {}}
        self.paths.config.write_text(json.dumps(values))

    def turn(self, *names: str) -> dict[str, str]:
        """Every listener looks, the service asks them all, and they look again at what it said."""
        for _ in range(2):
            for name in names or self.desks:
                self.desks[name].look()
            found = self.service.pass_once(everyone=True)
        assert set(found.values()) == {"ok"}, (found, self.log)
        return found

    def shown(self, allowance: str) -> dict[str, Any]:
        return next(one for one in self.service.ledger.summary(service.load_config(self.paths), time.time()) if one["allowance"] == allowance)


def post(desk: Desk, body: Any, headers: dict[str, str] | None = None) -> Any:
    request = urllib.request.Request(desk.board.base + service.BOARD_PATH, data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json", **(headers or {})})
    with urllib.request.urlopen(request, timeout=10) as answer:
        return json.loads(answer.read())


def denied(call) -> int:
    try:
        call()
    except urllib.error.HTTPError as exc:
        return exc.code
    return 0


def without_the_service(desk: Desk) -> None:
    """A board nothing ever wrote to behaves as before."""
    ticket = desk.ticket("Before there was a service")
    desk.look()
    desk.deliver()
    check(desk.got(ticket) and desk.asks() == [] and desk.turn() is None, desk.waiting(ticket))
    check(desk.known()["reading"] == {} and desk.told() == [], "and reads or says nothing")
    configs = [mock.Mock(project=desk.name, board_url=desk.board.base)]
    check(shared_allowance_status.status_lines(configs) == [] and shared_allowance_status.status_json(configs) == {}, "nor shows anything")
    desk.clear_desk(ticket)


def who_may_answer(desk: Desk) -> None:
    body = {"answer": {"refused": {CREDITS: {"until": 9e9, "project": "x"}}}, "asks": {}}
    check(denied(lambda: post(desk, body)) == 403, "not the project's own account")
    with mock.patch.object(user_events, "TRUSTED_BRIDGE_UID", os.getuid()):
        check(denied(lambda: post(desk, body, {"X-Forwarded-For": "100.64.0.1"})) == 403, "not through a proxy")
        for bad in ([], {"answer": {}}, {"answer": {}, "asks": {"x": {"answer": "maybe"}}}, {"answer": {"x": "y" * 40000}, "asks": {}}):
            check(denied(lambda bad=bad: post(desk, bad)) == 400, bad)
    check(desk.known()["heard_at"] is None, "and nothing was written")
    # An answer stands: a late or repeated one changes nothing, nor does one for an ask that is over.
    ticket = desk.ticket("Asked by hand")
    ids = desk.board.sql("INSERT INTO ticket_board.shared_allowance_asks (allowance, ticket_id, role, need, ended_at) VALUES "
                         f"('{CREDITS}', '{ticket}', 'main', 1, NULL), ('{FREE}', '{ticket}', 'main', 1, clock_timestamp()) RETURNING id;").split()[:2]
    with mock.patch.object(user_events, "TRUSTED_BRIDGE_UID", os.getuid()), psycopg.connect(desk.board.listener_url, autocommit=True) as conn:
        conn.execute(f"LISTEN {desk.listener.channel}")
        said = [post(desk, {"answer": {}, "asks": {one: {"answer": word} for one in ids}})["answered"] for word in ("refused", "granted")]
        woken = [json.loads(one.payload) for one in conn.notifies(timeout=5, stop_after=1)]
    check(woken == [{"kind": "shared_allowance"}], ("an answer wakes the listener", woken))
    check(said == [1, 0] and [one["answer"] for one in desk.known()["asks"]] == ["refused", ""], (said, desk.known()["asks"]))
    desk.clear_desk(ticket)
    for role in ("ticket_board_service", "ticket_board_listener", "main", "director"):
        for call in ("SELECT * FROM ticket_board.shared_allowance_asks", "UPDATE ticket_board.shared_allowance_host SET answer = '{}'"):
            check(desk.board.sql(f"SELECT has_table_privilege('{role}', 'ticket_board.shared_allowance_asks', 'SELECT') OR "
                                 f"has_table_privilege('{role}', 'ticket_board.shared_allowance_host', 'UPDATE');") == "f", (role, call))
        may = [desk.board.sql(f"SELECT has_function_privilege('{role}', 'ticket_board.{name}', 'EXECUTE');") for name in (
            "answer_shared_allowance(jsonb,jsonb)", "ask_shared_allowance(text,text,text,numeric,boolean)")]
        check(may == {"ticket_board_service": ["t", "f"], "ticket_board_listener": ["f", "t"]}.get(role, ["f", "f"]), (role, may))


def the_last_part(host: Host, north: Desk, south: Desk, east: Desk) -> None:
    host.credits(100.0)
    north.spend(40.0)
    south.spend(30.0, session="s2")
    south.spend(99.0, at=time.time() - 40 * 86400)  # last month's
    host.turn()
    check(host.shown(CREDITS)["left"] == 30.0, host.shown(CREDITS))
    # A medium ticket needs 120 calls, half as many again for another round, at 15 cents: $27.
    asked = {desk: desk.ticket("The last part", "medium") for desk in (north, east)}
    nudge = lambda desk, ticket: desk.board.sql(  # noqa: E731
        "INSERT INTO ticket_board.ticket_notification_queue (ticket_id, target_role, kind, message, payload, dedupe_key, next_attempt_at) "
        f"SELECT ticket_id, target_role, 'nudge', 'NUDGE {ticket}', payload || '{{\"kind\": \"nudge\"}}', 'n-' || dedupe_key, clock_timestamp() FROM ticket_board.ticket_notification_queue "
        f"WHERE ticket_id = '{ticket}' AND target_role = 'main' AND kind = 'transition';")
    for desk, ticket in asked.items():
        nudge(desk, ticket)
        desk.deliver()
        desk.deliver()
        check(not desk.got(ticket) and desk.waiting(ticket).startswith("shared_allowance: waits for the host"), desk.waiting(ticket))
        check(desk.asks() == [(CREDITS, "", False)], desk.asks())
    check(host.service.pass_once(everyone=True) == {"north": "ok", "south": "ok", "east": "ok"})
    check((north.asks(), east.asks()) == ([(CREDITS, "granted", False)], [(CREDITS, "refused", False)]), (north.asks(), east.asks()))
    north.deliver()
    check(north.got(asked[north]) and north.turn() is None, "one starts here")
    east.deliver()
    east.deliver()
    check(not east.got(asked[east]) and "next choice: $3.00 not reserved, $27.00 needed" in east.waiting(asked[east]), east.waiting(asked[east]))
    switch = east.turn()
    check(switch and (switch["fallback_runtime"], switch["reason"]) == ("claude", "shared_allowance_reserved"), "the other on its role's next choice")
    east.deliver()
    check(east.got(asked[east]) and east.turn() is None, "at once, and it stays there")
    east.look()
    check(east.known()["reading"]["uses"] == [CREDITS], "which its board still says it uses: it goes back there, and has to be asked often")
    # A small one ($11.25) needs more than the $3 that is not reserved either; it fits when north's gives some back.
    south_ticket = south.ticket("A small one")
    south.deliver()
    host.service.pass_once(everyone=True)
    check(south.asks() == [(CREDITS, "refused", False)], south.asks())
    # What north's really cost replaces the estimate.
    north.used(asked[north], 60, 9.0)
    north.spend(9.0)
    host.turn()
    check(host.shown(CREDITS)["left"] == 21.0 and host.shown(CREDITS)["reserved"] == {"north": 18.0}, host.shown(CREDITS))
    # More than it reserved: it goes on.
    north.used(asked[north], 220, 28.5)
    north.spend(19.5)
    host.turn()
    check(host.shown(CREDITS)["left"] == 1.5 and host.shown(CREDITS)["reserved"] == {"north": 2.7}, host.shown(CREDITS))
    check(north.turn() is None and north.asks() == [(CREDITS, "granted", False)], "nothing stops it")
    # One project sees another as a name and an amount.
    shown = json.dumps(south.known()["answer"])
    check("north" in shown and asked[north] not in shown and "main" not in shown and "sess" not in shown, shown)
    status = urllib.request.urlopen(south.board.base + service.BOARD_PATH, timeout=10).read().decode()
    check(south_ticket not in status and '"role"' not in status, status)
    lines = shared_allowance_status.status_lines([mock.Mock(project=d.name, board_url=d.board.base) for d in (north, south)])
    check(lines[0] == "SHARED ALLOWANCES" and any("API credits: left: $1.50 of $100.00" in line and "reserved: $2.70 (north $2.70)" in line for line in lines), lines)
    # Done: the rest is given back.
    north.clear_desk(asked[north])
    host.turn()
    check(host.shown(CREDITS)["reserved"] == {} and north.ended(asked[north]) == "cancelled", north.ended(asked[north]))
    south.clear_desk(south_ticket)
    east.clear_desk(asked[east])
    host.turn()
    switch = east.turn()
    check(switch and switch["action"] == "restore", "the role goes back to its own provider for the next ticket")


def while_it_runs(host: Host, north: Desk, south: Desk) -> None:
    """A share outlives the hand-over to Audit, and ends when the ticket is held, its role moves, or its session is gone."""
    host.credits(1000.0)
    host.turn()

    def started(desk: Desk, title: str) -> str:
        ticket = desk.ticket(title)
        desk.deliver()
        host.service.pass_once(everyone=True)
        desk.deliver()
        check(desk.got(ticket) and desk.asks(ticket) == [(CREDITS, "granted", False)], (title, desk.asks(ticket), desk.waiting(ticket)))
        return ticket

    held = started(north, "To be held")
    north.board.sql(f"SET session_replication_role = replica; UPDATE ticket_board.tickets SET state = 'audit', assignee = 'audit' WHERE id = '{held}';")
    north.look()
    check(north.asks(held) == [(CREDITS, "granted", False)], "a ticket in review may come back")
    north.board.sql(f"SET session_replication_role = replica; UPDATE ticket_board.tickets SET state = 'backlog', assignee = 'unassigned' WHERE id = '{held}';")
    north.look()
    check(north.asks(held) == [] and north.ended(held) == "held", north.ended(held))
    moved = started(north, "Its role moves")
    north.refused_by_provider("", "claude-sdk")
    switch = north.turn()
    check(switch and switch["fallback_runtime"] == "claude", switch)
    north.look()
    check(north.asks(moved) == [(CREDITS, "granted", False)], "not in the moments of a switch")
    north.older(1000)
    north.look()
    check(north.asks(moved) == [] and north.ended(moved) == "moved to another provider", north.ended(moved))
    north.clear_desk(moved)
    north.released()
    check(north.turn()["action"] == "restore")
    # Its session dies with the reservation open.
    lost = started(south, "Its session dies")
    host.turn()
    check(host.shown(CREDITS)["reserved"] == {"south": 11.25}, host.shown(CREDITS))
    row = south.board.sql("SELECT process_pid FROM ticket_board.role_runtime_assignments WHERE role = 'main';")
    south.board.sql("UPDATE ticket_board.role_runtime_assignments SET process_start_time = 1 WHERE role = 'main';")
    south.look()
    check(south.asks(lost) == [(CREDITS, "granted", False)], "a pane may only be restarting")
    clock = time.monotonic
    with mock.patch.object(shared_allowance.time, "monotonic", lambda: clock() + shared_allowance.GONE_SECONDS + 1):
        host.turn("south")
    check(south.asks(lost) == [] and south.ended(lost) == "its session is gone" and host.shown(CREDITS)["reserved"] == {}, south.ended(lost))
    south.listener.__dict__.pop("_shared_allowance_read", None)
    from scripts.ticket_board.peer_identity import read_process
    south.board.sql(f"UPDATE ticket_board.role_runtime_assignments SET process_start_time = {read_process(int(row)).start_time} WHERE role = 'main';")
    host.turn()
    check(south.asks(lost) == [(CREDITS, "granted", True)] and host.shown(CREDITS)["reserved"] == {"south": 11.25}, "a new session of a running ticket counts again")
    # Blocking or manually controlling a running ticket gives its share back.
    south.board.sql(f"INSERT INTO ticket_board.ticket_blockers (ticket_id, blocker_ticket_id, position) VALUES ('{lost}', 'operator:test', 0);")
    host.turn("south")
    check(south.asks(lost) == [] and south.ended(lost).endswith("held") and host.shown(CREDITS)["reserved"] == {}, (south.asks(lost), south.ended(lost)))
    south.board.sql(f"DELETE FROM ticket_board.ticket_blockers WHERE ticket_id = '{lost}';")
    host.turn("south")
    check(south.asks(lost) == [(CREDITS, "granted", True)], "counted again once unblocked")
    south.board.sql(f"SET ticket_board.caller_role = 'director'; UPDATE ticket_board.tickets SET manually_controlled = true WHERE id = '{lost}';")
    host.turn("south")
    check(south.asks(lost) == [] and south.ended(lost).endswith("held") and host.shown(CREDITS)["reserved"] == {}, (south.asks(lost), south.ended(lost)))
    south.board.sql(f"SET ticket_board.caller_role = 'director'; UPDATE ticket_board.tickets SET manually_controlled = false WHERE id = '{lost}';")
    south.clear_desk(lost)
    host.turn()
    # A refused ask is ended after REFUSED_SECONDS so it can be asked again.
    host.credits(1.0)
    host.turn()
    refused = south.ticket("Refused then aged")
    south.deliver()
    host.service.pass_once(everyone=True)
    check(south.asks(refused) == [(CREDITS, "refused", False)], south.asks(refused))
    south.older(shared_allowance.REFUSED_SECONDS + 1)
    south.look()
    check(south.asks(refused) == [] and south.ended(refused) == "to be asked again", (south.asks(refused), south.ended(refused)))
    south.clear_desk(refused)
    host.credits(1000.0)
    host.turn()


def the_provider_refuses(host: Host, north: Desk, south: Desk) -> None:
    """A refusal in one project reaches the others, whatever the count says is left."""
    host.credits(1000.0)
    north.refused_by_provider(CREDITS, "claude-sdk")
    switch = north.turn()
    check(switch and switch["reason"] == "api_credits_exhausted", switch)
    host.turn()
    held = json.loads(south.board.sql(f"SELECT ticket_board.provider_target_hold_until('claude-sdk', '{CREDITS}', clock_timestamp())::text;"))
    check(held["held"] and held["kind"] == "shared" and held["reason"] == "the provider refused north", held)
    other = json.loads(south.board.sql("SELECT ticket_board.provider_target_hold_until('claude', '', clock_timestamp())::text;"))
    check(other == {"held": False}, "and only that allowance")
    check(south.known()["refused"] == {} and set(north.known()["refused"]) == {CREDITS}, "which south does not pass on as its own")
    ticket = south.ticket("After the refusal")
    south.deliver()
    host.service.pass_once(everyone=True)
    switch = south.turn()
    check(switch and switch["fallback_runtime"] == "claude", switch)
    south.deliver()
    check(south.got(ticket), south.waiting(ticket))
    south.clear_desk(ticket)
    south.look()
    check(south.turn() is None, "south does not go back while it stands")
    # A provider account that is held is another matter, whatever number that hold has.
    held = north.board.sql("SELECT max(id) FROM ticket_board.provider_quota_holds;")
    north.board.sql(f"INSERT INTO ticket_board.provider_account_holds (id, runtime, kind, began_by) VALUES ({held}, 'claude-sdk', 'suspected', 'director');")
    check(north.known()["refused"] == {}, "it is this project's own")
    north.board.sql("DELETE FROM ticket_board.provider_account_holds;")
    # The project that met it is well again.
    north.board.sql("UPDATE ticket_board.provider_quota_holds SET state = 'ended', end_reason = 'credits_refilled', deadline = clock_timestamp() - interval '1 minute';")
    host.turn()
    check((south.turn() or {}).get("action") == "restore" and (north.turn() or {}).get("action") == "restore", "both go back to the credits")


def nothing_answers(host: Host, north: Desk, south: Desk) -> None:
    """A service that is slow, silent or cannot read its record keeps no ticket waiting; the Director hears once."""
    host.turn()
    slow = north.ticket("Nobody answers")
    north.deliver()
    check(not north.got(slow))
    north.older(shared_allowance.ANSWER_SECONDS + 1)
    north.deliver()
    check(north.got(slow) and north.asks(slow) == [(CREDITS, "", True)] and north.told() == [], "after half a minute it starts, and is counted")
    host.turn()
    check(north.asks(slow) == [(CREDITS, "granted", True)], north.asks(slow))
    # The record is damaged.
    host.service.ledger.close()
    host.service.ledger = None
    record = service.record_path(host.paths)
    good = record.read_bytes()
    record.write_bytes(b"damaged " * 900)
    host.turn()
    ticket = south.ticket("No record")
    south.deliver()
    check(south.got(ticket) and south.asks(ticket) == [], "it starts without asking")
    south.look()
    host.turn()
    said = south.told()
    check(len(said) == 1 and "the host's record cannot be used" in said[0] and "start without asking" in said[0], said)
    lines = shared_allowance_status.status_lines([mock.Mock(project="south", board_url=south.board.base)])
    check(len(lines) == 2 and lines[1].startswith("  south: tickets start without asking: "), lines)
    record.write_bytes(good)
    host.turn()
    check(south.asks(ticket) == [(CREDITS, "granted", True)], "and is counted once it can be read again")
    # Damaged again with the exact same error after recovery: the Director hears a second time (SYRD-1104 audit point 4).
    host.service.ledger.close()
    host.service.ledger = None
    record.write_bytes(b"damaged " * 900)
    host.turn()
    south.look()
    check(len(south.told()) == 2, ("second spell of the same fault must notify again", south.told()))
    south.look()
    check(len(south.told()) == 2, "no duplicate within the second spell")
    record.write_bytes(good)
    host.turn()
    south.clear_desk(ticket)
    # The service stops.
    south.board.sql("UPDATE ticket_board.shared_allowance_host SET heard_at = heard_at - interval '1 hour';")
    other = south.ticket("No service")
    south.deliver()
    check(south.got(other) and south.asks(other) == [], south.waiting(other))
    south.listener.__dict__.pop("_shared_allowance_told", None)  # a listener started again
    for _ in range(2):
        south.look()
    check(len(south.told()) == 1 and "has not answered since" in south.told()[0], south.told())  # the first went with its ticket
    # What it last said of a refusal is forgotten with it.
    south.board.sql(f"UPDATE ticket_board.shared_allowance_host SET answer = '{{\"refused\": {{\"{CREDITS}\": {{\"until\": 9e9, \"project\": \"x\"}}}}}}';")
    held = lambda: json.loads(south.board.sql(f"SELECT ticket_board.provider_target_hold_until('claude-sdk', '{CREDITS}', clock_timestamp())::text;"))["held"]  # noqa: E731
    check(not held())
    south.board.sql("UPDATE ticket_board.shared_allowance_host SET heard_at = clock_timestamp();")
    check(held(), "which it was not while the service ran")
    for desk, one in ((north, slow), (south, other)):
        desk.clear_desk(one)
    host.turn()


def nothing_else(host: Host, desk: Desk) -> None:
    """A role with no other provider starts although it was refused: it waits for nobody."""
    host.credits(1.0)
    host.turn()
    ticket = desk.ticket("No other choice")
    desk.deliver()
    host.service.pass_once(everyone=True)
    check(desk.asks(ticket) == [(CREDITS, "refused", False)], desk.asks(ticket))
    desk.held("claude")
    desk.board.sql("UPDATE ticket_board.provider_quota_holds SET role = 'app' WHERE role = 'main';")  # Claude's plan is out, as another role found
    check(desk.turn() is None, "there is nowhere to go")
    desk.deliver()
    check(desk.got(ticket) and desk.asks(ticket) == [(CREDITS, "granted", True)], (desk.asks(ticket), desk.waiting(ticket)))
    desk.released()
    desk.clear_desk(ticket)
    # A refused ticket on a role with fallbacks that has not moved after STUCK_SECONDS starts anyway.
    stuck = desk.ticket("Stuck refused")
    desk.deliver()
    host.service.pass_once(everyone=True)
    check(desk.asks(stuck) == [(CREDITS, "refused", False)], desk.asks(stuck))
    desk.older(shared_allowance.STUCK_SECONDS + 1)
    desk.deliver()
    check(desk.got(stuck), "past STUCK_SECONDS with no open ticket, it starts where it is")
    desk.clear_desk(stuck)
    host.credits(1000.0)
    host.turn()


def free_requests(host: Host, west: Desk) -> None:
    """Free requests of the day, on a role whose fallbacks are declared plan first."""
    desk = west
    desk.proxy(remaining=100)
    host.turn()
    shown = host.shown(FREE)
    check((shown["amount"], shown["left"]) == (1000.0, 100.0), shown)
    ticket = desk.ticket("On free requests", "medium")
    desk.deliver()
    host.service.pass_once(everyone=True)
    check(desk.asks(ticket) == [(FREE, "refused", False)], "180 are needed")
    with psycopg.connect(desk.board.listener_url, autocommit=True) as conn:
        entries = [PLAN, ON_CREDITS, ON_FREE]
        check([i for i, _ in shared_allowance.ordered(conn, entries)] == [3, 2, 1], "free, then the credits, then plans")
    switch = desk.turn()
    check(switch is None, "the credits are asked for first")
    check(sorted(desk.asks(ticket)) == [(CREDITS, "", False), (FREE, "refused", False)], desk.asks(ticket))
    host.service.pass_once(everyone=True)
    switch = desk.turn()
    check(switch and (switch["fallback_runtime"], switch["fallback_index"]) == ("claude-sdk", 2), "and used, though the plan was declared first")
    desk.deliver()
    check(desk.got(ticket), desk.waiting(ticket))
    desk.older(1000)
    host.turn()
    check(desk.asks(ticket) == [(CREDITS, "granted", False)], desk.asks(ticket))
    desk.clear_desk(ticket)
    host.turn()
    check(desk.turn()["action"] == "restore")
    # The credits are refused as well: the plan, then.
    host.credits(1.0)
    host.turn()
    third = desk.ticket("Neither", "medium")
    desk.deliver()
    for _ in range(2):
        host.service.pass_once(everyone=True)
        switch = desk.turn()
    check({one[:2] for one in desk.asks(third)} == {(FREE, "refused"), (CREDITS, "refused")} and switch["fallback_runtime"] == "claude", (desk.asks(third), switch))
    desk.clear_desk(third)
    host.credits(1000.0)
    host.turn()
    check(desk.turn()["action"] == "restore")
    # A rule of the project comes before the order.
    small = desk.ticket("The project's own rule", "medium")
    desk.deliver()
    host.service.pass_once(everyone=True)
    rule = lambda _policy, runtime, _model="", **_k: "a rule" if runtime == "claude-sdk" else ""  # noqa: E731
    with mock.patch.object(model_policy, "refusal", rule):
        switch = desk.turn()
    check(switch and switch["fallback_runtime"] == "claude", switch)
    desk.clear_desk(small)
    desk.proxy(remaining=900)
    desk.look()
    check(desk.turn()["action"] == "restore")
    # The minute's requests are written beside the records, where each pane's proxy reads its part.
    host.turn()
    record = openrouter_free.record_path(desk.state_dir, desk.gate.role_targets["main"])
    check(openrouter_free.pace(record, now=time.time()) == 20, "one pane has them all")
    check(openrouter_free.pace(record, now=time.time() + 301) is None, "an old share is no share")


def tries(host: Host, north: Desk) -> None:
    """A tried model on a shared allowance needs its share, and gets no ticket without."""
    host.turn()
    ticket = north.ticket("Tried")
    with psycopg.connect(north.board.listener_url, autocommit=True) as conn:
        may = lambda runtime, model: shared_allowance.granted(conn, "main", ticket, runtime, model)  # noqa: E731
        # A role also hears of tickets it does not work on: any notice but the hand-over asks for nothing.
        check(not shared_allowance.hold_delivery(north.listener, conn, 0, 0, "ticket_update", "main", ticket, "claim") and north.asks() == [], north.asks())
        check(may("claude", "claude-opus-5-6") and not may("claude-sdk", "claude-opus-5-6") and not may("hermes", MODEL), "nothing was asked")
        north.deliver()
        host.service.pass_once(everyone=True)
        check(may("claude-sdk", "claude-opus-5-6") and not may("hermes", MODEL), north.asks(ticket))
        north.board.sql("UPDATE ticket_board.shared_allowance_host SET heard_at = heard_at - interval '1 hour';")
        check(may("hermes", MODEL), "with no service, as before")
        from scripts.ticket_board import model_tries

        role = {"name": "main", "kind": "implementer", "runtime": "claude", "ephemeral": True, "active": True, "fallbacks": [ON_CREDITS, ON_FREE, PLAN]}
        check(shared_allowance._declared(role) == [CREDITS, FREE] and shared_allowance._declared({**role, "fallbacks": {"mode": "ranked"}}) == [])
        need = lambda size, allowance=FREE, price=None: shared_allowance.need(role, size, allowance, price)  # noqa: E731
        check([need(size) for size in ("small", "medium", "large", None)] == [75.0, 180.0, 450.0, 450.0])
        check((need("small", CREDITS), need("small", CREDITS, 0.1)) == (11.25, 7.5) and shared_allowance.need({**role, "kind": "reviewer"}, None, FREE, None) == 75.0)
        host.turn()
        with mock.patch.object(model_tries, "start_info", lambda *_a: {"enabled": True}), \
                mock.patch.object(shared_allowance, "_role_def", lambda _l, name: role if name == "main" else None):
            second = north.ticket("Tried too")
            north.deliver()
        check(sorted(one[0] for one in north.asks(second) or north.asks(ticket)) == [CREDITS, FREE], (north.asks(second), north.asks(ticket)))
    north.clear_desk(ticket, second)


def left_out(host: Host, desk: Desk) -> None:
    """A project the User left out works as before, though the service runs."""
    host.credits(1.0)
    config = json.loads(host.paths.config.read_text())
    host.paths.config.write_text(json.dumps({**config, "projects": {"north": {"off": True}}}))
    host.turn()
    ticket = desk.ticket("Left out")
    desk.deliver()
    check(desk.got(ticket) and desk.known()["asks"] == [], desk.waiting(ticket))
    with psycopg.connect(desk.board.listener_url, autocommit=True) as conn:
        check([i for i, _ in shared_allowance.ordered(conn, [PLAN, ON_CREDITS])] == [1, 2], "its fallbacks keep their order")
    lines = shared_allowance_status.status_lines([mock.Mock(project="north", board_url=desk.board.base)])
    check(lines == ["SHARED ALLOWANCES", "  north: left out by the User; its tickets start without asking"], lines)
    desk.clear_desk(ticket)


def a_try(cluster, folder: Path) -> None:
    """The try itself: a cheaper model on the credits starts the ticket only with a share."""
    board = Tries(cluster, "trying", Repo(folder / "trying"), fallbacks=[{"runtime": "claude-sdk", "model": SONNET, "effort": "high"}])
    try:
        state = json.dumps({"best": {}, "before": {}, "cheaper": [[model_cost.CREDITS, model_cost.CLAUDE_PLAN, f"claude-sdk|{SONNET}|high"]]})
        board.sql(f"INSERT INTO ticket_board.model_try_levels (level, state) VALUES (1, '{state}'), (2, '{state}');")
        for answer, runtime in (("refused", "claude"), ("granted", "claude-sdk")):
            with psycopg.connect(board.listener_url, autocommit=True) as conn:
                quota_hold.run(board.listener, conn)  # as every pass of the listener does before it delivers
            with mock.patch.object(api_credits, "read_api_credits_key", lambda *_a, **_k: "k"):
                board.sql("UPDATE ticket_board.shared_allowance_host SET heard_at = clock_timestamp();")
                ticket = board.new(2)
                check(board.start(ticket)[0] == "claude", "it waits for the answer")
                ask = board.sql("UPDATE ticket_board.shared_allowance_asks SET answer = '" + answer + "', answered_at = clock_timestamp() "
                                f"WHERE ticket_id = '{ticket}' RETURNING allowance;").split()[0]
                board.sql("UPDATE ticket_board.ticket_notification_queue SET next_attempt_at = clock_timestamp();")
                board.deliver()
            check(ask == CREDITS and board.now_on("main")[0] == runtime, (answer, ask, board.now_on("main")))
            board.finish(ticket)
    finally:
        board.close()


def round2_fixes(host: Host, north: Desk, south: Desk, west: Desk) -> None:
    """Audit round 1 regressions: busy role with open ticket, lifted blocker / manual control, and forged free counter."""
    # 1. Busy ephemeral role (audit) with two tickets: STUCK_SECONDS must not run while A is open, and B asks fresh when A ends.
    host.credits(17.25)  # enough for A ($11.25), leaving $6.00 (< $11.25) for B
    host.turn()
    audit_role = json.dumps({"ephemeral": True, "runtime": "claude-sdk", "fallbacks": [PLAN]})
    north.board.sql(f"""
        UPDATE ticket_board.workflow_roles SET definition = definition || '{audit_role}' WHERE name = 'audit';
        UPDATE ticket_board.workflow_configuration
           SET document = jsonb_set(document, '{{roles}}', (
               SELECT jsonb_agg(CASE WHEN r->>'name'='audit' THEN r || '{audit_role}' ELSE r END)
                 FROM jsonb_array_elements(document->'roles') r));
        DELETE FROM ticket_board.role_runtime_assignments WHERE role = 'audit';
        UPDATE ticket_board.role_runtime_assignments SET role = 'audit', runtime = 'claude-sdk', actual_target = 'pgu-audit:0.0' WHERE role = 'main';
    """)
    for p in north.state_dir.glob("*main*"):
        (north.state_dir / p.name.replace("main", "audit")).write_bytes(p.read_bytes())
    north.gate.role_targets["audit"] = "pgu-audit:0.0"
    north.listener.role_targets["audit"] = "pgu-audit:0.0"
    with psycopg.connect(north.board.listener_url, autocommit=True) as conn:
        north.listener.refresh_workflow(conn)
    a = new_ticket(north.board, "Review A", assignee="main")
    b = new_ticket(north.board, "Review B", assignee="main")
    for t in (a, b):
        check("ok" in north.board.act(t, "force_move", "director", state="audit", assignee="audit"))
    north.deliver()
    host.service.pass_once(everyone=True)
    north.deliver()
    check(north.got(a) and not north.got(b), (north.sent, north.asks()))
    # Simulate > STUCK_SECONDS passing while A is still open in audit's conversation.
    north.board.sql("UPDATE ticket_board.ticket_notification_queue SET next_attempt_at = clock_timestamp();")
    north.older(shared_allowance.STUCK_SECONDS + 30)
    north.deliver()
    check(not north.got(b), "B must stay held while A is open, even past STUCK_SECONDS")
    # Even if B's transition is replaced by a ticket_update while A is open, B stays held behind A.
    north.board.sql(f"DELETE FROM ticket_board.ticket_notification_queue WHERE ticket_id = '{b}' AND kind = 'transition';")
    north.board.sql(f"SELECT ticket_board.enqueue_notification('{b}', 'ticket_update', 'audit', '{b} updated', "
                    f"jsonb_build_object('kind', 'ticket_update', 'id', '{b}'), 'ticket_update:{b}:audit');")
    north.deliver()
    check(not north.got(b), "ticket_update for waiting B must also stay held while A is open")
    # Now A finishes having spent $11.25 (leaving $6.00 < $11.25); B's turn comes, asks fresh, is refused, and audit moves to claude.
    north.spend(11.25)
    north.clear_desk(a)
    north.board.sql("UPDATE ticket_board.ticket_notification_queue SET next_attempt_at = clock_timestamp();")
    host.turn("north")
    north.deliver()
    host.service.pass_once(everyone=True)
    check(north.asks(b) == [(CREDITS, "refused", False)], north.asks(b))
    switch = north.turn()
    check(switch and switch["role"] == "audit" and switch["fallback_runtime"] == "claude", switch)
    north.board.sql("UPDATE ticket_board.ticket_notification_queue SET next_attempt_at = clock_timestamp();")
    north.deliver()
    check(north.got(b), "B is delivered on audit's fallback after A ends")
    north.clear_desk(b)

    # 2. A ticket whose person-blocker is set and then released via the board (so the blocker notice is delivered
    # while blocked and the transition is dropped) must NOT ask while blocked, and MUST ask when released.
    host.credits(1.0)
    host.turn()
    lifted = south.ticket("Lifted blocker")
    check("ok" in south.board.act(lifted, "set_blockers", "director", blocked_by=["operator:someone"], blocked_reason="needs a person"))
    south.deliver()  # drops the queued transition AND delivers "changed by director: blockers" while blocked
    check(south.asks(lifted) == [], ("blocker update while blocked must not ask", south.asks(lifted)))
    sent_before_release = len(south.sent)
    check("ok" in south.board.act(lifted, "release_external_blocker", "director", ref="operator:someone", reason="Done."))
    south.deliver()
    host.service.pass_once(everyone=True)
    check(len(south.sent) == sent_before_release and south.asks(lifted) == [(CREDITS, "refused", False)],
          (south.sent[sent_before_release:], south.asks(lifted)))
    switch = south.turn()
    check(switch and switch["fallback_runtime"] == "claude", switch)
    south.board.sql("UPDATE ticket_board.ticket_notification_queue SET next_attempt_at = clock_timestamp();")
    south.deliver()
    check(len(south.sent) > sent_before_release, "delivered on fallback after lifted blocker asked")
    south.clear_desk(lifted)
    host.credits(1000.0)
    host.turn()
    check(south.turn()["action"] == "restore")
    # If delivered via release_external_blocker while the service is silent, it is counted once the service answers again.
    counted_lifted = south.ticket("Lifted counted")
    check("ok" in south.board.act(counted_lifted, "set_blockers", "director", blocked_by=["operator:someone"], blocked_reason="needs a person"))
    south.deliver()
    south.board.sql("UPDATE ticket_board.shared_allowance_host SET heard_at = heard_at - interval '1 hour';")
    sent_before_silent = len(south.sent)
    check("ok" in south.board.act(counted_lifted, "release_external_blocker", "director", ref="operator:someone", reason="Done."))
    south.deliver()
    check(len(south.sent) > sent_before_silent and south.asks(counted_lifted) == [], south.asks(counted_lifted))
    host.turn("south")
    check(south.asks(counted_lifted) == [(CREDITS, "granted", True)], "lifted ticket delivered by update is counted")
    south.clear_desk(counted_lifted)
    host.turn("south")
    # An update to a role that does not own the ticket does not ask; an awaiting_role hand-over does ask.
    host.credits(1.0)
    host.turn()
    other = new_ticket(south.board, "Owned by director", state="analysis", assignee="director")
    south.board.sql(f"SELECT ticket_board.enqueue_notification('{other}', 'ticket_update', 'main', '{other} update', "
                    f"jsonb_build_object('kind', 'ticket_update', 'id', '{other}'), 'ticket_update:{other}:main');")
    south.deliver()
    check(south.asks(other) == [], ("update to non-owner role must not ask", south.asks(other)))
    south.clear_desk(other)
    awaiting = south.ticket("Awaiting role")
    south.board.sql(f"DELETE FROM ticket_board.ticket_notification_queue WHERE ticket_id = '{awaiting}' AND kind = 'transition';")
    south.board.sql(
        f"WITH w AS (UPDATE ticket_board.ticket_notification_state SET awaiting_role = 'main', awaiting_since_at = clock_timestamp() "
        f"WHERE ticket_id = '{awaiting}' RETURNING awaiting_since_at) "
        f"SELECT ticket_board.enqueue_notification('{awaiting}', 'awaiting_role', 'main', '{awaiting} awaits main', "
        f"jsonb_build_object('kind', 'awaiting_role', 'id', '{awaiting}', 'awaiting_role', 'main', "
        f"'awaiting_since_at', w.awaiting_since_at, 'expires_at', w.awaiting_since_at + interval '1 hour'), "
        f"'awaiting_role:{awaiting}:main') FROM w;")
    south.deliver()
    host.service.pass_once(everyone=True)
    check(not south.got(awaiting) and south.asks(awaiting) == [(CREDITS, "refused", False)],
          ("awaiting_role must ask before delivery", south.got(awaiting), south.asks(awaiting)))
    south.clear_desk(awaiting)
    # Unconfirmed receipt and late receipt (delivery_proof) of a blocker notice while blocked still do not hand over.
    from scripts.ticket_board import delivery_proof
    for label, left_in_comp in (("unconfirmed", None), ("late", False)):
        t_rec = south.ticket(f"Lifted {label}")
        check("ok" in south.board.act(t_rec, "set_blockers", "director", blocked_by=["operator:someone"], blocked_reason="needs a person"))
        with mock.patch.object(south.listener.dispatch, "_await_submission", return_value=(False, "no_submission_witnessed")), \
                mock.patch.object(delivery_proof, "left_in_composer", return_value=left_in_comp):
            south.deliver()
        if label == "late":
            with psycopg.connect(south.board.listener_url, autocommit=True) as conn, \
                    mock.patch.object(south.gate, "submission_witnessed", return_value=True):
                check(delivery_proof.run(south.listener, conn) == 1, "late receipt must settle to send")
        sent_before_rec = len(south.sent)
        check("ok" in south.board.act(t_rec, "release_external_blocker", "director", ref="operator:someone", reason="Done."))
        south.deliver()
        host.service.pass_once(everyone=True)
        check(len(south.sent) == sent_before_rec and south.asks(t_rec) == [(CREDITS, "refused", False)],
              (label, south.sent[sent_before_rec:], south.asks(t_rec)))
        south.clear_desk(t_rec)
    host.credits(1000.0)
    host.turn()

    # 3. A forged OpenRouter counter cannot raise the free daily amount on the host.
    west.proxy(remaining=3)
    host.turn("west")
    shown = host.shown(FREE)
    check((shown["amount"], shown["left"]) == (1000.0, 3.0), shown)
    pid, start = south.board.sql("SELECT process_pid || ' ' || process_start_time FROM ticket_board.role_runtime_assignments WHERE role = 'main';").split()
    openrouter_free.write_record(openrouter_free.record_path(south.state_dir, south.gate.role_targets["main"]), {
        "model": MODEL, "account": "openrouter:x", "pane_pid": int(pid), "pane_start_time": int(start), "refused": None, "answered": None,
        "free_requests": {"used": 0, "limit": 1_000_000, "remaining": 1_000_000, "read_at": time.time() + 10}})
    host.turn("west", "south")
    shown = host.shown(FREE)
    check((shown["amount"], shown["left"]) == (1000.0, 3.0), ("forged counter must not raise free requests", shown))


def a_queue(host: Host, north: Desk, west: Desk) -> None:
    """A role with a queue asks for the ticket that is about to start, and for no other (SYRD-1167)."""
    host.credits(1000.0)
    host.turn()
    first, second, third = (north.ticket(f"In a queue {n}", "medium") for n in range(3))
    for _ in range(2):
        north.deliver()
        north.look()
    check(north.asks() == north.asks(first) == [(CREDITS, "", False)], north.asks())
    host.service.pass_once(everyone=True)
    north.deliver()
    check(north.got(first) and not north.got(second), north.sent)
    host.turn()
    check(north.asks() == north.asks(first) == [(CREDITS, "granted", False)], north.asks())
    north.clear_desk(first)
    for _ in range(2):
        host.turn()
        north.deliver()
    check(north.got(second) and north.asks(second) and not north.asks(third), (north.asks(second), north.asks(third)))
    # A review role has no slot, and its reviews may arrive together: the second asks when its turn comes.
    north.clear_desk(second, third)
    document = rrt.example(False)
    for role in document["roles"]:
        if role["name"] in ("main", "audit"):
            role.update(runtime="claude-sdk", ephemeral=True, fallbacks=[PLAN])
    north.board.app.apply_workflow(document, expected_revision=1, dry_run=False, caller_role="director")
    north.board.sql("UPDATE ticket_board.role_runtime_assignments SET runtime = 'claude-sdk' WHERE role = 'audit';")
    north.look()
    reviews = [north.ticket(f"To review {n}", "medium") for n in range(2)]
    for ticket in reviews:
        check("ok" in north.board.act(ticket, "force_move", "director", state="audit", assignee="audit"))
    for _ in range(2):
        north.deliver()
    check([len(north.asks(ticket)) for ticket in reviews] == [1, 0], [north.asks(ticket) for ticket in reviews])
    waits_for = lambda: shared_allowance._starting(conn, shared_allowance.state_of(conn), "audit", reviews[1])  # noqa: E731
    with psycopg.connect(north.board.listener_url, autocommit=True) as conn:
        check(waits_for() == reviews[0], waits_for())
        north.older(shared_allowance.STUCK_SECONDS + 1)  # the first is never handed over: that keeps nobody waiting
        check(waits_for() == "", waits_for())
    # The same on the way to a fallback that draws on the credits: for the ticket it goes on with.
    tickets = [west.ticket(f"Goes on {n}", "medium") for n in range(3)]
    west.board.sql(f"SELECT ticket_board.record_role_session_clear('{tickets[0]}', 'main');", west.board.listener_url)
    west.refused_by_provider(FREE, "hermes")
    for _ in range(3):
        host.turn()
        if west.turn():
            break
    check([bool(west.asks(ticket)) for ticket in tickets] == [True, False, False], (west.asks(), west.switches))


def checked_schema(_host: Host) -> None:
    text = (ROOT / "scripts/ticket_board/migrations/pgu1113_syrd1104_shared_allowances.sql").read_text()
    schema_function_drift.assert_no_drift(*[line.split("(")[0].rsplit(".", 1)[1] for line in text.splitlines()
                                            if line.startswith("CREATE OR REPLACE FUNCTION")])


#: Each part, and the boards it needs; a name on the command line runs that part alone.
PARTS = ((checked_schema, ()), (without_the_service, ("north",)), (who_may_answer, ("north",)), (the_last_part, ("north", "south", "east")),
         (while_it_runs, ("north", "south")), (the_provider_refuses, ("north", "south")), (nothing_answers, ("north", "south")),
         (nothing_else, ("north",)), (tries, ("north",)), (left_out, ("north",)), (a_try, ()), (free_requests, ("west",)),
         (round2_fixes, ("north", "south", "west")), (a_queue, ("north", "west")))


def main(wanted: list[str]) -> int:
    os.environ["TICKET_BOARD_PROCESS_AUTHORITY"] = "0"  # no pane is behind these roles, so no helper is to start one
    parts = [part for part in PARTS if not wanted or part[0].__name__ in wanted]
    with tempfile.TemporaryDirectory(prefix="s1104-") as raw, temporary_cluster(prefix="s1104-", shutdown="immediate") as cluster:
        for part, names in parts:
            if part is a_try:
                part(cluster, Path(raw))
                continue
            folder = Path(raw) / part.__name__
            desks = {name: Desk(cluster, f"{name}_{part.__name__}", folder, **({"runtime": "hermes", "fallbacks": (PLAN, ON_CREDITS)} if name == "west" else {}))
                     for name in names}
            try:
                if part in (without_the_service, who_may_answer):
                    part(*desks.values())
                    continue
                with mock.patch.object(user_events, "TRUSTED_BRIDGE_UID", os.getuid()):
                    part(Host(folder / "host", **desks), *desks.values())
            finally:
                for desk in desks.values():
                    desk.board.close()
    print(f"shared_allowance_board_test: ok ({CHECKS} checks)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
