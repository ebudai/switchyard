#!/usr/bin/env python3
"""SYRD-1300: on a pull board, a restarted provider gets a notice in its ticket's own conversation, and a held ticket waits.

Two defects, both after a provider restart:

* a reviewer whose ticket was not held never got a comment on it: the notice was held (`ticket_context_hold`), and
  outside implementation nothing restores a conversation without a hand-off;
* an implementer whose ticket was held was restored during the hold and told "Continue <ticket>".

On SYRD-1246's rig (a real pull workflow, the real HTTP server and listener, real hook states and pane gate):

* a reviewer's comment brings one `/resume`, one restored note and the comment; where it cannot be restored it is parked
  and the Director is told once;
* a held reviewer's comment still waits for the release, which hands the ticket over (SYRD-1257);
* an implementer is restored once, after its hold ends, each way a hold can end; a comment during the hold restores it
  at once, with a note that does not say to go on, and the end of the hold is then told once;
* a wait that has been answered does not hold its owner back: it is restored, told to act on the answer or clear the
  wait;
* a pane that did not restart, one in another ticket's conversation, a process not yet registered and a ticket that is not
  the role's: as before;
* an upgraded board built from this ticket's base commit.
"""

from __future__ import annotations

import dataclasses
import re
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import psycopg

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

# Imported first: it takes the pane's own board and tmux variables out of the environment.
import fixture_processes  # noqa: E402
import pull_released_after_another_ticket_test as pull  # noqa: E402
import open_ticket_hold_test as rigs  # noqa: E402
from hold_ended_hand_over_test import HOLDS, queue, texts, tree_at  # noqa: E402
from scripts.ticket_board import session_context  # noqa: E402
from open_ticket_hold_test import Rig, check, fixture, rig_board, temporary_cluster  # noqa: E402
from pull_released_after_another_ticket_test import (  # noqa: E402
    RELEASED, attach_sessions, blockers, held, pull_workflow, release, review, settle)
from pull_restarted_while_held_test import due, restart, restores  # noqa: E402

#: Main's commit this ticket is cut from.
BEFORE = "d2b41aba2016314c7cd492cd1f2af985f24924c1"
MIGRATION = "scripts/ticket_board/migrations/pgu1170_syrd1300_restarted_notices.sql"
#: The upgrade, for the case that has one.
UPGRADE = None


def about(rig: Rig, mark: int, role: str, ticket: str) -> list[str]:
    """What the role's pane was typed about `ticket`, and every command."""
    return [m for m in texts(rig, mark, role) if m.startswith("/") or ticket in m]


def waiting(rig: Rig, ticket: str, role: str = "audit") -> list[str]:
    return [row[1] for row in queue(rig, ticket, role)]


def comment(rig: Rig, ticket: str, who: str = "director", text: str = "One more thing.") -> None:
    rig.do(ticket, "add_comment", who, text=text)


def implement(rig: Rig, ticket: str) -> str:
    mark = len(rig.typed)
    rig.seed(ticket, "in_progress", "app")
    settle(rig)
    check("/clear" in texts(rig, mark, "app"), f"{ticket} handed over: {rig.typed[mark:]}")
    sid = rig.sql(f"SELECT coalesce(session_id, '') FROM ticket_board.ticket_role_contexts "
                  f"WHERE ticket_id = '{ticket}' AND role = 'app';")
    check(bool(sid), f"{ticket} bound to a session: {sid!r}")
    return sid


def check_restored(rig: Rig, got: list[str], ticket: str, sid: str, *, note: str, then: list[str]) -> None:
    """One resume, one restored note ending as `note` says, and then each of `then`."""
    check(len(got) == 2 + len(then), f"{ticket}: resume, note and {len(then)} more: {got}")
    check(got[0] == f"/resume {sid}", f"{ticket}: {got}")
    check(got[1].startswith(f"Board: your saved conversation {sid} for {ticket} is restored after its provider restarted"),
          f"{ticket}: {got[1]}")
    said = {"go on": f"(where its last turn ended). Continue {ticket}.",
            "held": f" {ticket} is on hold: do not go on with its work while the hold stands. The board tells you when it "
                    "ends.",
            "answered": f" ops has answered {ticket}'s wait: read its comments, then act or clear-awaiting-role."}[note]
    check(got[1].endswith(said) and ("Continue" in got[1]) == (note == "go on"),
          f"{ticket}: the note ends {said!r}: {got[1]}")
    for message, part in zip(got[2:], then):
        check(part in message, f"{ticket}: {part!r} in {message!r}")


def a_comment_restores_the_reviewer(rig: Rig) -> None:
    attach_sessions(rig)
    blockers(rig)
    sid = review(rig, "PGU-100")
    for number in (1, 2):  # and again after a second restart
        mark = len(rig.typed)
        rig.emit_session_start("audit", f"audit-restarted-{number}", "startup")
        settle(rig)
        check(about(rig, mark, "audit", "PGU-100") == [], f"nothing without a notice: {rig.typed[mark:]}")
        comment(rig, "PGU-100")
        settle(rig)
        check_restored(rig, about(rig, mark, "audit", "PGU-100"), "PGU-100", sid, note="go on", then=["new comment"])
        check(restores(rig, "PGU-100") == " ".join(["restart:confirmed"] * number), f"{restores(rig, 'PGU-100')}")
        check(waiting(rig, "PGU-100") == [], f"nothing left: {waiting(rig, 'PGU-100')}")
        mark = len(rig.typed)
        comment(rig, "PGU-100", text="And another.")
        settle(rig)
        got = about(rig, mark, "audit", "PGU-100")
        check(len(got) == 1 and "new comment" in got[0], f"once in it, a comment is only a comment: {got}")


def not_restarted(rig: Rig) -> None:
    attach_sessions(rig)
    blockers(rig)
    review(rig, "PGU-110")
    mark = len(rig.typed)
    comment(rig, "PGU-110")
    settle(rig)
    got = about(rig, mark, "audit", "PGU-110")
    check(len(got) == 1 and "new comment" in got[0] and restores(rig, "PGU-110") == "", f"as before: {got}")


def a_ticket_left_for_another_waits(rig: Rig) -> None:
    """Two held tickets of one implementer: the pane was last on the second, so a notice about the first waits."""
    attach_sessions(rig)
    blockers(rig)
    implement(rig, "PGU-120")
    held(rig, "PGU-120", "blocker cleared")
    second = implement(rig, "PGU-121")
    held(rig, "PGU-121", "wait cleared")
    restart(rig, "app")
    mark = len(rig.typed)
    comment(rig, "PGU-120")
    settle(rig)
    check(about(rig, mark, "app", "PGU-120") == [] and restores(rig, "PGU-120", "app") == ""
          and waiting(rig, "PGU-120", "app") == ["ticket_update"], f"it waits: {rig.typed[mark:]}")
    mark = len(rig.typed)
    comment(rig, "PGU-121")
    settle(rig)
    check_restored(rig, about(rig, mark, "app", "PGU-121"), "PGU-121", second, note="held", then=["new comment"])
    check(not [m for m in texts(rig, mark, "app") if "PGU-120" in m] and restores(rig, "PGU-120", "app") == "",
          f"still: {rig.typed[mark:]}")


def another_tickets_conversation_is_no_restart(rig: Rig) -> None:
    """A pane someone resumed by hand into an earlier ticket's conversation did not restart."""
    attach_sessions(rig)
    blockers(rig)
    first = review(rig, "PGU-130")
    held(rig, "PGU-130", RELEASED)
    second = review(rig, "PGU-131")
    rig.emit_session_start("audit", first, "resume")
    mark = len(rig.typed)
    comment(rig, "PGU-131")
    settle(rig)
    check(second != first and about(rig, mark, "audit", "PGU-131") == [] and restores(rig, "PGU-131") == ""
          and waiting(rig, "PGU-131") == ["ticket_update"], f"as before: {rig.typed[mark:]} {restores(rig, 'PGU-131')}")


def a_process_not_yet_registered_is_waited_for(rig: Rig) -> None:
    attach_sessions(rig)
    blockers(rig)
    sid = review(rig, "PGU-140")
    registered = rig.gate.role_identities["audit"]
    rig.gate.role_identities["audit"] = dataclasses.replace(registered, pid=registered.pid + 1)
    restart(rig)  # its SessionStart names a process the listener does not know yet
    mark = len(rig.typed)
    comment(rig, "PGU-140")
    rig.passes(3)
    check(about(rig, mark, "audit", "PGU-140") == [] and restores(rig, "PGU-140") == "", f"not yet: {rig.typed[mark:]}")
    restart(rig)  # and once it is registered
    settle(rig)
    check_restored(rig, about(rig, mark, "audit", "PGU-140"), "PGU-140", sid, note="go on", then=["new comment"])


def delivery(rig: Rig, ticket: str) -> str:
    """What a notice of `ticket` to the reviewer is told to do, asked as the listener asks it just before the send."""
    with psycopg.connect(rig.listener_url, autocommit=True) as conn:
        return session_context.before_delivery(rig.listener, conn, rig.gate, ticket_id=ticket, role="audit",
                                               now=time.time(), handoff=False)


def only_the_owner_is_restored(rig: Rig) -> None:
    """A notice about a ticket that is no longer the reviewer's brings nothing back. The listener drops most of those as
    stale before this is asked; the board's own notices that hang on a ticket are not judged by its owner."""
    attach_sessions(rig)
    blockers(rig)
    review(rig, "PGU-150")
    rig.do("PGU-150", "force_move", "director", state="in_progress", assignee="app")
    settle(rig)
    restart(rig)
    mark = len(rig.typed)
    said = delivery(rig, "PGU-150")
    check(said == "hold" and rig.typed[mark:] == [] and restores(rig, "PGU-150") == "",
          f"held, as before: {said} {rig.typed[mark:]} {restores(rig, 'PGU-150')}")


def a_release_not_yet_looked_at_is_left_to_its_hand_off(rig: Rig) -> None:
    """A release the listener delivers from before it has looked at its note: the hand-off is still the one (SYRD-1257)."""
    attach_sessions(rig)
    blockers(rig)
    sid = review(rig, "PGU-155")
    held(rig, "PGU-155", RELEASED)
    rig.in_a_turn("audit")
    release(rig, "PGU-155", RELEASED)
    restart(rig)
    mark = len(rig.typed)
    said = delivery(rig, "PGU-155")
    check(said == "hold" and rig.typed[mark:] == [] and restores(rig, "PGU-155") == "",
          f"left to the hand-off: {said} {rig.typed[mark:]} {restores(rig, 'PGU-155')}")
    settle(rig)
    got = about(rig, mark, "audit", "PGU-155")
    check(len(got) == 3 and got[0] == f"/resume {sid}" and "is active again" in got[2], f"the hand-off: {got}")


def a_held_reviewer_waits_for_the_release(rig: Rig) -> None:
    attach_sessions(rig)
    blockers(rig)
    sid = review(rig, "PGU-160")
    held(rig, "PGU-160", RELEASED)
    restart(rig)
    mark = len(rig.typed)
    comment(rig, "PGU-160")
    settle(rig)
    check(about(rig, mark, "audit", "PGU-160") == [] and restores(rig, "PGU-160") == "", f"held: {rig.typed[mark:]}")
    release(rig, "PGU-160", RELEASED)
    rig.passes()
    due(rig, "PGU-160")
    settle(rig)
    got = about(rig, mark, "audit", "PGU-160")
    check(len(got) == 3 and got[0] == f"/resume {sid}" and "is active again" in got[2], f"the hand-off: {got}")
    check(restores(rig, "PGU-160") == "restart:confirmed" and waiting(rig, "PGU-160") == [],
          f"one restore: {restores(rig, 'PGU-160')} {waiting(rig, 'PGU-160')}")


def parked_and_told(rig: Rig, mark: int, ticket: str, why: str, typed: list[str]) -> None:
    check(about(rig, mark, "audit", ticket) == typed, f"no comment: {rig.typed[mark:]}")
    check(rig.sql(f"SELECT ticket_board.ticket_context_parked('{ticket}', 'audit');") == "t", f"parked: {restores(rig, ticket)}")
    director = [m for r, m in rig.typed[mark:] if r == "director" and ticket in m and why in m]
    check(len(director) == 1, f"the Director is told once: {[m for r, m in rig.typed[mark:] if r == 'director']}")
    check(waiting(rig, ticket) == [], f"nothing left in queue: {waiting(rig, ticket)}")


def cannot_restore_mismatch(rig: Rig) -> None:
    attach_sessions(rig, resume_mode="mismatch")
    blockers(rig)
    sid = review(rig, "PGU-170")
    restart(rig)
    mark = len(rig.typed)
    comment(rig, "PGU-170")
    settle(rig)
    parked_and_told(rig, mark, "PGU-170", "could not be restored", [f"/resume {sid}"])


def cannot_restore_moved_worktree(rig: Rig) -> None:
    attach_sessions(rig)
    blockers(rig)
    sid = review(rig, "PGU-175")
    rig.heads["audit"] = "c" * 40
    restart(rig)
    mark = len(rig.typed)
    comment(rig, "PGU-175")
    settle(rig)
    parked_and_told(rig, mark, "PGU-175", "its worktree is not at", [f"/resume {sid}"])


def cannot_restore_unresumable_runtime(rig: Rig) -> None:
    attach_sessions(rig)
    blockers(rig)
    rig.seed("PGU-180", "audit", "audit")
    settle(rig)
    check(rig.sql("SELECT state FROM ticket_board.ticket_role_contexts WHERE ticket_id = 'PGU-180';") == "bound", "bound")
    restart(rig)
    mark = len(rig.typed)
    comment(rig, "PGU-180")
    settle(rig)
    parked_and_told(rig, mark, "PGU-180", "no verified in-session resume", [])


def a_held_implementer_is_told_after_the_hold(rig: Rig, part: int) -> None:
    attach_sessions(rig)
    blockers(rig)
    for number, (way, _) in enumerate(HOLDS.items()):
        if number % 2 != part:
            continue
        ticket = f"PGU-{200 + number}"
        sid = implement(rig, ticket)
        held(rig, ticket, way)
        mark = len(rig.typed)
        restart(rig, "app")
        settle(rig)
        check(about(rig, mark, "app", ticket) == [] and restores(rig, ticket, "app") == "",
              f"{way}: nothing while it is held: {rig.typed[mark:]}")
        release(rig, ticket, way)
        rig.passes()
        due(rig, ticket)
        settle(rig)
        then = [] if way.startswith("manual control") else [f"{ticket} -- {ticket}"]
        check_restored(rig, about(rig, mark, "app", ticket), ticket, sid, note="go on", then=then)
        check(restores(rig, ticket, "app") == "restart:confirmed", f"{way}: one restore: {restores(rig, ticket, 'app')}")
        rig.do(ticket, "force_move", "director", state="done", assignee="unassigned")
        settle(rig)


def a_held_implementer_is_told_after_the_hold_1(rig: Rig) -> None:
    a_held_implementer_is_told_after_the_hold(rig, 0)


def a_held_implementer_is_told_after_the_hold_2(rig: Rig) -> None:
    a_held_implementer_is_told_after_the_hold(rig, 1)


HOLD_OVER = "the hold on it has ended."
MANUAL = "manual control ended"


def ended(rig: Rig, ticket: str, way: str) -> list[str]:
    """What the implementer's pane is typed about `ticket` when the hold ends."""
    mark = len(rig.typed)
    release(rig, ticket, way)
    rig.passes()
    due(rig, ticket)
    settle(rig)
    return about(rig, mark, "app", ticket)


def told_the_hold_is_over(got: list[str], ticket: str, then: str) -> None:
    check(got == [f"{ticket}: {HOLD_OVER} {then} -- {ticket}"], f"{ticket}: told once, the hold is over: {got}")


def held_and_restarted(rig: Rig, ticket: str, way: str) -> str:
    """An implementer held `way`, restarted, and restored by a comment: told to wait."""
    sid = implement(rig, ticket)
    held(rig, ticket, way)
    restart(rig, "app")
    settle(rig)
    mark = len(rig.typed)
    comment(rig, ticket, text="Look at this first.")
    settle(rig)
    check_restored(rig, about(rig, mark, "app", ticket), ticket, sid, note="held", then=["new comment"])
    return sid


def every_end_is_told_once(rig: Rig, part: int) -> None:
    attach_sessions(rig)
    blockers(rig)
    for number, (way, _) in enumerate(HOLDS.items()):
        if number % 2 != part:
            continue
        ticket = f"PGU-{310 + number}"
        held_and_restarted(rig, ticket, way)
        got = ended(rig, ticket, way)
        if way.startswith("manual control"):
            told_the_hold_is_over(got, ticket, f"Continue {ticket}.")
        else:  # the end sends its own notice, which is enough
            check(len(got) == 1 and HOLD_OVER not in got[0] and got[0].startswith(f"{ticket} -- "), f"{way}: {got}")
        check(restores(rig, ticket, "app") == "restart:confirmed", f"{way}: no second restore: {restores(rig, ticket, 'app')}")
        check(waiting(rig, ticket, "app") == [], f"{way}: nothing left: {waiting(rig, ticket, 'app')}")
        held(rig, ticket, MANUAL)
        got = ended(rig, ticket, MANUAL)
        check(got == [], f"{way}: nothing is owed any more: {got}")
        rig.do(ticket, "force_move", "director", state="done", assignee="unassigned")
        settle(rig)


def every_end_is_told_once_1(rig: Rig) -> None:
    every_end_is_told_once(rig, 0)


def every_end_is_told_once_2(rig: Rig) -> None:
    every_end_is_told_once(rig, 1)


def two_holds(rig: Rig) -> None:
    """A release restores while manual control still holds: the end of the last hold is the one told."""
    attach_sessions(rig)
    blockers(rig)
    sid = implement(rig, "PGU-320")
    held(rig, "PGU-320", MANUAL)
    held(rig, "PGU-320", RELEASED)
    restart(rig, "app")
    settle(rig)
    got = ended(rig, "PGU-320", RELEASED)
    check_restored(rig, got, "PGU-320", sid, note="held", then=["external blocker released"])
    told_the_hold_is_over(ended(rig, "PGU-320", MANUAL), "PGU-320", "Continue PGU-320.")


def held_while_the_resume_is_out(rig: Rig) -> None:
    attach_sessions(rig)
    blockers(rig)
    sid = implement(rig, "PGU-330")
    rig.resume_mode[0] = "silent"
    mark = len(rig.typed)
    restart(rig, "app")
    rig.passes()
    check(about(rig, mark, "app", "PGU-330") == [f"/resume {sid}"], f"sent: {rig.typed[mark:]}")
    HOLDS[MANUAL][0](rig, "PGU-330")
    rig.emit_session_start("app", sid, "resume")
    settle(rig)
    check_restored(rig, about(rig, mark, "app", "PGU-330"), "PGU-330", sid, note="held", then=[])
    told_the_hold_is_over(ended(rig, "PGU-330", MANUAL), "PGU-330", "Continue PGU-330.")


def answered_under_manual_control(rig: Rig) -> None:
    attach_sessions(rig)
    blockers(rig)
    sid = implement(rig, "PGU-340")
    held(rig, "PGU-340", "wait cleared")
    held(rig, "PGU-340", MANUAL)
    comment(rig, "PGU-340", "ops", "Yes.")
    due(rig, "PGU-340")
    settle(rig)
    restart(rig, "app")
    mark = len(rig.typed)
    comment(rig, "PGU-340")
    settle(rig)
    check_restored(rig, about(rig, mark, "app", "PGU-340"), "PGU-340", sid, note="held", then=["new comment"])
    told_the_hold_is_over(ended(rig, "PGU-340", MANUAL), "PGU-340",
                          "ops has answered your wait: read its comments, then act or clear-awaiting-role.")


def the_owner_ends_its_own_hold(rig: Rig) -> None:
    attach_sessions(rig)
    blockers(rig)
    held_and_restarted(rig, "PGU-350", "wait cleared")
    mark = len(rig.typed)
    rig.do("PGU-350", "clear_awaiting_role", "app")
    due(rig, "PGU-350")
    settle(rig)
    check(about(rig, mark, "app", "PGU-350") == [], f"it knows: {rig.typed[mark:]}")


def a_notice_already_waiting_does_not_stand_for_the_end(rig: Rig) -> None:
    attach_sessions(rig)
    blockers(rig)
    held_and_restarted(rig, "PGU-355", MANUAL)
    rig.in_a_turn("app")
    mark = len(rig.typed)
    comment(rig, "PGU-355", text="Written before the end.")
    rig.passes(2)
    check(waiting(rig, "PGU-355", "app") == ["ticket_update"], f"the comment waits: {waiting(rig, 'PGU-355', 'app')}")
    ended(rig, "PGU-355", MANUAL)
    got = about(rig, mark, "app", "PGU-355")
    check(len(got) == 2 and sum("new comment" in m for m in got) == 1 and sum(HOLD_OVER in m for m in got) == 1,
          f"both: {got}")


def queued_behind_another_at_the_end(rig: Rig) -> None:
    """Its hold ends while the implementer is on another ticket: nobody tells it to go on with this one."""
    attach_sessions(rig)
    blockers(rig)
    held_and_restarted(rig, "PGU-360", MANUAL)
    implement(rig, "PGU-361")
    mark = len(rig.typed)
    release(rig, "PGU-360", MANUAL)
    # Read before any pass: the listener would drop such a notice anyway, and the board must not queue it.
    check(waiting(rig, "PGU-360", "app") == []
          and rig.sql("SELECT ticket_board.ticket_serial_waiting('PGU-360');") == "t",
          f"queued behind, and nothing for it: {waiting(rig, 'PGU-360', 'app')}")
    settle(rig)
    check(about(rig, mark, "app", "PGU-360") == [], f"nothing typed: {rig.typed[mark:]}")


def an_answer_delivered_before_the_restart(rig: Rig) -> None:
    """Only its owner ends an answered wait: the restarted implementer gets its conversation back without a new notice."""
    attach_sessions(rig)
    blockers(rig)
    sid = implement(rig, "PGU-370")
    rig.do("PGU-370", "await_role", "app", role="ops")
    settle(rig)
    comment(rig, "PGU-370", "ops", "Yes, use port 5.")
    due(rig, "PGU-370")
    settle(rig)
    check(rig.sql("SELECT ticket_board.ticket_is_held('PGU-370');") == "t", "the wait stands")
    mark = len(rig.typed)
    restart(rig, "app")
    settle(rig)
    check_restored(rig, about(rig, mark, "app", "PGU-370"), "PGU-370", sid, note="answered", then=[])
    mark = len(rig.typed)
    rig.do("PGU-370", "clear_awaiting_role", "app")
    settle(rig)
    check(about(rig, mark, "app", "PGU-370") == [], f"nothing is owed: {rig.typed[mark:]}")


def an_answered_wait(rig: Rig) -> None:
    attach_sessions(rig)
    blockers(rig)
    sid = implement(rig, "PGU-380")
    held(rig, "PGU-380", "wait cleared")
    restart(rig, "app")
    settle(rig)
    mark = len(rig.typed)
    comment(rig, "PGU-380", "ops", "Yes.")
    due(rig, "PGU-380")  # an answer to a wait is given a moment before it is typed
    settle(rig)
    check_restored(rig, about(rig, mark, "app", "PGU-380"), "PGU-380", sid, note="answered", then=["ops answered your wait"])


def a_held_reviewers_answered_wait(rig: Rig) -> None:
    attach_sessions(rig)
    blockers(rig)
    sid = review(rig, "PGU-390")
    rig.do("PGU-390", "await_role", "audit", role="ops")
    settle(rig)
    restart(rig)
    mark = len(rig.typed)
    comment(rig, "PGU-390", "ops", "Yes.")
    due(rig, "PGU-390")
    settle(rig)
    check_restored(rig, about(rig, mark, "audit", "PGU-390"), "PGU-390", sid, note="answered", then=["ops answered your wait"])


def the_note_waits_for_a_release_being_written(rig: Rig) -> None:
    """A release has judged what is owed and not yet committed: the note must be read after it, or nobody says the end."""
    attach_sessions(rig)
    blockers(rig)
    held_and_restarted(rig, "PGU-395", MANUAL)
    attempt = int(rig.sql("SELECT max(id) FROM ticket_board.ticket_context_restores WHERE ticket_id = 'PGU-395';"))
    writer = psycopg.connect(rig.service)
    writer.execute("SELECT set_config('ticket_board.caller_role', 'director', true)")
    writer.execute("SELECT ticket_board.director_edit('PGU-395', '{\"manually_controlled\": false}', 'Go on.')")
    writer.execute("SET CONSTRAINTS ALL IMMEDIATE")
    with psycopg.connect(rig.listener_url, autocommit=True) as listener, ThreadPoolExecutor(1) as pool:
        asked = pool.submit(lambda: listener.execute("SELECT ticket_board.restart_note(%s)", (attempt,)).fetchone()[0])
        time.sleep(1.0)
        check(not asked.done(), "the note waits for the release")
        writer.commit()
        writer.close()
        check(asked.result(timeout=30) == {"held": False, "answered_by": None}, f"and then reads it: {asked.result()}")


def what_holds_its_owner(rig: Rig) -> None:
    """The guards no board operation reaches on a ticket with something owed, asked directly."""
    attach_sessions(rig)
    blockers(rig)
    held_and_restarted(rig, "PGU-398", MANUAL)

    def past(change: str) -> None:
        rig.sql(f"SET session_replication_role = replica; {change};", rig.admin)

    def holds() -> str:
        return rig.sql("SELECT ticket_board.ticket_holds_owner('PGU-398');")

    def told(before: str = "") -> list[str]:
        rig.sql(f"BEGIN; {before} SELECT ticket_board.tell_hold_over('PGU-398'); COMMIT;", rig.admin)
        return [m for m in waiting(rig, "PGU-398", "app")]

    past("UPDATE ticket_board.tickets SET manually_controlled = false, parked = true WHERE id = 'PGU-398'")
    check(holds() == "t" and told() == [], f"parked holds: {holds()}")
    past("UPDATE ticket_board.tickets SET parked = false WHERE id = 'PGU-398'")
    check(holds() == "f", "nothing holds")
    past("UPDATE ticket_board.ticket_notification_state SET awaiting_role = 'ops', awaiting_answered_at = clock_timestamp(), "
         "awaiting_since_at = clock_timestamp() - interval '1 minute' WHERE ticket_id = 'PGU-398'")
    check(rig.sql("SELECT ticket_board.ticket_is_held('PGU-398');") == "t" and holds() == "f", "an answered wait alone")
    past("UPDATE ticket_board.tickets SET parked = true WHERE id = 'PGU-398'")
    check(holds() == "t", "parked beside an answered wait")
    past("UPDATE ticket_board.tickets SET parked = false WHERE id = 'PGU-398'")
    past("INSERT INTO ticket_board.ticket_blockers (ticket_id, blocker_ticket_id, position, resolved) VALUES ('PGU-398', 'PGU-901', 0, false)")
    check(holds() == "t", "blocked beside an answered wait")
    past("DELETE FROM ticket_board.ticket_blockers WHERE ticket_id = 'PGU-398'; "
         "UPDATE ticket_board.ticket_notification_state SET awaiting_role = '' WHERE ticket_id = 'PGU-398'")
    check(told("SET LOCAL ticket_board.suppress_transition_notify = 'on';") == [], "a silenced write says nothing")
    stage = rig.sql("SELECT state FROM ticket_board.tickets WHERE id = 'PGU-398';")
    past("UPDATE ticket_board.tickets SET state = 'done' WHERE id = 'PGU-398'")
    check(told() == [], "an ended ticket is not gone on with")
    past(f"UPDATE ticket_board.tickets SET state = '{stage}' WHERE id = 'PGU-398'")
    check(told() == [], "and what was owed is gone")


def an_implementer_not_held_is_repaired_as_before(rig: Rig) -> None:
    attach_sessions(rig)
    sid = implement(rig, "PGU-400")
    mark = len(rig.typed)
    restart(rig, "app")
    comment(rig, "PGU-400")
    settle(rig)
    check_restored(rig, about(rig, mark, "app", "PGU-400"), "PGU-400", sid, note="go on", then=["new comment"])
    check(restores(rig, "PGU-400", "app") == "restart:confirmed", f"one: {restores(rig, 'PGU-400', 'app')}")


def upgraded_board(rig: Rig) -> None:
    """The base's board, upgraded while the reviewer's comment is already stuck."""
    attach_sessions(rig)
    blockers(rig)
    sid = review(rig, "PGU-800")
    restart(rig)
    mark = len(rig.typed)
    comment(rig, "PGU-800")
    settle(rig)
    UPGRADE(rig)
    settle(rig)
    check_restored(rig, about(rig, mark, "audit", "PGU-800"), "PGU-800", sid, note="go on", then=["new comment"])


CASES = {case.__name__: (case, workflow) for case, workflow in (
    (a_comment_restores_the_reviewer, pull_workflow),
    (not_restarted, pull_workflow),
    (a_ticket_left_for_another_waits, pull_workflow),
    (another_tickets_conversation_is_no_restart, pull_workflow),
    (a_process_not_yet_registered_is_waited_for, pull_workflow),
    (only_the_owner_is_restored, pull_workflow),
    (a_release_not_yet_looked_at_is_left_to_its_hand_off, pull_workflow),
    (a_held_reviewer_waits_for_the_release, pull_workflow),
    (cannot_restore_mismatch, pull_workflow),
    (cannot_restore_moved_worktree, pull_workflow),
    (cannot_restore_unresumable_runtime, lambda: pull_workflow(audit_runtime="codex")),
    (a_held_implementer_is_told_after_the_hold_1, pull_workflow),
    (a_held_implementer_is_told_after_the_hold_2, pull_workflow),
    (every_end_is_told_once_1, pull_workflow),
    (every_end_is_told_once_2, pull_workflow),
    (two_holds, pull_workflow),
    (held_while_the_resume_is_out, pull_workflow),
    (answered_under_manual_control, pull_workflow),
    (the_owner_ends_its_own_hold, pull_workflow),
    (a_notice_already_waiting_does_not_stand_for_the_end, pull_workflow),
    (queued_behind_another_at_the_end, pull_workflow),
    (an_answer_delivered_before_the_restart, pull_workflow),
    (an_answered_wait, pull_workflow),
    (a_held_reviewers_answered_wait, pull_workflow),
    (the_note_waits_for_a_release_being_written, pull_workflow),
    (what_holds_its_owner, pull_workflow),
    (an_implementer_not_held_is_repaired_as_before, pull_workflow),
    (upgraded_board, pull_workflow),
)}


def only_a_restarts_attempt_is_judged_by_a_notice() -> None:
    """A rework's restore is its hand-off's to judge: a notice must not run ahead of it."""
    for reason, said in (("restart", True), ("rework", False)):
        got = session_context._notice_restores(None, {"open": {"reason": reason}}, None, "audit")
        assert got is said, f"FAILED CHECK: an open {reason} restore: {got}"


def same_on_both() -> None:
    """A fresh board and an upgraded one run the same functions, each by its text."""
    schema = (ROOT / "scripts/ticket_board/schema.sql").read_text()
    migration = (ROOT / MIGRATION).read_text()
    functions = re.findall(r"^CREATE OR REPLACE FUNCTION .*?^\$\$;", migration, re.S | re.M)
    assert len(functions) == 5 and all(schema.count(one) == 1 for one in functions), len(functions)


def main(names: list[str]) -> int:
    names = names or list(CASES)
    with temporary_cluster(prefix="s1300", shutdown="immediate") as cluster, \
            tempfile.TemporaryDirectory(prefix="syrd1300.") as tmp:
        rig_board.build_board(cluster, "built")
        if "upgraded_board" in names:
            rig_board.build_board(cluster, "before", before=tree_at(BEFORE, Path(tmp)))
        for name in names:
            fixture.run(["createdb", "-h", str(cluster.socket_dir), "-p", str(cluster.port), "-U", "postgres", "-T",
                         "before" if name == "upgraded_board" else "built", name])
        at = ["--case", str(cluster.socket_dir), str(cluster.port), str(cluster.root)]
        with ThreadPoolExecutor(6) as pool:
            runs = list(pool.map(lambda name: subprocess.run([sys.executable, "-B", __file__, *at, name], text=True,
                                                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT), names))
    for name, run in zip(names, runs):
        print(run.stdout.strip().splitlines()[-1] if run.returncode == 0 else f"FAILED {name}\n{run.stdout[-6000:]}")
    failed = [name for name, run in zip(names, runs) if run.returncode]
    assert not failed, f"failed: {failed}"
    only_a_restarts_attempt_is_judged_by_a_notice()
    same_on_both()
    print(f"pull_restarted_notice_test: {len(names)} cases passed")
    return 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["--case"]:
        rig_board.build_board = lambda cluster, dbname, before=None: fixture.conninfo(cluster.socket_dir, cluster.port, dbname)
        UPGRADE = lambda rig: rig_board.migrate(rig.admin)  # noqa: E731
        rigs.CASES = {sys.argv[5]: CASES[sys.argv[5]]}
        raise SystemExit(rigs.run_case(sys.argv[5], *sys.argv[2:5]))
    raise SystemExit(fixture_processes.owned_main(lambda: main(sys.argv[1:])))  # SYRD-1270: nothing it starts outlives it
