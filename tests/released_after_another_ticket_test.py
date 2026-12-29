#!/usr/bin/env python3
"""SYRD-1210: a ticket released from a hold does not go on in another ticket's conversation.

An owner that had a ticket before its hold was told of the hold's end by an update, and never cleared (SYRD-1150), also
when it had been handed another ticket meanwhile: it went on with the released one in the other one's conversation. On a
board with no pull policy it now gets the ticket handed over again: one `/clear` and one notice, which says what ended the
hold. With nothing in between it is told as before.

On open_ticket_hold_test's rig: production-built boards, the real HTTP server, and one long-lived real listener with the
real pane gate and hook states; only tmux's answers and the typing are stood in for. One case runs on a board this
ticket's base built, upgraded while the ticket is held.

* each way a hold can end: with another review done in between, with that one still open, and with nothing in between;
* a listener restart between the clear and the notice; a second hold before and after the notice; a comment that joins it;
* an implementer; news of another ticket; an owner that ends its own wait;
* a provider switch while the ticket is held, and while it waits behind the other one, whichever has the lower number;
* a pull board, a role that keeps one conversation, and an upgraded board.
"""

from __future__ import annotations

import re
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import fixture_processes  # noqa: E402
import open_ticket_hold_test as rigs  # noqa: E402
from open_ticket_hold_test import Rig, check, document, fixture, rig_board, temporary_cluster  # noqa: E402
from hold_ended_hand_over_test import HOLDS, PERSON, moment_over, queue, texts, tree_at  # noqa: E402
from returned_ticket_clear_test import restarted, switch  # noqa: E402

#: Main's commit this ticket is cut from.
BEFORE = "d848c51a482b4c8e6db459d050aaf495083e58dd"
#: The upgrade, for the case that has one.
UPGRADE = None

CHANGED = "(in audit, that you own) was changed by director: {} -- re-read it before continuing."
#: What an owner that has the ticket is told of each way out, as before this ticket: manual control's end tells nobody.
TOLD = {"blocker cleared": CHANGED.format("blockers"),
        "person's blocker released": CHANGED.format(f"external blocker released ({PERSON}): The key is in place."),
        "wait cleared": CHANGED.format("the wait on ops was cleared"),
        "manual control ended": None, "manual control ended by an edit": None}
RELEASED = "person's blocker released"


def settle(rig: Rig) -> None:
    """Everything due is delivered, and every turn it started has ended. The second auditor stays in its own."""
    for _ in range(3):
        rig.passes()
        for role in rig.targets:
            if role != "audit-2":
                rig.turn_ends(role)


def about(rig: Rig, mark: int, role: str, ticket: str) -> list[str]:
    """Each clear typed into `role`'s pane since `mark`, and each notice that names `ticket`, whole."""
    return [m for m in texts(rig, mark, role) if m.startswith("/") or m.startswith(ticket)]


def review(rig: Rig, ticket: str) -> None:
    """Handed to Audit for the first time, on a cleared conversation; its turn ends with no verdict."""
    mark = len(rig.typed)
    rig.seed(ticket, "audit", "audit")
    settle(rig)
    got = about(rig, mark, "audit", ticket)
    check(got == ["/clear", f"{ticket} -- {ticket} entered Audit"], f"{ticket} is handed over: {rig.typed[mark:]}")


def sign_off(rig: Rig, ticket: str) -> None:
    rig.do(ticket, "audit_sign_off", "audit", text="Audited.")
    rig.turn_ends("audit")
    settle(rig)


def held(rig: Rig, ticket: str, way: str) -> None:
    HOLDS[way][0](rig, ticket)
    settle(rig)


def release(rig: Rig, ticket: str, way: str) -> None:
    HOLDS[way][1](rig, ticket)
    rig.sql("UPDATE ticket_board.ticket_notification_queue SET next_attempt_at = clock_timestamp() "  # a wait's moment is over
            f"WHERE ticket_id = '{ticket}';")


def again(ticket: str, way: str) -> list[str]:
    """One clear, and one notice with what ended the hold. The end of a blocking ticket has its own words (SYRD-124)."""
    says = " is unblocked" if way == "blocking ticket done" else " is active again in Audit"
    return ["/clear", f"{ticket} -- {ticket}{says}{HOLDS[way][2]}"]


def ways(part: int) -> list[tuple[int, str]]:
    return [(number, way) for number, way in enumerate(HOLDS) if number % 2 == part]


def blockers(rig: Rig) -> None:
    rig.in_a_turn("audit-2")  # no idle owner for the board to give a review to
    for blocker in ("PGU-900", "PGU-901"):
        rig.seed(blocker, "analysis", "director")


def done_in_between(rig: Rig, part: int) -> None:
    """The other review is over when the hold ends."""
    blockers(rig)
    for number, way in ways(part):
        first, other = f"PGU-{100 + 2 * number}", f"PGU-{101 + 2 * number}"
        review(rig, first)
        held(rig, first, way)
        review(rig, other)
        sign_off(rig, other)
        mark = len(rig.typed)
        release(rig, first, way)
        settle(rig)
        check(about(rig, mark, "audit", first) == again(first, way), f"{way}, {other} in between: {rig.typed[mark:]}")
        check(queue(rig, first) == [], f"{way}: nothing more to tell: {queue(rig, first)}")
        sign_off(rig, first)


def done_in_between_1(rig: Rig) -> None:
    done_in_between(rig, 0)


def done_in_between_2(rig: Rig) -> None:
    done_in_between(rig, 1)


def still_open(rig: Rig, part: int) -> None:
    """The other review is still open when the hold ends: the released one waits its turn, and tells nobody meanwhile."""
    blockers(rig)
    for number, way in ways(part):
        first, other = f"PGU-{200 + 2 * number}", f"PGU-{201 + 2 * number}"
        review(rig, first)
        held(rig, first, way)
        review(rig, other)
        mark = len(rig.typed)
        release(rig, first, way)
        settle(rig)
        check(about(rig, mark, "audit", first) == [], f"{way}: nothing of {first} while {other} is open: {rig.typed[mark:]}")
        check(rig.waiting(first, "audit") == [f"open_ticket: {other} is still open with audit"],
              f"{way}: its hand-off waits, once: {rig.waiting(first, 'audit')}")
        sign_off(rig, other)
        check(about(rig, mark, "audit", first) == again(first, way), f"{way}, after {other}: {rig.typed[mark:]}")
        check(queue(rig, first) == [], f"{way}: nothing more to tell: {queue(rig, first)}")
        sign_off(rig, first)


def still_open_1(rig: Rig) -> None:
    still_open(rig, 0)


def still_open_2(rig: Rig) -> None:
    still_open(rig, 1)


def nothing_in_between(rig: Rig) -> None:
    """Told as before, by one update and with no clear; also when another review came before the ticket's own hand-off."""
    blockers(rig)
    review(rig, "PGU-299")
    sign_off(rig, "PGU-299")
    for number, (way, told) in enumerate(TOLD.items()):
        ticket = f"PGU-{300 + number}"
        review(rig, ticket)
        held(rig, ticket, way)
        mark = len(rig.typed)
        release(rig, ticket, way)
        settle(rig)
        check(about(rig, mark, "audit", ticket) == ([f"{ticket} -- {ticket} {told}"] if told else []),
              f"{way}, nothing in between: {rig.typed[mark:]}")
        sign_off(rig, ticket)


def listener_restart(rig: Rig) -> None:
    """The listener stops after the clear and before the notice: the next one sends no second clear."""
    blockers(rig)
    for number, way in enumerate(way for way in TOLD if way != "manual control ended by an edit"):
        first, other = f"PGU-{400 + 2 * number}", f"PGU-{401 + 2 * number}"
        review(rig, first)
        held(rig, first, way)
        review(rig, other)
        sign_off(rig, other)
        mark = len(rig.typed)
        rig.listener.eligibility.hold_for_delivery = lambda *_a: None  # the send is held, after the clear
        release(rig, first, way)
        rig.passes()
        check(about(rig, mark, "audit", first) == ["/clear"], f"{way}: cleared, not yet sent: {rig.typed[mark:]}")
        restarted(rig)
        rig.turn_ends("audit")
        settle(rig)
        check(about(rig, mark, "audit", first) == again(first, way), f"{way}: one clear across the restart: {rig.typed[mark:]}")
        sign_off(rig, first)


def held_once_more(rig: Rig) -> None:
    """A second hold before the notice goes out: one hand-off, after the last. One after it, with nothing new: an update."""
    blockers(rig)
    review(rig, "PGU-500")
    held(rig, "PGU-500", RELEASED)
    review(rig, "PGU-501")
    release(rig, "PGU-500", RELEASED)
    settle(rig)
    held(rig, "PGU-500", "wait cleared")
    check(rig.waiting("PGU-500", "audit") == [], f"held again, nothing is to be handed over: {queue(rig, 'PGU-500')}")
    mark = len(rig.typed)
    release(rig, "PGU-500", "wait cleared")
    settle(rig)
    sign_off(rig, "PGU-501")
    check(about(rig, mark, "audit", "PGU-500") == again("PGU-500", "wait cleared"), f"once: {rig.typed[mark:]}")
    held(rig, "PGU-500", RELEASED)
    mark = len(rig.typed)
    release(rig, "PGU-500", RELEASED)
    settle(rig)
    check(about(rig, mark, "audit", "PGU-500") == [f"PGU-500 -- PGU-500 {TOLD[RELEASED]}"],
          f"its conversation is the pane's again: {rig.typed[mark:]}")


def comment_joins(rig: Rig) -> None:
    """The comment that follows a cleared wait goes with the notice (SYRD-797), and is not told on its own."""
    blockers(rig)
    review(rig, "PGU-510")
    held(rig, "PGU-510", "wait cleared")
    review(rig, "PGU-511")
    sign_off(rig, "PGU-511")
    mark = len(rig.typed)
    rig.do("PGU-510", "clear_awaiting_role", "director")
    rig.passes(elapsed=False)
    check(about(rig, mark, "audit", "PGU-510") == [], f"half a minute for the comment: {rig.typed[mark:]}")
    rig.do("PGU-510", "add_comment", "director", text="Use the second image.")
    settle(rig)
    got = about(rig, mark, "audit", "PGU-510")
    check(len(got) == 2 and got[0] == "/clear"
          and got[1].startswith("PGU-510 -- PGU-510 is active again in Audit, released by director: the wait on ops was cleared; "
                                "new comment at "), f"one notice with both: {got}")


def answered(rig: Rig) -> None:
    """The reviewer asked another role, and took the next review meanwhile. The end of that wait brings the first one back."""
    blockers(rig)
    review(rig, "PGU-520")
    rig.do("PGU-520", "request_dependency", "audit", role="ops", reason="Which image?")
    settle(rig)
    review(rig, "PGU-521")
    sign_off(rig, "PGU-521")
    mark = len(rig.typed)
    # Any write of the awaited role but a comment ends the wait, and told nobody before.
    rig.sql("BEGIN; SET LOCAL ticket_board.caller_role = 'ops'; SELECT ticket_board.touch_ticket('PGU-520'); COMMIT;", rig.admin)
    moment_over(rig)
    settle(rig)
    check(about(rig, mark, "audit", "PGU-520") == ["/clear", "PGU-520 -- PGU-520 is active again in Audit, released by ops: "
                                                             "the wait on ops was cleared"], f"answered: {rig.typed[mark:]}")
    # Ends its own wait: it knows, and is told nothing, as before.
    rig.do("PGU-520", "request_dependency", "audit", role="ops", reason="And the size?")
    settle(rig)
    review(rig, "PGU-522")
    sign_off(rig, "PGU-522")
    mark = len(rig.typed)
    rig.do("PGU-520", "clear_awaiting_role", "audit")
    moment_over(rig)
    settle(rig)
    check(about(rig, mark, "audit", "PGU-520") == [], f"it ended the wait itself: {rig.typed[mark:]}")


def news_only(rig: Rig) -> None:
    """News of another ticket that was never handed over is not "in between"."""
    blockers(rig)
    review(rig, "PGU-530")
    rig.seed("PGU-531", "audit", "audit")
    rig.passes()
    rig.turn_ends("audit")
    rig.do("PGU-531", "set_blockers", "director", blocked_by=["PGU-900"], blocked_reason="needs PGU-900")
    held(rig, "PGU-530", RELEASED)
    check(any("PGU-531" in m for m in texts(rig, 0, "audit")) and texts(rig, 0, "audit").count("/clear") == 1,
          f"Audit is told of PGU-531, and not handed it: {rig.typed}")
    mark = len(rig.typed)
    release(rig, "PGU-530", RELEASED)
    settle(rig)
    check(about(rig, mark, "audit", "PGU-530") == [f"PGU-530 -- PGU-530 {TOLD[RELEASED]}"], f"after only news: {rig.typed[mark:]}")


def implementer(rig: Rig) -> None:
    """A blocked ticket gives its slot to the next one (SYRD-772), and gets it back when that one is done."""
    def handed(ticket: str, mark: int) -> None:
        got = about(rig, mark, "app", ticket)
        check(len(got) == 2 and got[0] == "/clear", f"{ticket} is handed to app: {rig.typed[mark:]}")

    mark = len(rig.typed)
    rig.seed("PGU-600", "in_progress", "app")
    settle(rig)
    handed("PGU-600", mark)
    held(rig, "PGU-600", RELEASED)
    mark = len(rig.typed)
    rig.seed("PGU-601", "in_progress", "app")
    settle(rig)
    handed("PGU-601", mark)
    rig.do("PGU-601", "force_move", "director", state="done", assignee="unassigned")
    settle(rig)
    mark = len(rig.typed)
    release(rig, "PGU-600", RELEASED)
    settle(rig)
    got = about(rig, mark, "app", "PGU-600")
    check(len(got) == 2 and got[0] == "/clear" and got[1].endswith(HOLDS[RELEASED][2]), f"released after PGU-601: {got}")
    # And with the other one still in its slot: it comes back when that is done, by the queue's own hand-off.
    held(rig, "PGU-600", RELEASED)
    rig.seed("PGU-602", "in_progress", "app")
    settle(rig)
    mark = len(rig.typed)
    release(rig, "PGU-600", RELEASED)
    settle(rig)
    check(about(rig, mark, "app", "PGU-600") == [], f"behind PGU-602 it is not app's to do yet: {rig.typed[mark:]}")
    rig.do("PGU-602", "force_move", "director", state="done", assignee="unassigned")
    settle(rig)
    got = about(rig, mark, "app", "PGU-600")
    check(len(got) == 2 and got[0] == "/clear", f"its turn: {got}")


def switches(rig: Rig, order: tuple[str, str], when: str) -> None:
    """A provider switch moves what is under way. The other ticket is; the held one, or the one that waits behind it, is not."""
    first, other = order
    blockers(rig)
    review(rig, first)
    held(rig, first, "wait cleared")
    review(rig, other)
    mark = len(rig.typed)
    if when == "held":
        switch(rig)
        settle(rig)
        release(rig, first, "wait cleared")
    else:
        release(rig, first, "wait cleared")
        settle(rig)
        switch(rig)
    settle(rig)
    check(about(rig, mark, "audit", first) == [], f"{first} waits for {other} on the new pane too: {rig.typed[mark:]}")
    mark = len(rig.typed)
    sign_off(rig, other)
    check(about(rig, mark, "audit", first) == again(first, "wait cleared"), f"then {first}, on a cleared one: {rig.typed[mark:]}")


def switch_while_held_low(rig: Rig) -> None:
    switches(rig, ("PGU-700", "PGU-701"), "held")


def switch_while_held_high(rig: Rig) -> None:
    switches(rig, ("PGU-703", "PGU-702"), "held")


def switch_while_waiting_low(rig: Rig) -> None:
    switches(rig, ("PGU-704", "PGU-705"), "waiting")


def switch_while_waiting_high(rig: Rig) -> None:
    switches(rig, ("PGU-707", "PGU-706"), "waiting")


def switch_with_nothing_else(rig: Rig) -> None:
    """With nothing else open, the released ticket is what the role takes next: it moves, on a pane that is fresh."""
    blockers(rig)
    review(rig, "PGU-710")
    held(rig, "PGU-710", RELEASED)
    review(rig, "PGU-711")
    sign_off(rig, "PGU-711")
    rig.in_a_turn("audit")
    mark = len(rig.typed)
    release(rig, "PGU-710", RELEASED)
    rig.passes()
    check(about(rig, mark, "audit", "PGU-710") == [] and len(queue(rig, "PGU-710")) == 1, f"queued: {queue(rig, 'PGU-710')}")
    switch(rig)
    rig.turn_ends("audit")
    settle(rig)
    check(about(rig, mark, "audit", "PGU-710") == again("PGU-710", RELEASED)[1:], f"one notice, no clear: {rig.typed[mark:]}")


def what_the_pane_holds(rig: Rig) -> None:
    """Which tickets a switch takes along: not one the role left and is still to get back, by a hand-off to that role."""
    def held_here() -> str:
        return rig.sql("SELECT string_agg(ticket_id, ' ' ORDER BY ticket_id) FROM ticket_board.role_current_tickets('audit') "
                       "WHERE begun AND open_here;")

    def queued(kind: str, role: str, dead: str = "NULL") -> str:
        """What the pane holds with such a notice of PGU-715 in the queue."""
        rig.sql("INSERT INTO ticket_board.ticket_notification_queue (ticket_id, target_role, kind, message, payload, dedupe_key, "
                f"dead_lettered_at) VALUES ('PGU-715', '{role}', '{kind}', 'probe', '{{}}', 'probe', {dead});")
        now = held_here()
        rig.sql("DELETE FROM ticket_board.ticket_notification_queue WHERE dedupe_key = 'probe';")
        return now

    blockers(rig)
    review(rig, "PGU-715")
    rig.do("PGU-715", "request_dependency", "audit", role="ops", reason="Which image?")
    settle(rig)
    check(held_here() == "PGU-715", f"it waits, and nothing came since: its conversation is the pane's: {held_here()}")
    check(queued("transition", "audit") == "PGU-715", "also with a hand-off of it in the queue")
    review(rig, "PGU-716")
    check(held_here() == "PGU-716", f"PGU-715 waits, and was left for PGU-716: {held_here()}")
    rig.do("PGU-715", "clear_awaiting_role", "audit")
    both = "PGU-715 PGU-716"
    check(queue(rig, "PGU-715") == [] and held_here() == both, f"it took PGU-715 up again by itself: {held_here()}")
    check(queued("transition", "audit") == "PGU-716", "to be handed over again, it waits")
    for what, now in (("an update", queued("ticket_update", "audit")), ("another role's", queued("transition", "audit-2")),
                      ("one given up on", queued("transition", "audit", "clock_timestamp()"))):
        check(now == both, f"{what} hands it nothing: {now}")


def told_as_before(rig: Rig, change: str, back: str) -> None:
    """`change` makes the board one whose released tickets are told of as before; after `back` the same rows clear."""
    blockers(rig)
    review(rig, "PGU-720")
    held(rig, "PGU-720", RELEASED)
    review(rig, "PGU-721")
    sign_off(rig, "PGU-721")
    kinds = []
    for statement in (change, back):
        rig.sql(f"SET session_replication_role = replica; {statement}", rig.admin)
        release(rig, "PGU-720", RELEASED)
        kinds.append([row[1] for row in queue(rig, "PGU-720")])
        rig.sql("DELETE FROM ticket_board.ticket_notification_queue WHERE ticket_id = 'PGU-720';")
        HOLDS[RELEASED][0](rig, "PGU-720")
        rig.sql("DELETE FROM ticket_board.ticket_notification_queue WHERE ticket_id = 'PGU-720';")
    check(kinds == [["ticket_update"], ["transition"]], f"an update, and a hand-off once it is back: {kinds}")


def pull_board(rig: Rig) -> None:
    """SYRD-1246: a pull board queues a hand-off too (so the listener restores the saved conversation), not a held update."""
    blockers(rig)
    review(rig, "PGU-720")
    held(rig, "PGU-720", RELEASED)
    review(rig, "PGU-721")
    sign_off(rig, "PGU-721")
    kinds = []
    for statement in (
        "UPDATE ticket_board.workflow_configuration SET document = jsonb_set(document, '{scheduling}', "
        "'{\"mode\": \"pull\"}') WHERE singleton;",
        "UPDATE ticket_board.workflow_configuration SET document = document - 'scheduling' WHERE singleton;",
    ):
        rig.sql(f"SET session_replication_role = replica; {statement}", rig.admin)
        release(rig, "PGU-720", RELEASED)
        kinds.append([row[1] for row in queue(rig, "PGU-720")])
        rig.sql("DELETE FROM ticket_board.ticket_notification_queue WHERE ticket_id = 'PGU-720';")
        HOLDS[RELEASED][0](rig, "PGU-720")
        rig.sql("DELETE FROM ticket_board.ticket_notification_queue WHERE ticket_id = 'PGU-720';")
    check(kinds == [["transition"], ["transition"]], f"a hand-off with or without a pull policy: {kinds}")


def one_conversation(rig: Rig) -> None:
    """A role that was ephemeral once, and now keeps one conversation: its old clears say nothing."""
    ephemeral = ("UPDATE ticket_board.workflow_roles SET definition = jsonb_set(definition, '{{ephemeral}}', '{}') "
                 "WHERE name = 'audit';")
    told_as_before(rig, ephemeral.format("false"), ephemeral.format("true"))


def upgraded_board(rig: Rig) -> None:
    """The base's board, upgraded while the ticket is held: its rows say what happened."""
    blockers(rig)
    review(rig, "PGU-800")
    held(rig, "PGU-800", RELEASED)
    review(rig, "PGU-801")
    sign_off(rig, "PGU-801")
    UPGRADE(rig)
    mark = len(rig.typed)
    release(rig, "PGU-800", RELEASED)
    settle(rig)
    check(about(rig, mark, "audit", "PGU-800") == again("PGU-800", RELEASED), f"after the upgrade: {rig.typed[mark:]}")


def reviewers() -> dict:
    return document(auditors=2)


CASES = {case.__name__: (case, workflow) for case, workflow in (
    (done_in_between_1, reviewers), (done_in_between_2, reviewers), (still_open_1, reviewers), (still_open_2, reviewers),
    (nothing_in_between, reviewers), (listener_restart, reviewers), (held_once_more, reviewers), (comment_joins, reviewers),
    (answered, reviewers), (news_only, reviewers), (implementer, lambda: document(ephemeral=("audit", "app"))),
    (switch_while_held_low, reviewers), (switch_while_held_high, reviewers), (switch_while_waiting_low, reviewers),
    (switch_while_waiting_high, reviewers), (switch_with_nothing_else, reviewers), (what_the_pane_holds, reviewers),
    (pull_board, reviewers), (one_conversation, reviewers), (upgraded_board, reviewers))}


def same_on_both() -> None:
    """A fresh board and an upgraded one run the same functions: each, by its text."""
    schema = (ROOT / "scripts/ticket_board/schema.sql").read_text()
    migration = (ROOT / "scripts/ticket_board/migrations/pgu1136_syrd1210_released_after_another_ticket.sql").read_text()
    # ticket_left_behind was updated in pgu1151 (SYRD-1246) and hand_over_after_hold in pgu1162 (SYRD-1257).
    functions = [f for f in re.findall(r"^CREATE OR REPLACE FUNCTION .*?^\$\$;", migration, re.S | re.M)
                 if not f.startswith("CREATE OR REPLACE FUNCTION ticket_board.ticket_left_behind(")]
    replaced = "CREATE OR REPLACE FUNCTION ticket_board.hand_over_after_hold("
    later = (ROOT / "scripts/ticket_board/migrations/pgu1162_syrd1257_restarted_while_held.sql").read_text()
    functions = [re.search(re.escape(replaced) + r".*?^\$\$;", later, re.S | re.M).group(0) if one.startswith(replaced) else one
                 for one in functions]
    assert len(functions) == 2 and all(schema.count(one) == 1 for one in functions), len(functions)


def main(names: list[str]) -> int:
    """Each case in a process of its own, on its own copy of a board as production builds it: a pass is mostly waiting."""
    same_on_both()
    names = names or list(CASES)
    with temporary_cluster(prefix="s1210", shutdown="immediate") as cluster, \
            tempfile.TemporaryDirectory(prefix="syrd1210.") as tmp:
        rig_board.build_board(cluster, "built")
        if "upgraded_board" in names:
            rig_board.build_board(cluster, "before", before=tree_at(BEFORE, Path(tmp)))
        for name in names:
            fixture.run(["createdb", "-h", str(cluster.socket_dir), "-p", str(cluster.port), "-U", "postgres", "-T",
                         "before" if name == "upgraded_board" else "built", name])
        at = ["--case", str(cluster.socket_dir), str(cluster.port), str(cluster.root)]
        with ThreadPoolExecutor(8) as pool:
            runs = list(pool.map(lambda name: subprocess.run([sys.executable, "-B", __file__, *at, name], text=True,
                                                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT), names))
    for name, run in zip(names, runs):
        print(run.stdout.strip().splitlines()[-1] if run.returncode == 0 else f"FAILED {name}\n{run.stdout[-6000:]}")
    failed = [name for name, run in zip(names, runs) if run.returncode]
    assert not failed, f"failed: {failed}"
    print(f"released_after_another_ticket_test: {len(names)} cases passed")
    return 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["--case"]:
        # The board is already built: this case's database is a copy of it.
        rig_board.build_board = lambda cluster, dbname, before=None: fixture.conninfo(cluster.socket_dir, cluster.port, dbname)
        UPGRADE = lambda rig: rig_board.migrate(rig.admin)  # noqa: E731
        rigs.CASES = {sys.argv[5]: CASES[sys.argv[5]]}
        raise SystemExit(rigs.run_case(sys.argv[5], *sys.argv[2:5]))
    raise SystemExit(fixture_processes.owned_main(lambda: main(sys.argv[1:])))  # SYRD-1270: nothing it starts outlives it
