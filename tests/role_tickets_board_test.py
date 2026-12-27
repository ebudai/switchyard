#!/usr/bin/env python3
"""SYRD-1167: what counts as the ticket a role is on, on a real board: for a reviewer, for the hand-over while the role is
on its way back to its own provider, and for the upgrade that puts right what a switch marked before."""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import router_role_board_test as rrt  # noqa: E402  (isolates the tmux bus)
import psycopg  # noqa: E402
import ticket_board_write_api_test as fixture  # noqa: E402
from scripts.ticket_board import role_tickets  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402
from ticket_size_fallback_test import Office  # noqa: E402
from ticket_size_test import new_ticket  # noqa: E402

MIGRATIONS = ROOT / "scripts/ticket_board/migrations"
MIGRATION = MIGRATIONS / "pgu1115_syrd1167_only_the_running_ticket_moves.sql"
#: What replaced one of its functions each since.
REPLACED_BY = (MIGRATIONS / "pgu1120_syrd1150_hand_over_after_hold.sql",
               MIGRATIONS / "pgu1136_syrd1210_released_after_another_ticket.sql")
FUNCTION = r"^CREATE OR REPLACE FUNCTION .*?^\$\$;"
#: What the board holds about main and one ticket, as the upgrade keeps it.
RECORDS = """SELECT jsonb_build_object(
    'clears', (SELECT jsonb_agg(to_jsonb(c)) FROM ticket_board.ticket_role_session_clears c WHERE c.ticket_id = '{ticket}' AND c.role = 'main'),
    'sessions', (SELECT jsonb_agg(to_jsonb(r) ORDER BY r.id) FROM ticket_board.ticket_role_sessions r WHERE r.ticket_id = '{ticket}' AND r.role = 'main'),
    'usage', (SELECT jsonb_agg(to_jsonb(u) ORDER BY u.id) FROM ticket_board.ticket_token_usage u WHERE u.ticket_id = '{ticket}' AND u.role = 'main'))"""
AGY = {"runtime": "agy", "model": "gemini-4-neon-medium"}
CHECKS = 0


def check(condition: object, detail: object = "") -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


class Desk(Office):
    def __init__(self, cluster, name: str, folder: Path) -> None:
        document = rrt.example(name == "router")
        for role in document["roles"]:
            if role["name"] == "audit":
                role.update(runtime="claude", ephemeral=True, fallbacks=[AGY])
        super().__init__(cluster, name, folder, [AGY], document)
        self.gate.is_busy = self.gate.pre_send_busy = self.gate.anti_clobber_busy = lambda _target: False
        self.listener.session_clear.settle_seconds = lambda: 0.0

    def tickets(self, count: int, role: str = "main") -> list[str]:
        made = []
        for number in range(count):
            made.append(new_ticket(self.board, f"For {role} {number}", assignee="main" if role == "main" else "app"))
            if role == "audit":
                answer = self.board.act(made[-1], "force_move", "director", state="audit", assignee="audit")
                check("ok" in answer, answer)
        return made

    def starts(self, ticket: str, role: str = "main") -> None:
        self.board.sql(f"SELECT ticket_board.record_role_session_clear('{ticket}', '{role}');", self.board.listener_url)

    def current(self, role: str = "main") -> list[tuple[str, bool]]:
        found = self.board.sql(f"SELECT coalesce(json_agg(json_build_array(ticket_id, begun)), '[]') FROM ticket_board.role_current_tickets('{role}');",
                               self.board.listener_url)
        return [tuple(row) for row in json.loads(found)]

    def marked(self, role: str = "main") -> set[str]:
        return set(self.board.sql(f"SELECT ticket_id FROM ticket_board.ticket_role_session_clears WHERE role = '{role}';").split())

    def switch(self, role: str) -> list[str]:
        self.board.sql(f"SELECT ticket_board.record_role_fallback_switch('{role}', 1, 'claude', 'claude-opus-5-6', 'claude', 'claude-opus-5-6', "
                       "'agy', 'gemini-4-neon-medium', '', NULL, clock_timestamp() + interval '1 hour', 'provider_quota_hold', NULL, '');",
                       self.board.listener_url)
        return sorted(self.handed("provider_fallback_handoff", role))

    def back(self, role: str) -> None:
        self.board.sql(f"SELECT ticket_board.end_role_fallback('{role}', 'primary_hold_cleared', true, true);", self.board.listener_url)

    def handed(self, kind: str, role: str) -> list[str]:
        return self.board.sql(f"SELECT ticket_id FROM ticket_board.ticket_notification_queue WHERE target_role = '{role}' "
                              f"AND payload->>'kind' = '{kind}' AND dead_lettered_at IS NULL;").split()


def reviewer(desk: Desk) -> None:
    """A review role has no slot: it is on what it was handed, else on the one it takes next."""
    first, second, third = desk.tickets(3, "audit")
    check(desk.current("audit") == [(first, False)], desk.current("audit"))
    desk.starts(first, "audit")
    check(desk.current("audit") == [(first, True)], desk.current("audit"))
    desk.board.sql("DELETE FROM ticket_board.ticket_notification_queue WHERE target_role = 'audit';")  # the notices were sent
    check(desk.switch("audit") == [first] and desk.marked("audit") == {first}, f"one review moves: {desk.marked('audit')}")
    desk.clear_desk(first)
    check(desk.current("audit") == [(second, False)], desk.current("audit"))
    desk.back("audit")
    check(desk.marked("audit") <= {first} and not desk.handed("provider_fallback_return_handoff", "audit"), "a return starts none either")
    # One that comes back in a later round has its conversation behind another's: the role goes home before it takes it up.
    for ticket in (second, third):
        desk.starts(ticket, "audit")
    check((third, True) in desk.current("audit"), desk.current("audit"))
    check("ok" in desk.board.act(second, "force_move", "director", state="in_progress", assignee="app"), "kicked back")
    desk.switch("audit")
    desk.board.sql("UPDATE ticket_board.role_runtime_assignments SET runtime = 'agy', generation = generation + 1 WHERE role = 'audit';")
    desk.clear_desk(third)
    check("ok" in desk.board.act(second, "force_move", "director", state="audit", assignee="audit"), "and here again")
    with psycopg.connect(desk.board.listener_url, autocommit=True) as conn:
        check(role_tickets._rows(conn, "audit") == [(second, False)], role_tickets._rows(conn, "audit"))
    check((desk.turn() or {}).get("action") == "restore", f"back on its own provider: {desk.switches}")


def told_of(desk: Desk) -> None:
    """An implementer is on the ticket that holds its slot, whatever it was told meanwhile about one that waits."""
    running, waiting, _third = desk.tickets(3)
    desk.starts(running)
    desk.board.sql(f"DELETE FROM ticket_board.ticket_notification_queue WHERE ticket_id = '{waiting}'; INSERT INTO "
                   f"ticket_board.notification_trace (event, ticket_id, target_role, kind) VALUES ('send', '{waiting}', 'main', 'ticket_update');")
    check(desk.board.sql(f"SELECT ticket_board.ticket_was_handed_over('{waiting}', 'main');", desk.board.listener_url) == "t", "it was sent something")
    check(desk.current() == [(running, True)], desk.current())
    desk.switch("main")
    check(desk.marked() == {running}, desk.marked())


def delivery(desk: Desk) -> None:
    """Between the end of one ticket and the start of the next the role goes back, and the notice waits for that."""
    first, second, third = desk.tickets(3)
    desk.starts(first)
    desk.held("claude")
    check((desk.turn() or {}).get("action") == "switch" and desk.marked() == {first}, f"on its fallback: {desk.switches} {desk.marked()}")
    desk.deliver()
    desk.released()
    check(desk.turn() is None, "not in the middle of a ticket")
    desk.deliver()
    check("goes back" not in desk.waiting(first), f"whose own notices do not wait: {desk.waiting(first)}")
    desk.clear_desk(first)
    desk.sent.clear()
    desk.deliver()
    check(not desk.sent_about(second) and "main goes back to its own provider first" in desk.waiting(second), desk.waiting(second))
    check((desk.turn() or {}).get("action") == "restore", desk.switches)
    desk.deliver()
    check(desk.sent_about(second) and not desk.sent_about(third) and desk.marked() & {second, third} == {second}, (desk.sent, desk.marked()))
    # While its provider is held it starts on the fallback at once; and it does not wait for ever for a return that fails.
    desk.held("claude")
    check((desk.turn() or {}).get("action") == "switch", desk.switches[-1])
    desk.clear_desk(second)
    desk.sent.clear()
    desk.deliver()
    check(desk.sent_about(third) and "goes back" not in desk.waiting(third), (desk.sent, desk.waiting(third)))
    desk.clear_desk(third)
    fourth = desk.tickets(1)[0]
    desk.released()
    desk.sent.clear()
    desk.deliver()
    check(not desk.sent_about(fourth), desk.sent)
    with mock.patch.object(role_tickets, "RETURN_SECONDS", 0.0):
        desk.deliver()
    check(desk.sent_about(fourth), f"it starts where the role is: {desk.waiting(fourth)}")


def router(desk: Desk) -> None:
    """Router holds work in Implementation without a slot there: it is on the one it was handed, not on the lowest."""
    first, second = (new_ticket(desk.board, f"To place {number}") for number in range(2))
    check(desk.current("router") == [(first, False)], desk.current("router"))
    desk.starts(second, "router")
    check(desk.current("router") == [(second, True)], desk.current("router"))


def upgrade(desk: Desk) -> None:
    """The functions as they were mark the whole queue; the migration takes that back for all its role was never given."""
    board = desk.board
    old = []
    for name, function in (("pgu1112_syrd1148_hold_outlives_switch.sql", "record_role_fallback_switch"),
                           ("pgu1095_syrd1076_fallback_return_handover.sql", "end_role_fallback")):
        old += re.findall(rf"^CREATE OR REPLACE FUNCTION ticket_board\.{function}\(.*?^\$\$;", (MIGRATIONS / name).read_text(), re.S | re.M)
    check(len(old) == 3, len(old))
    # Each kept for one reason alone; `running` for holding the role's place, with nothing on record about how it was told.
    kept = ("running", "handed", "updated", "unseen", "cleared", "claimed", "continued", "committed")
    back = ("waiting", "blocked", "credited", "told_while_blocked")
    names = dict(zip(kept + back, desk.tickets(len(kept + back))))
    reviews = desk.tickets(2, "audit")
    desk.starts(names["running"])
    desk.starts(reviews[0], "audit")
    board.sql("\n".join(old))
    for role in ("main", "audit"):
        desk.switch(role)
    # Audit's switch was an hour ago, and its marks are now those of its return.
    board.sql("UPDATE ticket_board.role_provider_fallbacks SET switched_at = switched_at - interval '1 hour' WHERE role = 'audit';")
    desk.back("audit")
    check(desk.marked() == set(names.values()) and desk.marked("audit") == set(reviews), f"as on 2026-12-24: {desk.marked()} {desk.marked('audit')}")
    trace = ("INSERT INTO ticket_board.notification_trace (event, ticket_id, target_role, kind, detail) VALUES ('{}', '{}', '{}', '{}', '{}');").format
    board.sql("DELETE FROM ticket_board.ticket_notification_queue WHERE target_role = 'main';"
              + trace("session_clear", reviews[0], "audit", "transition", "{}")
              + trace("send", names["handed"], "main", "provider_fallback_handoff", "{}")
              # Its hand-off was dropped, and it started when the role heard that its blocker was gone (SYRD-1161, SYRD-1165).
              + trace("send", names["updated"], "main", "ticket_update", "{}")
              + trace("send_unconfirmed", names["unseen"], "main", "ticket_update", "{}")
              + trace("session_clear", names["cleared"], "main", "transition", "{}")
              + trace("send", names["told_while_blocked"], "main", "ticket_update", '{"ticket_blocked": true}')
              + trace("send", names["waiting"], "director", "cross_model_fallback", "{}")
              + f"INSERT INTO ticket_board.pull_claims (ticket_id, role, via) VALUES ('{names['claimed']}', 'main', 'self');"
              f"UPDATE ticket_board.ticket_role_sessions SET commit_hash = '{'a' * 40}' WHERE ticket_id = '{names['committed']}' AND role = 'main';"
              f"INSERT INTO ticket_board.ticket_context_continuations (ticket_id, role, decision, from_ticket, shared_root, shared_ancestor, "
              f"reason, applied_at) VALUES ('{names['continued']}', 'main', 'continue', '{names['running']}', '{names['running']}', '{names['running']}', 'goes on', clock_timestamp());"
              # From the false note the listener credits a waiting ticket with the running one's conversation and its use.
              "INSERT INTO ticket_board.ticket_token_usage (ticket_id, role, round, runtime, usage_source, total_tokens) "
              "SELECT id, 'main', 1, 'agy', 'allowance', 5000000 FROM ticket_board.tickets WHERE assignee = 'main';"
              f"UPDATE ticket_board.ticket_role_sessions SET session_id = 's-9' WHERE ticket_id = '{names['credited']}' AND role = 'main';")
    for name in ("blocked", "updated", "told_while_blocked"):  # as the Director did on syrd
        answer = board.act(names[name], "set_blockers", "director", blocked_by=[names["running"]], blocked_reason="waits for it")
        check("ok" in answer and board.sql(f"SELECT count(*) FROM ticket_board.ticket_blockers WHERE ticket_id = '{names[name]}' AND NOT resolved;") == "1", answer)
    board.sql(f"DELETE FROM ticket_board.ticket_notification_queue WHERE target_role = 'main' AND ticket_id = '{names['running']}';")
    named = lambda found: {name for name, ticket in names.items() if ticket in found}  # noqa: E731
    before = {name: board.sql(RECORDS.format(ticket=ticket)) for name, ticket in names.items()}
    for _ in range(2):  # the second time there is nothing left to do
        fixture.run(["psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "-d", board.admin, "-f", str(MIGRATION)])
        check(named(desk.marked()) == set(kept), f"marked: {named(desk.marked()) ^ set(kept)}")
        check(desk.marked("audit") == {reviews[0]}, f"a return's marks: {desk.marked('audit')}")
        for table in ("ticket_role_sessions", "ticket_token_usage"):
            found = named(board.sql(f"SELECT ticket_id FROM ticket_board.{table} WHERE role = 'main';").split())
            check(found == set(kept), f"{table}: {found ^ set(kept)}")
        for name in kept:
            check(board.sql(RECORDS.format(ticket=names[name])) == before[name], f"{name} is as it was")
        for name in back:
            archived = json.loads(board.sql(f"SELECT coalesce(json_agg(records), '[]') FROM ticket_board.taken_back_marks WHERE ticket_id = '{names[name]}';"))
            check(len(archived) == 1 and {k: archived[0][k] for k in ("clears", "sessions", "usage")} == json.loads(before[name]), f"{name} is kept whole: {archived}")
        handed = named(board.sql("SELECT ticket_id FROM ticket_board.ticket_stage_periods WHERE role = 'main' AND left_at IS NULL AND handed_at IS NOT NULL;").split())
        check(not handed & set(back), handed)
        flags = named(board.sql("SELECT ticket_id FROM ticket_board.ticket_cross_model_flags WHERE role = 'main' AND resolved_at IS NULL;").split())
        check(not flags & set(back), flags)
        check(desk.current() == [(names["running"], True)], desk.current())
    check(board.sql(f"SELECT ticket_board.role_session_clear_pending('{names['waiting']}', 'main');", board.listener_url) == "t", "its start is still to come")


def grants(desk: Desk) -> None:
    schema = (ROOT / "scripts/ticket_board/schema.sql").read_text()  # each function by its text: two of the names have overloads
    functions = re.findall(FUNCTION, MIGRATION.read_text(), re.S | re.M)
    replaced = [one for migration in REPLACED_BY for one in re.findall(FUNCTION, migration.read_text(), re.S | re.M)]
    name = lambda one: one.split("(", 1)[0]  # noqa: E731
    now = [next((new for new in replaced if name(new) == name(one)), one) for one in functions]
    check(len(functions) == 4 and [name(a) for a, b in zip(functions, now) if a != b]
          == [f"CREATE OR REPLACE FUNCTION ticket_board.{one}" for one in ("ticket_was_handed_over", "role_current_tickets")],
          "two of them have a newer text (SYRD-1150, SYRD-1210)")
    functions = now
    check(all(schema.count(one) == 1 for one in functions), "a new board and an upgraded one run the same functions")
    for call in ("ticket_was_handed_over(text, text)", "role_current_tickets(text)"):
        may = desk.board.sql("SELECT string_agg(rolname, ',' ORDER BY rolname) FROM pg_roles WHERE rolname LIKE 'ticket_board%' AND NOT rolsuper "
                             f"AND has_function_privilege(rolname, 'ticket_board.{call}', 'EXECUTE');").split(",")
        check(set(may) - {"ticket_board_owner"} == {"ticket_board_listener"}, f"{call}: {may}")


Desk.sent_about = lambda self, ticket: [m for m in self.sent if ticket in m]
PARTS = (reviewer, router, told_of, delivery, upgrade, grants)


def main(wanted: list[str]) -> int:
    os.environ["TICKET_BOARD_PROCESS_AUTHORITY"] = "0"  # no pane is behind these roles, so no helper is to start one
    failed = []
    with tempfile.TemporaryDirectory(prefix="s1167-") as raw, temporary_cluster(prefix="s1167-", shutdown="immediate") as cluster:
        for part in [part for part in PARTS if not wanted or part.__name__ in wanted]:
            desk = Desk(cluster, part.__name__, Path(raw))
            try:
                part(desk)
                print(f"{part.__name__}: ok", flush=True)
            except AssertionError as wrong:
                failed.append(part.__name__)
                print(f"{part.__name__}: {wrong}", flush=True)
            finally:
                desk.board.close()
    print(f"role_tickets_board_test: {'FAILED' if failed else 'ok'} ({CHECKS} checks)")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
