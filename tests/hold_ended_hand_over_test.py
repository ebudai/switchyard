#!/usr/bin/env python3
"""SYRD-1150: a ticket held before its hand-off went out is handed over when the hold ends, once, on a cleared conversation.

The listener drops a queued hand-off once its ticket is held. The end of the hold then sent the owner a change notice: read
in whatever conversation it had, possibly in the middle of another review, and never followed by a hand-off.

On open_ticket_hold_test's rig: production-built boards, the real HTTP server, and one long-lived real listener with the
real pane gate and hook states; only tmux's answers and the typing are stood in for. Five of the cases also run
on a board that this ticket's base built, upgraded while the ticket is held.

* each way a hold can end, with the reviewer free, and with another review open;
* a ticket handed over before the hold: today's one change notice, or none, and no clear;
* two holds, a hand-off still queued from before the hold, one claimed but not typed, news of the ticket while it waited;
* the comment that follows a cleared wait joins the hand-off;
* a hand-off or a notice that is still in the composer, news the pane took late, a hand-off that was given up on;
* an implementer's queue, a persistent reviewer, the Director, and moves that tell of themselves.
"""

from __future__ import annotations

import io
import json
import re
import subprocess
import sys
import tarfile
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import fixture_processes  # noqa: E402
import open_ticket_hold_test as rigs  # noqa: E402
from open_ticket_hold_test import Rig, check, document, fixture, persistent, rig_board, temporary_cluster  # noqa: E402

#: Main's commit this ticket is cut from.
BEFORE = "69c1c43dde25b2caf51dd4a01885d62c58fbb5aa"
PERSON = "operator:someone"
#: The upgrade, for a case that has one: run between the hold and its end.
UPGRADE = None

#: Each way a hold ends: how it is set, how it ends, and what the hand-off says of it.
HOLDS = {
    "blocker cleared": (
        lambda rig, t: rig.do(t, "set_blockers", "director", blocked_by=["PGU-901"], blocked_reason="needs PGU-901"),
        lambda rig, t: rig.do(t, "set_blockers", "director", blocked_by=[], blocked_reason=""),
        ", released by director: its blockers were cleared"),
    "person's blocker released": (
        lambda rig, t: rig.do(t, "set_blockers", "director", blocked_by=[PERSON], blocked_reason="needs a person"),
        lambda rig, t: rig.do(t, "release_external_blocker", "director", ref=PERSON, reason="The key is in place."),
        f", released by director: external blocker released ({PERSON}): The key is in place."),
    "wait cleared": (
        lambda rig, t: rig.do(t, "await_role", "director", role="ops"),
        lambda rig, t: rig.do(t, "clear_awaiting_role", "director"),
        ", released by director: the wait on ops was cleared"),
    "manual control ended": (
        lambda rig, t: rig.do(t, "set_manually_controlled", "director", manually_controlled=True),
        lambda rig, t: rig.do(t, "set_manually_controlled", "director", manually_controlled=False),
        ", released by director: manual control ended"),
    "manual control ended by an edit": (
        lambda rig, t: rig.do(t, "set_manually_controlled", "director", manually_controlled=True),
        lambda rig, t: rig.sql("BEGIN; SET LOCAL ticket_board.caller_role = 'director'; SELECT ticket_board.director_edit("
                               f"'{t}', '{{\"manually_controlled\": false}}', 'Go on.'); COMMIT;", rig.service),
        ", released by director: manual control ended"),
    "blocking ticket done": (
        lambda rig, t: rig.do(t, "set_blockers", "director", blocked_by=["PGU-900"], blocked_reason="needs PGU-900"),
        lambda rig, t: rig.do("PGU-900", "force_move", "director", state="done", assignee="unassigned"),
        ""),
}


def upgraded(rig: Rig) -> None:
    if UPGRADE:
        UPGRADE(rig)


def moment_over(rig: Rig) -> None:
    """The moment a cleared wait's hand-off waits for a comment is over."""
    rig.sql("UPDATE ticket_board.ticket_notification_queue SET next_attempt_at = clock_timestamp() WHERE payload ? 'moment';")


def quiet(rig: Rig, count: int = 2, role: str = "audit") -> None:
    for _ in range(count):
        rig.passes()
        rig.turn_ends(role)


def texts(rig: Rig, mark: int, role: str) -> list[str]:
    """What was typed into `role`'s pane, less the prompt every turn of this rig that settles nothing gets."""
    return [m for r, m in rig.typed[mark:] if r == role and "is still yours and this turn ended" not in m]


def in_review(rig: Rig, ticket: str, *, manual: bool = False) -> None:
    """In Audit with `audit`; under manual control from the start, which is how that comes before a hand-off: it does not
    stop one already queued (SYRD-107)."""
    rig.seed(ticket, "audit", "audit")
    if manual:
        rig.sql(f"DELETE FROM ticket_board.ticket_notification_queue WHERE ticket_id = '{ticket}';")


def ends(rig: Rig, busy: bool, part: int) -> None:
    """Every second way, from `part`."""
    rig.in_a_turn("audit-2")
    for blocker in ("PGU-900", "PGU-901"):
        rig.seed(blocker, "analysis", "director")
    for number, (way, (hold, release, says)) in enumerate(HOLDS.items()):
        if number % 2 != part:
            continue
        first, held = f"PGU-{100 + 2 * number}", f"PGU-{101 + 2 * number}"
        if busy:
            rig.seed(first, "audit", "audit")
            rig.handed(first, "audit")
        in_review(rig, held, manual="manual" in way)
        hold(rig, held)
        quiet(rig)
        if number == part:
            upgraded(rig)
        mark = len(rig.typed)
        release(rig, held)
        moment_over(rig)
        quiet(rig, 3)
        if busy:
            check(texts(rig, mark, "audit") == [],
                  f"{way}: nothing about {held} reaches the reviewer while {first} is open: {rig.typed[mark:]}")
            check(rig.waiting(held, "audit") == [f"open_ticket: {first} is still open with audit"],
                  f"{way}: its hand-off waits, once: {rig.waiting(held, 'audit')}")
            mark = len(rig.typed)
            rig.do(first, "audit_sign_off", "audit", text="Audited.")
            rig.turn_ends("audit")
            quiet(rig, 3)
        got = [m for m in texts(rig, mark, "audit") if m.startswith((held, "/"))]
        check(got == ["/clear", f"{held} -- {held} entered Audit{says}"], f"{way}: one hand-off, after one clear: {got}")
        rig.do(held, "audit_sign_off", "audit", text="Audited.")
        rig.turn_ends("audit")


def ends_free_1(rig: Rig) -> None:
    ends(rig, False, 0)


def ends_free_2(rig: Rig) -> None:
    ends(rig, False, 1)


def ends_while_reviewing_1(rig: Rig) -> None:
    ends(rig, True, 0)


def ends_while_reviewing_2(rig: Rig) -> None:
    ends(rig, True, 1)


def already_handed(rig: Rig) -> None:
    """The reviewer had the ticket before the hold: told as before, once, and its conversation is kept."""
    rig.in_a_turn("audit-2")
    rig.seed("PGU-901", "analysis", "director")
    changed = "(in audit, that you own) was changed by director: {} -- re-read it before continuing."
    says = {"blocker cleared": [changed.format("blockers")],
            "person's blocker released": [changed.format(f"external blocker released ({PERSON}): The key is in place.")],
            "wait cleared": [changed.format("the wait on ops was cleared")],
            "manual control ended": [], "manual control ended by an edit": []}
    for number, (way, expected) in enumerate(says.items()):
        hold, release, _said = HOLDS[way]
        ticket = f"PGU-{150 + number}"
        rig.seed(ticket, "audit", "audit")
        rig.handed(ticket, "audit")
        hold(rig, ticket)
        quiet(rig)
        if number == 0:
            upgraded(rig)
        mark = len(rig.typed)
        release(rig, ticket)
        rig.sql("UPDATE ticket_board.ticket_notification_queue SET next_attempt_at = clock_timestamp();")
        rig.passes()
        rig.turn_ends("audit")
        got = texts(rig, mark, "audit")
        check(got == [f"{ticket} -- {ticket} {m}" for m in expected], f"{way}, handed over before: {got}")
        quiet(rig)
        check("/clear" not in texts(rig, mark, "audit") and rig.waiting(ticket, "audit") == [],
              f"{way}: no clear, and no hand-off to come: {rig.typed[mark:]}")
        rig.do(ticket, "audit_sign_off", "audit", text="Audited.")
        rig.turn_ends("audit")


def one_of_two(rig: Rig) -> None:
    """A hold that ends while another stands hands nothing over; the last one to end does."""
    rig.in_a_turn("audit-2")
    in_review(rig, "PGU-170")
    rig.do("PGU-170", "set_blockers", "director", blocked_by=[PERSON, "operator:other"], blocked_reason="two people")
    quiet(rig)
    upgraded(rig)
    mark = len(rig.typed)
    rig.do("PGU-170", "release_external_blocker", "director", ref=PERSON, reason="One.")
    quiet(rig)
    check([m.split(": ", 1)[1] for m in texts(rig, mark, "audit")] ==
          [f"external blocker released ({PERSON}): One. -- re-read it before continuing."],
          f"still blocked by the other: told of the change, as before: {rig.typed[mark:]}")
    # Replaced, not cleared: nothing ended, though every blocker was deleted on the way.
    rig.do("PGU-170", "set_blockers", "director", blocked_by=["operator:other", "operator:third"], blocked_reason="two")
    quiet(rig)
    check(rig.waiting("PGU-170", "audit") == [] and "/clear" not in texts(rig, mark, "audit"),
          f"blockers replaced by others: no hand-off: {rig.typed[mark:]}")
    for person in ("operator:other", "operator:third"):
        mark = len(rig.typed)
        rig.do("PGU-170", "release_external_blocker", "director", ref=person, reason="Two.")
    rig.passes(2)
    check(texts(rig, mark, "audit") == ["/clear", "PGU-170 -- PGU-170 entered Audit, released by director: external blocker "
                                                  "released (operator:third): Two."], f"{rig.typed[mark:]}")
    rig.turn_ends("audit")
    # Its blocker released under manual control: still held, so told of the change; the end of that hands it over.
    in_review(rig, "PGU-171", manual=True)
    rig.do("PGU-171", "set_blockers", "director", blocked_by=[PERSON], blocked_reason="one")
    rig.do("PGU-171", "set_manually_controlled", "director", manually_controlled=True)
    quiet(rig)
    rig.do("PGU-171", "release_external_blocker", "director", ref=PERSON, reason="One.")
    [[_number, kind, text]] = queue(rig, "PGU-171")
    check(kind == "ticket_update" and "One." in text, f"under manual control: {queue(rig, 'PGU-171')}")
    quiet(rig)
    rig.do("PGU-171", "set_manually_controlled", "director", manually_controlled=False)
    check([row[1:] for row in queue(rig, "PGU-171")] == [
        ["transition", "PGU-171 -- PGU-171 entered Audit, released by director: manual control ended"]],
        f"what it was told under manual control handed nothing over: {queue(rig, 'PGU-171')}")
    rig.do("PGU-171", "force_move", "director", state="done", assignee="unassigned")
    rig.sql("DELETE FROM ticket_board.ticket_notification_queue WHERE ticket_id = 'PGU-171';")
    # Held again before the hand-off is read, in the same assignment: the ticket is handed over now, so only news.
    rig.do("PGU-170", "set_blockers", "director", blocked_by=[PERSON], blocked_reason="again")
    quiet(rig)
    mark = len(rig.typed)
    rig.do("PGU-170", "release_external_blocker", "director", ref=PERSON, reason="Three.")
    quiet(rig)
    check("/clear" not in texts(rig, mark, "audit") and len([m for m in texts(rig, mark, "audit") if "Three." in m]) == 1,
          f"after its hand-off, a hold's end is news: {rig.typed[mark:]}")


def news_first(rig: Rig) -> None:
    """News of a ticket that waits its turn, or is held, hands nothing over: the hold's end still does."""
    rig.in_a_turn("audit-2")
    rig.seed("PGU-180", "audit", "audit")
    rig.handed("PGU-180", "audit")
    in_review(rig, "PGU-181")
    rig.passes()
    rig.do("PGU-181", "add_comment", "director", text="Look at the second file first.")
    quiet(rig)
    check(any("PGU-181" in m for m in texts(rig, 0, "audit")), f"the comment is passed on: {rig.typed}")
    for hold, release, said in (HOLDS["person's blocker released"], HOLDS["wait cleared"]):
        hold(rig, "PGU-181")
        quiet(rig)
        rig.do("PGU-181", "add_comment", "director", text="More on the second file.")
        quiet(rig)
        mark = len(rig.typed)
        release(rig, "PGU-181")
        moment_over(rig)
        quiet(rig)
        check(not any("PGU-181" in m for m in texts(rig, mark, "audit"))
              and rig.waiting("PGU-181", "audit") == ["open_ticket: PGU-180 is still open with audit"],
              f"it waits for PGU-180: {rig.typed[mark:]} {rig.waiting('PGU-181', 'audit')}")
    rig.do("PGU-180", "audit_sign_off", "audit", text="Audited.")
    rig.turn_ends("audit")
    rig.passes(2)
    check(texts(rig, mark, "audit")[-2:] == ["/clear", f"PGU-181 -- PGU-181 entered Audit{said}"], f"{rig.typed[mark:]}")


def queue(rig: Rig, ticket: str, role: str = "audit") -> list[list]:
    return json.loads(rig.sql("SELECT coalesce(json_agg(json_build_array(id, kind, message) ORDER BY id), '[]')::text FROM "
                              f"ticket_board.ticket_notification_queue WHERE ticket_id = '{ticket}' AND target_role = '{role}';"))


def still_queued(rig: Rig) -> None:
    """A hold so short that the listener never saw it: the one hand-off is kept, in its place, and says why too."""
    rig.in_a_turn("audit-2")
    hold, release, said = HOLDS["person's blocker released"]
    in_review(rig, "PGU-190")
    [[number, _kind, text]] = queue(rig, "PGU-190")
    hold(rig, "PGU-190")
    release(rig, "PGU-190")
    check(queue(rig, "PGU-190") == [[number, "transition", text + said]], f"one notice, the same row: {queue(rig, 'PGU-190')}")
    # The same with a blocking ticket that is done: it sent a hand-off beside the one still queued.
    in_review(rig, "PGU-192")
    [[number, _kind, text]] = queue(rig, "PGU-192")
    rig.seed("PGU-900", "analysis", "director")
    HOLDS["blocking ticket done"][0](rig, "PGU-192")
    HOLDS["blocking ticket done"][1](rig, "PGU-192")
    check(queue(rig, "PGU-192") == [[number, "transition", text]], f"one notice, the first: {queue(rig, 'PGU-192')}")
    for ticket in ("PGU-190", "PGU-192"):
        rig.do(ticket, "force_move", "director", state="done", assignee="unassigned")
        rig.sql(f"DELETE FROM ticket_board.ticket_notification_queue WHERE ticket_id = '{ticket}';")
    # Claimed by the listener and not typed yet: what it took is not sent as well.
    in_review(rig, "PGU-191")
    done: list[int] = []

    def recheck_delay(_seconds: float) -> None:
        if not done and rig.sql("SELECT count(*) FROM ticket_board.ticket_notification_queue WHERE ticket_id = 'PGU-191' "
                                "AND claimed_at IS NOT NULL;") == "1":
            done.append(1)
            hold(rig, "PGU-191")
            release(rig, "PGU-191")

    rig.listener.pre_send_recheck_delay_seconds, rig.listener.sleeper = 1, recheck_delay
    mark = len(rig.typed)
    rig.passes(3)
    got = [m for m in texts(rig, mark, "audit") if m.startswith(("PGU-191", "/"))]
    check(done and got == ["/clear", f"PGU-191 -- PGU-191 entered Audit{said}"],
          f"one hand-off, one clear, with the reason: {got}")


def comment_joins(rig: Rig) -> None:
    """Director and roles clear a wait and then say why (SYRD-797): the hand-off waits a moment, and takes that with it."""
    rig.in_a_turn("audit-2")
    in_review(rig, "PGU-195")
    HOLDS["wait cleared"][0](rig, "PGU-195")
    quiet(rig)
    mark = len(rig.typed)
    rig.do("PGU-195", "clear_awaiting_role", "director")
    due = ("SELECT extract(epoch FROM next_attempt_at - clock_timestamp()) FROM ticket_board.ticket_notification_queue "
           "WHERE ticket_id = 'PGU-195' AND kind = 'transition';")
    check(25 < float(rig.sql(due)) <= 30, f"half a minute for the comment: {rig.sql(due)}")
    # Asked and cleared once more within it: the same hand-off, said once, and half a minute again.
    [[number, _kind, text]] = queue(rig, "PGU-195")
    rig.sql("UPDATE ticket_board.ticket_notification_queue SET next_attempt_at = clock_timestamp() + interval '5 seconds' "
            "WHERE ticket_id = 'PGU-195';")
    HOLDS["wait cleared"][0](rig, "PGU-195")
    rig.do("PGU-195", "clear_awaiting_role", "director")
    check([row for row in queue(rig, "PGU-195") if row[1] != "awaiting_role"] == [[number, "transition", text]]
          and 25 < float(rig.sql(due)) <= 30, f"cleared twice: {queue(rig, 'PGU-195')} due in {rig.sql(due)}")
    rig.passes(elapsed=False)
    check(texts(rig, mark, "audit") == [], f"{rig.typed[mark:]}")
    rig.do("PGU-195", "add_comment", "director", text="Use the second image.")
    rig.passes(elapsed=False)
    got = texts(rig, mark, "audit")
    check(len(got) == 2 and got[0] == "/clear"
          and got[1].startswith("PGU-195 -- PGU-195 entered Audit, released by director: the wait on ops was cleared; new comment at ")
          and got[1].endswith(" by director"), f"one hand-off with both, at once: {got}")
    # Blocked within the moment: the owner is told of that as ever, and the hand-off is dropped; the release sends another.
    rig.do("PGU-195", "audit_sign_off", "audit", text="Audited.")
    rig.turn_ends("audit")
    in_review(rig, "PGU-197")
    HOLDS["wait cleared"][0](rig, "PGU-197")
    quiet(rig)
    rig.do("PGU-197", "clear_awaiting_role", "director")
    mark = len(rig.typed)
    HOLDS["person's blocker released"][0](rig, "PGU-197")
    check([row[1] for row in queue(rig, "PGU-197")] == ["transition", "ticket_update"], f"{queue(rig, 'PGU-197')}")
    moment_over(rig)
    quiet(rig)
    check([m.split("changed by ")[-1] for m in texts(rig, mark, "audit")] ==
          ["director: blockers -- re-read it before continuing."], f"{rig.typed[mark:]}")
    mark = len(rig.typed)
    HOLDS["person's blocker released"][1](rig, "PGU-197")
    rig.passes(2)
    check(texts(rig, mark, "audit") == ["/clear", "PGU-197 -- PGU-197 entered Audit" + HOLDS["person's blocker released"][2]],
          f"{rig.typed[mark:]}")
    # The awaited role ends the wait by another write than a clear, which tells nobody: the ticket is handed over too.
    rig.do("PGU-197", "audit_sign_off", "audit", text="Audited.")
    rig.turn_ends("audit")
    in_review(rig, "PGU-196")
    rig.do("PGU-196", "await_role", "main", role="director")
    quiet(rig)
    mark = len(rig.typed)
    rig.sql("BEGIN; SET LOCAL ticket_board.caller_role = 'director'; SELECT ticket_board.touch_ticket('PGU-196'); COMMIT;",
            rig.admin)
    moment_over(rig)
    rig.passes(2)
    check(texts(rig, mark, "audit") == ["/clear", "PGU-196 -- PGU-196 entered Audit, released by director: the wait on "
                                                  "director was cleared"], f"{rig.typed[mark:]}")


def implementers(rig: Rig) -> None:
    """An implementer's ticket is handed over when it is its turn, and only then; a persistent role gets a hand-off too."""
    rig.seed("PGU-600", "in_progress", "main")
    rig.handed("PGU-600", "main")
    rig.seed("PGU-601", "in_progress", "main")
    hold, release, said = HOLDS["person's blocker released"]
    hold(rig, "PGU-601")
    quiet(rig, role="main")
    mark = len(rig.typed)
    release(rig, "PGU-601")
    check(queue(rig, "PGU-601", "main") == [], f"nothing is queued for it: {queue(rig, 'PGU-601', 'main')}")
    quiet(rig, role="main")
    check(not any("PGU-601" in m for m in texts(rig, mark, "main")) and rig.waiting("PGU-601", "main") == [],
          f"behind PGU-600 it is not main's to do yet: {rig.typed[mark:]}")
    rig.do("PGU-600", "force_move", "director", state="done", assignee="unassigned")
    rig.turn_ends("main")
    quiet(rig, role="main")
    got = [m for m in texts(rig, mark, "main") if m.startswith(("PGU-601", "/"))]
    check(got == ["/clear", "PGU-601 -- PGU-601 entered Implementation: it was waiting in your queue and is now your active "
                            "ticket"], f"its turn: {got}")
    # The only ticket of an implementer that keeps one conversation.
    rig.seed("PGU-610", "in_progress", "ops")
    hold(rig, "PGU-610")
    quiet(rig, role="ops")
    mark = len(rig.typed)
    release(rig, "PGU-610")
    rig.passes(2)
    got = texts(rig, mark, "ops")
    check(len(got) == 1 and got[0].startswith("PGU-610 -- PGU-610 entered ") and got[0].endswith(said), f"{got}")


def not_a_hand_over(rig: Rig) -> None:
    """The Director is told of changes as before; a ticket that moves on, or whose owner ended the hold, says nothing more."""
    rig.in_a_turn("audit-2")
    rows = "SELECT count(*) FROM ticket_board.ticket_notification_queue WHERE dedupe_key LIKE 'transition:hold_ended:%{}%';"
    # An approval given under manual control moves the ticket on when that ends.
    in_review(rig, "PGU-700", manual=True)
    rig.do("PGU-700", "set_manually_controlled", "director", manually_controlled=True)
    rig.do("PGU-700", "audit_sign_off", "audit", text="Audited.")
    rig.do("PGU-700", "set_manually_controlled", "director", manually_controlled=False)
    check(rig.where("PGU-700")[0] != "audit" and rig.sql(rows.format("PGU-700")) == "0", f"moved on: {rig.where('PGU-700')}")
    # The owner clears the wait itself.
    in_review(rig, "PGU-701")
    HOLDS["wait cleared"][0](rig, "PGU-701")
    quiet(rig)
    rig.do("PGU-701", "clear_awaiting_role", "audit")
    check(rig.sql(rows.format("PGU-701")) == "0" and queue(rig, "PGU-701") == [], f"{queue(rig, 'PGU-701')}")
    # A write that is to tell nobody ends the wait on the Director, who makes it.
    in_review(rig, "PGU-702")
    rig.do("PGU-702", "await_role", "main", role="director")
    quiet(rig)
    rig.sql("BEGIN; SET LOCAL ticket_board.caller_role = 'director'; SELECT ticket_board.force_move('PGU-702', 'audit', "
            "'audit', true); COMMIT;", rig.service)
    check(rig.sql("SELECT awaiting_role FROM ticket_board.ticket_notification_state WHERE ticket_id = 'PGU-702';") == ""
          and queue(rig, "PGU-702") == [], f"it tells nobody: {queue(rig, 'PGU-702')}")
    # Moves that end a hold tell of themselves alone.
    in_review(rig, "PGU-704")
    HOLDS["wait cleared"][0](rig, "PGU-704")
    rig.do("PGU-704", "force_move", "director", state="inspection", assignee="inspector")
    rig.seed("PGU-705", "inspection", "inspector")
    rig.do("PGU-705", "set_manually_controlled", "director", manually_controlled=True)
    rig.do("PGU-705", "inspector_sign_off", "inspector", text="Approved.")
    rig.do("PGU-705", "set_manually_controlled", "director", manually_controlled=False)
    for ticket, stage, role in (("PGU-704", "Inspection", "inspector"), ("PGU-705", "Audit", rig.where("PGU-705")[1])):
        check([m for _n, kind, m in queue(rig, ticket, role) if kind == "transition"] == [f"{ticket} -- {ticket} entered {stage}"],
              f"the move's own hand-off: {queue(rig, ticket, role)}")
    # The Director's own ticket, freed by somebody else.
    rig.seed("PGU-703", "analysis", "director")
    rig.do("PGU-703", "set_blockers", "director", blocked_by=[PERSON], blocked_reason="needs a person")
    rig.sql("DELETE FROM ticket_board.ticket_notification_queue WHERE ticket_id = 'PGU-703';")
    rig.sql("BEGIN; SET LOCAL ticket_board.caller_role = 'ops'; DELETE FROM ticket_board.ticket_blockers WHERE ticket_id = "
            "'PGU-703'; COMMIT;", rig.admin)
    check(queue(rig, "PGU-703", "director") == [], f"not handed over: {queue(rig, 'PGU-703', 'director')}")


class Pane:
    """Audit's pane when a send does not go through at once: the text stays in the composer (`stuck`), or leaves it with
    no turn started yet (`slow`). The rig's own tmux answers and hook states otherwise."""

    def __init__(self, rig: Rig):
        self.rig, self.mode, self.composer = rig, "", ""
        target, tmux, taken = rig.targets["audit"], rig.tmux, rig.listener.sender

        def answers(argv, **kwargs):
            answer = tmux(argv, **kwargs)
            if self.composer and target in " ".join(argv):
                if argv[:2] == ["tmux", "capture-pane"]:
                    answer.stdout = answer.stdout.replace("❯\xa0", "❯\xa0" + self.composer)
                elif "cursor_x" in argv[-1]:
                    answer.stdout = f"{2 + len(self.composer)} 4 20\n"
            return answer

        def types(at: str, message: str) -> dict:
            if at != target or not self.mode or message.startswith("/"):
                return taken(at, message)
            rig.typed.append(("audit", message))
            self.composer = message if self.mode == "stuck" else ""
            return {}

        rig.gate.client_activity_runner = rig.gate.cursor_position_runner = rig.gate.capture_pane_runner = answers
        rig.listener.sender, rig.listener.submission_confirm_seconds = types, 0
        rig.listener.submission_witness = lambda at, _since: at != target or not self.mode

    def takes_it(self) -> None:
        """The text is submitted after all, and its turn starts."""
        self.mode, self.composer = "", ""
        self.rig.in_a_turn("audit")
        self.rig.listener.dispatch.undrawn.clear()


def proof(rig: Rig, ticket: str, kind: str) -> str:
    return rig.sql(f"SELECT state FROM ticket_board.notification_proofs WHERE ticket_id = '{ticket}' AND kind = '{kind}' "
                   "ORDER BY notification_id DESC LIMIT 1;")


def sends(rig: Rig, ticket: str) -> list[list]:
    """Each record of a change notice sent to Audit: its event, and whether that record says it was only news."""
    return json.loads(rig.sql("SELECT coalesce(json_agg(json_build_array(event, coalesce(detail->>'only_news', '')) ORDER BY id), "
                              f"'[]')::text FROM ticket_board.notification_trace WHERE ticket_id = '{ticket}' AND target_role = "
                              "'audit' AND kind = 'ticket_update' AND event LIKE 'send%';"))


def hand_off_unsubmitted(rig: Rig) -> None:
    """A hand-off typed into the pane and not submitted yet is the hand-off: the end of a short hold sends no second one,
    and tells the owner why in the change notice."""
    rig.in_a_turn("audit-2")
    pane = Pane(rig)
    hold, release, _said = HOLDS["person's blocker released"]
    in_review(rig, "PGU-400")
    pane.mode = "stuck"
    rig.passes()
    check(proof(rig, "PGU-400", "transition") == "unsubmitted", f"in the composer: {rig.typed} {queue(rig, 'PGU-400')}")
    before = queue(rig, "PGU-400")
    hold(rig, "PGU-400")
    release(rig, "PGU-400")
    after = queue(rig, "PGU-400")
    check(after[:1] == before and [row[1] for row in after[1:]] == ["ticket_update"] and "The key is in place." in after[1][2],
          f"left alone, and the reason beside it: {after}")
    mark = len(rig.typed)
    pane.takes_it()
    quiet(rig, 3)
    got = texts(rig, mark, "audit")
    check(len(got) == 1 and "changed by director" in got[0] and "The key is in place." in got[0], f"one update, no clear: {got}")


def notice_unsubmitted(rig: Rig) -> None:
    """A change notice that is in the composer cannot be taken back, so it stays, and it alone gives the reason: the
    hand-off says only that the blockers were cleared."""
    rig.in_a_turn("audit-2")
    pane = Pane(rig)
    hold, release, _said = HOLDS["person's blocker released"]
    in_review(rig, "PGU-410")
    hold(rig, "PGU-410")
    pane.mode = "stuck"
    rig.passes()
    check(proof(rig, "PGU-410", "ticket_update") == "unsubmitted" and [row[1] for row in queue(rig, "PGU-410")] == ["ticket_update"],
          f"the news of the blocker is in the composer: {queue(rig, 'PGU-410')}")
    release(rig, "PGU-410")
    both = queue(rig, "PGU-410")
    check([row[1] for row in both] == ["ticket_update", "transition"] and "The key is in place." in both[0][2]
          and both[1][2] == "PGU-410 -- PGU-410 entered Audit, released by director: its blockers were cleared",
          f"both, the reason in the kept notice: {both}")


def news_sent_late(rig: Rig) -> None:
    """News is still news when the pane took it late: with no turn seen at first, or left in the composer. Either way a
    second record of the same send follows, which does not say so itself. Held by a wait, as a blocker leaves its own mark."""
    rig.in_a_turn("audit-2")
    pane = Pane(rig)
    hold, release, said = HOLDS["wait cleared"]
    for number, (mode, state, records) in enumerate((
            ("slow", "receipt_pending", [["send_unconfirmed", "true"], ["send", ""]]),
            ("stuck", "unsubmitted", [["send_unsubmitted", "true"], ["send", ""]]),
            ("slow", "receipt_pending", [["send_unconfirmed", "true"]]))):
        ticket = f"PGU-42{number}"
        in_review(rig, ticket)
        hold(rig, ticket)
        quiet(rig)
        rig.do(ticket, "add_comment", "director", text="Look at the second file first.")
        pane.mode = mode
        rig.passes()
        check(proof(rig, ticket, "ticket_update") == state, f"{mode}: {proof(rig, ticket, 'ticket_update')} {sends(rig, ticket)}")
        if len(records) > 1:
            pane.takes_it()
            rig.passes()
        check(sends(rig, ticket) == records, f"{mode}: {sends(rig, ticket)}")
        pane.mode = ""
        rig.turn_ends("audit")
        mark = len(rig.typed)
        release(rig, ticket)
        moment_over(rig)
        rig.passes(2)
        got = texts(rig, mark, "audit")
        check(got == ["/clear", f"{ticket} -- {ticket} entered Audit{said}"], f"{mode}, then freed: handed over: {got}")
        rig.do(ticket, "audit_sign_off", "audit", text="Audited.")
        rig.turn_ends("audit")


def hand_off_dead(rig: Rig) -> None:
    """A hand-off the listener gave up on, the pane being gone, does not stand in for the new one."""
    rig.in_a_turn("audit-2")
    hold, release, said = HOLDS["person's blocker released"]
    in_review(rig, "PGU-430")
    rig.listener.target_exists = lambda target: target != rig.targets["audit"]
    rig.passes()
    check(rig.sql("SELECT string_agg(kind, ',') FROM ticket_board.ticket_notification_queue WHERE ticket_id = 'PGU-430' AND "
                  "target_role = 'audit' AND dead_lettered_at IS NOT NULL;") == "transition", f"given up on: {queue(rig, 'PGU-430')}")
    rig.listener.target_exists = lambda _target: True
    hold(rig, "PGU-430")
    release(rig, "PGU-430")
    mark = len(rig.typed)
    rig.passes(2)
    got = texts(rig, mark, "audit")
    check(got == ["/clear", f"PGU-430 -- PGU-430 entered Audit{said}"], f"one hand-off, after one clear: {got}")


def persistent_reviewer(rig: Rig) -> None:
    in_review(rig, "PGU-800")
    hold, release, said = HOLDS["person's blocker released"]
    hold(rig, "PGU-800")
    quiet(rig)
    upgraded(rig)
    mark = len(rig.typed)
    release(rig, "PGU-800")
    rig.passes(2)
    check(texts(rig, mark, "audit") == [f"PGU-800 -- PGU-800 entered Audit{said}"], f"{rig.typed[mark:]}")


CASES = {case.__name__: (case, workflow) for case, workflow in (
    (ends_free_1, lambda: document(auditors=2)), (ends_free_2, lambda: document(auditors=2)),
    (ends_while_reviewing_1, lambda: document(auditors=2)), (ends_while_reviewing_2, lambda: document(auditors=2)),
    (already_handed, lambda: document(auditors=2)), (one_of_two, lambda: document(auditors=2)),
    (news_first, lambda: document(auditors=2)), (still_queued, lambda: document(auditors=2)),
    (comment_joins, lambda: document(auditors=2)), (not_a_hand_over, lambda: document(auditors=2)),
    (hand_off_unsubmitted, lambda: document(auditors=2)), (notice_unsubmitted, lambda: document(auditors=2)),
    (news_sent_late, lambda: document(auditors=2)), (hand_off_dead, lambda: document(auditors=2)),
    (implementers, lambda: document(ephemeral=("audit", "main"))), (persistent_reviewer, persistent))}
#: The cases that also run on a board the base built, upgraded between the hold and its end.
UPGRADED = ("ends_free_1", "ends_free_2", "ends_while_reviewing_1", "ends_while_reviewing_2", "already_handed", "one_of_two", "persistent_reviewer")


def tree_at(commit: str, into: Path) -> Path:
    archive = subprocess.run(["git", "-C", str(ROOT), "archive", commit, "scripts", "config", "examples", "tests"],
                             check=True, capture_output=True).stdout
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(into, filter="data")
    return into


def same_on_both() -> None:
    """A fresh board and an upgraded one run the same functions and triggers: each statement, by its text."""
    schema = (ROOT / "scripts/ticket_board/schema.sql").read_text()
    migration = (ROOT / "scripts/ticket_board/migrations/pgu1120_syrd1150_hand_over_after_hold.sql").read_text()
    statements = [*re.findall(r"^CREATE OR REPLACE FUNCTION .*?^\$\$;", migration, re.S | re.M),
                  *re.findall(r"^CREATE CONSTRAINT TRIGGER .*?;$", migration, re.S | re.M)]
    # Replaced since (SYRD-1210, SYRD-1257, SYRD-1300): the latest migration's is the one both run.
    for name, migrated in (("hand_over_after_hold", "pgu1162_syrd1257_restarted_while_held"),
                           ("note_hold_ended", "pgu1170_syrd1300_restarted_notices")):
        replaced = f"CREATE OR REPLACE FUNCTION ticket_board.{name}("
        later = (ROOT / f"scripts/ticket_board/migrations/{migrated}.sql").read_text()
        statements = [re.search(re.escape(replaced) + r".*?^\$\$;", later, re.S | re.M).group(0)
                      if one.startswith(replaced) else one for one in statements]
    assert len(statements) == 10 and all(schema.count(one) == 1 for one in statements), len(statements)


def main(names: list[str]) -> int:
    same_on_both()
    names = names or [*CASES, *(f"upgraded:{name}" for name in UPGRADED)]
    with temporary_cluster(prefix="s1150", shutdown="immediate") as cluster, \
            tempfile.TemporaryDirectory(prefix="syrd1150.") as tmp:
        rig_board.build_board(cluster, "built")
        if any(":" in name for name in names):
            rig_board.build_board(cluster, "before", before=tree_at(BEFORE, Path(tmp)))
        for name in names:
            fixture.run(["createdb", "-h", str(cluster.socket_dir), "-p", str(cluster.port), "-U", "postgres", "-T",
                         "before" if ":" in name else "built", name.replace(":", "_")])
        at = ["--case", str(cluster.socket_dir), str(cluster.port), str(cluster.root)]
        with ThreadPoolExecutor(12) as pool:
            runs = list(pool.map(lambda name: subprocess.run([sys.executable, "-B", __file__, *at, name], text=True,
                                                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT), names))
    for name, run in zip(names, runs):
        print(run.stdout.strip().splitlines()[-1] if run.returncode == 0 else f"FAILED {name}\n{run.stdout[-6000:]}")
    failed = [name for name, run in zip(names, runs) if run.returncode]
    assert not failed, f"failed: {failed}"
    print(f"hold_ended_hand_over_test: {len(names)} cases passed")
    return 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["--case"]:
        rig_board.build_board = lambda cluster, dbname, before=None: fixture.conninfo(cluster.socket_dir, cluster.port, dbname)
        case = sys.argv[5]
        if ":" in case:
            UPGRADE = lambda rig: rig_board.migrate(rig.admin)  # noqa: E731
        rigs.CASES = {case: CASES[case.split(":")[-1]]}
        real = rigs.Rig
        rigs.Rig = lambda cluster, name, cfg, tmp: real(cluster, name.replace(":", "_"), cfg, tmp)
        raise SystemExit(rigs.run_case(case, *sys.argv[2:5]))
    raise SystemExit(fixture_processes.owned_main(lambda: main(sys.argv[1:])))  # SYRD-1270: nothing it starts outlives it
