#!/usr/bin/env python3
"""SYRD-1246: on a pull board, an ephemeral owner released from a hold after another ticket gets one restore and one hand-off.

Without this fix, `ticket_left_behind` returned false whenever a pull policy (`scheduling`) was declared, so the end of a
hold queued a `ticket_update` (or nothing when manual control ended). The listener then held that update with
`ticket_context_hold`, waiting for a restore that only a hand-off starts, and the owner was never told.

On a real pull workflow (`pull_scheduling_policy_test.pull_document`) through the real HTTP server and real long-lived
listener with real hook states and pane gate:

* each way a hold can end, with another review done in between and with that review still open: one `/resume`, one
  restored note, one hand-off saying what ended the hold, no `/clear`, no separate update;
* released with nothing else in between: as today (one update, no restore, no `/clear`; nothing when manual control ends);
* where the saved conversation cannot be restored (resume mismatch or a runtime with no in-session resume): parked and
  the Director is told;
* an ephemeral implementer on the pull workflow, both when the other ticket is done and while it still holds the slot;
* two held tickets alternating restores, and a second hold after a restore with nothing in between;
* an upgraded board built from this ticket's base commit and migrated while the ticket is held.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

for _key in [key for key in os.environ
             if key.startswith(("TICKET_BOARD_", "PGU_", "SWITCHYARD_")) or key in ("TMUX", "TMUX_PANE")]:
    del os.environ[_key]

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import fixture_processes  # noqa: E402
import open_ticket_hold_test as rigs  # noqa: E402
from open_ticket_hold_test import Rig, check, fixture, rig_board, temporary_cluster  # noqa: E402
from hold_ended_hand_over_test import HOLDS, PERSON, queue, texts, tree_at  # noqa: E402
from pull_scheduling_policy_test import pull_document  # noqa: E402
from scripts.ticket_board import session_context  # noqa: E402

#: Main's commit this ticket is cut from.
BEFORE = "fb71333ae6ce11064dd88ccee31bcfeed3e610dd"
#: The upgrade, for the case that has one.
UPGRADE = None

CHANGED = "(in audit, that you own) was changed by director: {} -- re-read it before continuing."
TOLD = {
    "blocker cleared": CHANGED.format("blockers"),
    "person's blocker released": CHANGED.format(f"external blocker released ({PERSON}): The key is in place."),
    "wait cleared": CHANGED.format("the wait on ops was cleared"),
    "manual control ended": None,
    "manual control ended by an edit": None,
}
RELEASED = "person's blocker released"
HEAD = "a" * 40


def _hook():
    loader = importlib.machinery.SourceFileLoader("pane_idle_hook_1246", str(ROOT / "scripts/ticket-board-pane-idle-hook"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


HOOK = _hook()


def pull_workflow(*, auditors: int = 2, audit_runtime: str = "claude") -> dict:
    cfg = pull_document()
    cfg["project"] = "pgu"
    for role in cfg["roles"]:
        if role.get("target"):
            role["target"] = role["target"].replace("cerulean-", "pgu-", 1)
    audit = next(r for r in cfg["roles"] if r["name"] == "audit")
    for number in range(2, auditors + 1):
        cfg["roles"].append({**audit, "name": f"audit-{number}", "label": f"Audit {number}",
                             "target": f"pgu-audit-{number}:0.0", "slot": None, "template_role": "audit"})
    names = [r["name"] for r in cfg["roles"] if r["name"].startswith("audit")]
    for stage in cfg["stages"]:
        if stage["name"] == "audit":
            stage["owners"] = names
    for transition in cfg["transitions"]:
        if transition["from"] == "audit" and "audit" in transition["actors"]:
            transition["actors"] = sorted({*transition["actors"], *names})
    for role in cfg["roles"]:
        if role.get("active") and role.get("runtime"):
            role["runtime"] = audit_runtime if role["name"] in names else "claude"
        if role["name"] in {*names, "app", "main"}:
            role["ephemeral"] = True
    return cfg


def attach_sessions(rig: Rig, *, resume_mode: str = "ok", obey: bool = True, prepare_seconds: float = 1.5) -> dict[str, str]:
    """Wire real SessionStart(clear/resume) and Stop hook state updates onto `rig`, returning bound session ids."""
    session_context.BIND_SECONDS = 1.5
    session_context.CONFIRM_SECONDS = 1.5
    session_context.RESUME_WAIT_SECONDS = 0.4
    session_context.PREPARE_SECONDS = prepare_seconds
    state_dir = rig.store.state_dir
    counter = [0]
    latest_sid: dict[str, str] = {}
    rig.heads = {role: HEAD for role in rig.targets}
    rig.obey = [obey]
    rig.resume_mode = [resume_mode]

    def checkout_for(role: str) -> dict[str, object]:
        return {"cwd": f"/work/{role}", "branch": f"{role}-topic", "head": rig.heads[role], "at": time.time()}

    def turn_ends(role: str) -> None:
        HOOK._write_state(state_dir, rig.targets[role], "idle", source="claude.Stop", checkout=checkout_for(role))

    def in_a_turn(role: str) -> None:
        HOOK._write_state(state_dir, rig.targets[role], "busy", source="claude.UserPromptSubmit")

    def emit_session_start(role: str, sid: str, source: str = "resume") -> None:
        ident = rig.gate.role_identities.get(role)
        pid, start_time = (ident.pid, ident.start_time) if ident else (0, 0)
        checkout = {"cwd": f"/work/{role}", "branch": f"{role}-topic", "head": rig.heads[role]}
        HOOK._write_state(
            state_dir, rig.targets[role], "idle", source="claude.SessionStart",
            session_start={"session_id": sid, "source": source, "at": time.time(),
                           "pane_pid": pid, "pane_start_time": start_time, "checkout": checkout},
        )

    def type_with_sessions(target: str, message: str) -> dict:
        role = next(name for name, at in rig.targets.items() if at == target)
        rig.typed.append((role, message))
        if message == "/clear":
            counter[0] += 1
            sid = f"{role}-s{counter[0]}"
            latest_sid[role] = sid
            emit_session_start(role, sid, "clear")
        elif message.startswith("/resume "):
            wanted = message.split(" ", 1)[1]
            mode = rig.resume_mode[0]
            if mode == "ok":
                emit_session_start(role, wanted, "resume")
            elif mode == "mismatch":
                emit_session_start(role, f"{role}-wrong", "resume")
        elif not message.startswith("/"):
            match = re.search(r"Return HEAD to ([0-9a-f]{40})", message)
            if match and rig.obey[0]:
                rig.heads[role] = match.group(1)
            HOOK._write_state(state_dir, target, "busy", source="claude.UserPromptSubmit")
        return {}

    rig.turn_ends = turn_ends
    rig.in_a_turn = in_a_turn
    rig.emit_session_start = emit_session_start
    rig.listener.sender = type_with_sessions
    return latest_sid


def settle(rig: Rig, rounds: int = 5) -> None:
    for _ in range(rounds):
        rig.passes()
        for role in rig.targets:
            if role != "audit-2":
                rig.turn_ends(role)


def about(rig: Rig, mark: int, role: str, ticket: str) -> list[str]:
    return [m for m in texts(rig, mark, role)
            if m.startswith("/") or m.startswith(ticket) or m.startswith("Board: your saved conversation")]


def blockers(rig: Rig) -> None:
    rig.in_a_turn("audit-2")
    for blocker in ("PGU-900", "PGU-901"):
        rig.seed(blocker, "analysis", "director")


def review(rig: Rig, ticket: str) -> str:
    mark = len(rig.typed)
    rig.seed(ticket, "audit", "audit")
    settle(rig)
    got = about(rig, mark, "audit", ticket)
    check(got == ["/clear", f"{ticket} -- {ticket} entered Audit"], f"{ticket} handed over: {rig.typed[mark:]}")
    sid = rig.sql(f"SELECT coalesce(session_id, '') FROM ticket_board.ticket_role_contexts "
                  f"WHERE ticket_id = '{ticket}' AND role = 'audit';")
    check(bool(sid), f"{ticket} bound to a session: {sid!r}")
    return sid


def sign_off(rig: Rig, ticket: str) -> None:
    rig.do(ticket, "audit_sign_off", "audit", text="Audited.")
    rig.turn_ends("audit")
    settle(rig)


def held(rig: Rig, ticket: str, way: str) -> None:
    HOLDS[way][0](rig, ticket)
    settle(rig)


def release(rig: Rig, ticket: str, way: str) -> None:
    HOLDS[way][1](rig, ticket)
    rig.sql("UPDATE ticket_board.ticket_notification_queue SET next_attempt_at = clock_timestamp() "
            f"WHERE ticket_id = '{ticket}';")


def check_restored_handoff(rig: Rig, mark: int, role: str, ticket: str, sid: str, way: str, *, stage_label: str = "Audit") -> None:
    got = about(rig, mark, role, ticket)
    says = " is unblocked" if way == "blocking ticket done" else f" is active again in {stage_label}"
    expected_handoff = f"{ticket} -- {ticket}{says}{HOLDS[way][2]}"
    check("/clear" not in got, f"{way}: must not /clear on pull board: {got}")
    check(len(got) == 3, f"{way}: expected [resume, restored_note, handoff], got: {got}")
    check(got[0] == f"/resume {sid}", f"{way}: expected /resume {sid}, got: {got[0]}")
    check(got[1].startswith(f"Board: your saved conversation {sid} for {ticket} is restored"),
          f"{way}: expected restored note, got: {got[1]}")
    check(got[2] == expected_handoff, f"{way}: expected handoff {expected_handoff!r}, got: {got[2]!r}")
    check(queue(rig, ticket) == [], f"{way}: nothing left in queue (no separate update): {queue(rig, ticket)}")


def ways(part: int) -> list[tuple[int, str]]:
    return [(number, way) for number, way in enumerate(HOLDS) if number % 2 == part]


def done_in_between(rig: Rig, part: int) -> None:
    attach_sessions(rig)
    blockers(rig)
    for number, way in ways(part):
        first, other = f"PGU-{100 + 2 * number}", f"PGU-{101 + 2 * number}"
        sid = review(rig, first)
        held(rig, first, way)
        review(rig, other)
        sign_off(rig, other)
        mark = len(rig.typed)
        release(rig, first, way)
        settle(rig)
        check_restored_handoff(rig, mark, "audit", first, sid, way)
        sign_off(rig, first)


def done_in_between_1(rig: Rig) -> None:
    done_in_between(rig, 0)


def done_in_between_2(rig: Rig) -> None:
    done_in_between(rig, 1)


def still_open(rig: Rig, part: int) -> None:
    attach_sessions(rig)
    blockers(rig)
    for number, way in ways(part):
        first, other = f"PGU-{200 + 2 * number}", f"PGU-{201 + 2 * number}"
        sid = review(rig, first)
        held(rig, first, way)
        review(rig, other)
        mark = len(rig.typed)
        release(rig, first, way)
        settle(rig)
        check(about(rig, mark, "audit", first) == [], f"{way}: nothing while {other} is open: {rig.typed[mark:]}")
        check(rig.waiting(first, "audit") == [f"open_ticket: {other} is still open with audit"],
              f"{way}: waits behind {other}: {rig.waiting(first, 'audit')}")
        sign_off(rig, other)
        check_restored_handoff(rig, mark, "audit", first, sid, way)
        sign_off(rig, first)


def still_open_1(rig: Rig) -> None:
    still_open(rig, 0)


def still_open_2(rig: Rig) -> None:
    still_open(rig, 1)


def nothing_in_between(rig: Rig) -> None:
    """Released with nothing else handed in between: behaves as today (update, no restore, no clear)."""
    attach_sessions(rig)
    blockers(rig)
    for number, (way, told) in enumerate(TOLD.items()):
        ticket = f"PGU-{300 + number}"
        review(rig, ticket)
        held(rig, ticket, way)
        mark = len(rig.typed)
        release(rig, ticket, way)
        settle(rig)
        check(about(rig, mark, "audit", ticket) == ([f"{ticket} -- {ticket} {told}"] if told else []),
              f"{way}, nothing in between: {rig.typed[mark:]}")
        check(queue(rig, ticket) == [], f"{way}: nothing left in queue: {queue(rig, ticket)}")
        sign_off(rig, ticket)


def cannot_restore_mismatch(rig: Rig) -> None:
    """When the saved conversation fails to restore, the hand-off is parked and the Director is told."""
    attach_sessions(rig, resume_mode="mismatch")
    blockers(rig)
    sid = review(rig, "PGU-400")
    held(rig, "PGU-400", RELEASED)
    review(rig, "PGU-401")
    sign_off(rig, "PGU-401")
    mark = len(rig.typed)
    release(rig, "PGU-400", RELEASED)
    settle(rig)
    got = about(rig, mark, "audit", "PGU-400")
    check(got == [f"/resume {sid}"], f"only the failed resume attempt, no hand-off or clear: {got}")
    check(rig.sql("SELECT ticket_board.ticket_context_parked('PGU-400', 'audit');") == "t", "parked after mismatch")
    director = [m for r, m in rig.typed[mark:] if r == "director" and "PGU-400" in m and "could not be restored" in m]
    check(len(director) == 1, f"Director told once: {director}")
    check(queue(rig, "PGU-400") == [], f"parked hand-off discarded: {queue(rig, 'PGU-400')}")


def cannot_restore_unresumable_runtime(rig: Rig) -> None:
    """On a runtime without in-session resume (codex), the hand-off is parked immediately and the Director is told."""
    attach_sessions(rig)
    blockers(rig)
    rig.seed("PGU-410", "audit", "audit")
    settle(rig)
    held(rig, "PGU-410", RELEASED)
    rig.seed("PGU-411", "audit", "audit")
    settle(rig)
    sign_off(rig, "PGU-411")
    mark = len(rig.typed)
    release(rig, "PGU-410", RELEASED)
    settle(rig)
    check(about(rig, mark, "audit", "PGU-410") == [], f"nothing typed to audit: {rig.typed[mark:]}")
    check(rig.sql("SELECT ticket_board.ticket_context_parked('PGU-410', 'audit');") == "t", "parked for codex")
    director = [m for r, m in rig.typed[mark:] if r == "director" and "PGU-410" in m and "could not be restored" in m]
    check(len(director) == 1, f"Director told once: {director}")
    check(queue(rig, "PGU-410") == [], f"parked hand-off discarded: {queue(rig, 'PGU-410')}")


def implementer(rig: Rig) -> None:
    """An ephemeral implementer on a pull workflow: released after another ticket is restored, not held."""
    attach_sessions(rig)
    mark = len(rig.typed)
    rig.seed("PGU-600", "in_progress", "app")
    settle(rig)
    check(len(about(rig, mark, "app", "PGU-600")) == 2 and about(rig, mark, "app", "PGU-600")[0] == "/clear",
          f"PGU-600 handed to app: {rig.typed[mark:]}")
    sid = rig.sql("SELECT coalesce(session_id, '') FROM ticket_board.ticket_role_contexts "
                  "WHERE ticket_id = 'PGU-600' AND role = 'app';")
    check(bool(sid), f"PGU-600 bound to a session: {sid!r}")
    held(rig, "PGU-600", RELEASED)
    mark = len(rig.typed)
    rig.seed("PGU-601", "in_progress", "app")
    settle(rig)
    check(len(about(rig, mark, "app", "PGU-601")) == 2 and about(rig, mark, "app", "PGU-601")[0] == "/clear",
          f"PGU-601 handed to app: {rig.typed[mark:]}")
    rig.do("PGU-601", "force_move", "director", state="done", assignee="unassigned")
    settle(rig)
    mark = len(rig.typed)
    release(rig, "PGU-600", RELEASED)
    settle(rig)
    check_restored_handoff(rig, mark, "app", "PGU-600", sid, RELEASED, stage_label="Implementation")
    # Held again while PGU-602 holds app's slot: waits behind PGU-602, then restores when PGU-602 finishes.
    held(rig, "PGU-600", RELEASED)
    rig.seed("PGU-602", "in_progress", "app")
    settle(rig)
    mark = len(rig.typed)
    release(rig, "PGU-600", RELEASED)
    settle(rig)
    check(about(rig, mark, "app", "PGU-600") == [], f"behind PGU-602 it waits: {rig.typed[mark:]}")
    rig.do("PGU-602", "force_move", "director", state="done", assignee="unassigned")
    settle(rig)
    got = about(rig, mark, "app", "PGU-600")
    check("/clear" not in got and len(got) == 3 and got[0] == f"/resume {sid}"
          and got[1].startswith(f"Board: your saved conversation {sid} for PGU-600 is restored")
          and got[2].startswith("PGU-600 -- "), f"restored when slot frees: {got}")


def two_held_alternating(rig: Rig) -> None:
    """Two held tickets on different commits: restoring the first records the second's real checkout (not where it started)."""
    attach_sessions(rig)
    blockers(rig)
    a, b, c, d = "a" * 40, "b" * 40, "c" * 40, "d" * 40

    # Audit: PGU-700 at a -> held -> PGU-701 starts at a, moves to b -> held -> PGU-700 restores to a -> PGU-701 restores to b.
    rig.heads["audit"] = a
    sid1 = review(rig, "PGU-700")
    held(rig, "PGU-700", RELEASED)
    sid2 = review(rig, "PGU-701")
    rig.heads["audit"] = b
    rig.turn_ends("audit")
    held(rig, "PGU-701", RELEASED)
    mark = len(rig.typed)
    release(rig, "PGU-700", RELEASED)
    settle(rig)
    check(any(f"Return HEAD to {a}" in m for m in texts(rig, mark, "audit")),
          f"PGU-700 returned to a: {texts(rig, mark, 'audit')}")
    check(rig.heads["audit"] == a, f"audit HEAD at a: {rig.heads['audit']}")
    check_restored_handoff(rig, mark, "audit", "PGU-700", sid1, RELEASED)
    sign_off(rig, "PGU-700")
    mark = len(rig.typed)
    release(rig, "PGU-701", RELEASED)
    settle(rig)
    check(any(f"Return HEAD to {b}" in m for m in texts(rig, mark, "audit")),
          f"PGU-701 returned to b (not a): {texts(rig, mark, 'audit')}")
    check(rig.heads["audit"] == b, f"audit HEAD at b: {rig.heads['audit']}")
    check_restored_handoff(rig, mark, "audit", "PGU-701", sid2, RELEASED)
    sign_off(rig, "PGU-701")

    # Implementer (app): same alternating restore with moved HEADs c and d.
    rig.heads["app"] = c
    rig.seed("PGU-702", "in_progress", "app")
    settle(rig)
    sid3 = rig.sql("SELECT coalesce(session_id, '') FROM ticket_board.ticket_role_contexts "
                   "WHERE ticket_id = 'PGU-702' AND role = 'app';")
    check(bool(sid3), f"PGU-702 bound: {sid3!r}")
    held(rig, "PGU-702", RELEASED)
    rig.seed("PGU-703", "in_progress", "app")
    settle(rig)
    sid4 = rig.sql("SELECT coalesce(session_id, '') FROM ticket_board.ticket_role_contexts "
                   "WHERE ticket_id = 'PGU-703' AND role = 'app';")
    check(bool(sid4), f"PGU-703 bound: {sid4!r}")
    rig.heads["app"] = d
    rig.turn_ends("app")
    held(rig, "PGU-703", RELEASED)
    mark = len(rig.typed)
    release(rig, "PGU-702", RELEASED)
    settle(rig)
    check(any(f"Return HEAD to {c}" in m for m in texts(rig, mark, "app")),
          f"PGU-702 returned to c: {texts(rig, mark, 'app')}")
    check(rig.heads["app"] == c, f"app HEAD at c: {rig.heads['app']}")
    check_restored_handoff(rig, mark, "app", "PGU-702", sid3, RELEASED, stage_label="Implementation")
    rig.do("PGU-702", "force_move", "director", state="done", assignee="unassigned")
    settle(rig)
    mark = len(rig.typed)
    release(rig, "PGU-703", RELEASED)
    settle(rig)
    check(any(f"Return HEAD to {d}" in m for m in texts(rig, mark, "app")),
          f"PGU-703 returned to d (not c): {texts(rig, mark, 'app')}")
    check(rig.heads["app"] == d, f"app HEAD at d: {rig.heads['app']}")
    check_restored_handoff(rig, mark, "app", "PGU-703", sid4, RELEASED, stage_label="Implementation")


def restored_twice_moves_checkout(rig: Rig) -> None:
    """A ticket restored once, moving HEAD, then held and left again must restore to its second checkout, not its first."""
    attach_sessions(rig)
    blockers(rig)
    h1, h2, h3, h4 = "1" * 40, "2" * 40, "3" * 40, "4" * 40
    rig.heads["audit"] = h1
    sid = review(rig, "PGU-720")
    held(rig, "PGU-720", RELEASED)
    review(rig, "PGU-721")
    rig.heads["audit"] = h2
    rig.turn_ends("audit")
    sign_off(rig, "PGU-721")
    mark = len(rig.typed)
    release(rig, "PGU-720", RELEASED)
    settle(rig)
    check(any(f"Return HEAD to {h1}" in m for m in texts(rig, mark, "audit")),
          f"first restore returns to h1: {texts(rig, mark, 'audit')}")
    check_restored_handoff(rig, mark, "audit", "PGU-720", sid, RELEASED)
    # Now PGU-720 moves HEAD to h3, is held again, and PGU-722 runs at h4.
    rig.heads["audit"] = h3
    rig.turn_ends("audit")
    held(rig, "PGU-720", RELEASED)
    review(rig, "PGU-722")
    rig.heads["audit"] = h4
    rig.turn_ends("audit")
    sign_off(rig, "PGU-722")
    mark = len(rig.typed)
    release(rig, "PGU-720", RELEASED)
    settle(rig)
    check(any(f"Return HEAD to {h3}" in m for m in texts(rig, mark, "audit")),
          f"second restore returns to h3 (not h1): {texts(rig, mark, 'audit')}")
    check(rig.heads["audit"] == h3, f"audit HEAD at h3: {rig.heads['audit']}")
    check_restored_handoff(rig, mark, "audit", "PGU-720", sid, RELEASED)


def held_during_restore_before_confirm(rig: Rig) -> None:
    """A hold set again while /resume is open, confirming while held, still hands over when released."""
    attach_sessions(rig)
    blockers(rig)
    sid = review(rig, "PGU-730")
    held(rig, "PGU-730", RELEASED)
    review(rig, "PGU-731")
    sign_off(rig, "PGU-731")
    rig.resume_mode[0] = "pending"
    mark = len(rig.typed)
    release(rig, "PGU-730", RELEASED)
    rig.passes()
    check(about(rig, mark, "audit", "PGU-730") == [f"/resume {sid}"],
          f"resume sent and still open: {about(rig, mark, 'audit', 'PGU-730')}")
    check(rig.sql("SELECT coalesce(outcome, '') FROM ticket_board.ticket_context_restores "
                  "WHERE ticket_id = 'PGU-730' AND role = 'audit' ORDER BY id DESC LIMIT 1;") == "",
          "restore is still open")
    # Hold again before confirmation; then the resume confirms while the ticket is held.
    HOLDS[RELEASED][0](rig, "PGU-730")
    rig.emit_session_start("audit", sid, "resume")
    rig.passes()
    restore_state = rig.sql("SELECT outcome || ':' || coalesce(checkout_state, '') FROM ticket_board.ticket_context_restores "
                            "WHERE ticket_id = 'PGU-730' AND role = 'audit' ORDER BY id DESC LIMIT 1;")
    check(restore_state in ("confirmed:", "confirmed:unproven"),
          f"restore confirmed while held, checkout not yet ready: {restore_state!r}")
    check(rig.sql("SELECT ticket_board.ticket_context_superseded('PGU-730', 'audit');") == "f",
          "no longer superseded after confirm")
    check(rig.sql("SELECT ticket_board.ticket_left_behind('PGU-730', 'audit');") == "t",
          "still left behind while restore checkout is not ready")
    mark2 = len(rig.typed)
    release(rig, "PGU-730", RELEASED)
    settle(rig)
    got = about(rig, mark2, "audit", "PGU-730")
    check(len(got) == 2 and got[0].startswith(f"Board: your saved conversation {sid} for PGU-730 is restored")
          and got[1] == f"PGU-730 -- PGU-730 is active again in Audit{HOLDS[RELEASED][2]}",
          f"finished restore and delivered hand-off: {got}")
    check(queue(rig, "PGU-730") == [], f"nothing left in queue: {queue(rig, 'PGU-730')}")


def held_while_preparing(rig: Rig) -> None:
    """A hold set again while checkout_state = 'preparing' still hands over when the hold ends."""
    attach_sessions(rig, obey=False, prepare_seconds=30.0)
    blockers(rig)
    a, b = "a" * 40, "b" * 40
    rig.heads["audit"] = a
    sid = review(rig, "PGU-740")
    held(rig, "PGU-740", RELEASED)
    review(rig, "PGU-741")
    rig.heads["audit"] = b
    rig.turn_ends("audit")
    sign_off(rig, "PGU-741")
    mark = len(rig.typed)
    release(rig, "PGU-740", RELEASED)
    settle(rig, rounds=3)
    check(any(f"Return HEAD to {a}" in m for m in texts(rig, mark, "audit")),
          f"prepare prompt sent: {texts(rig, mark, 'audit')}")
    check(rig.sql("SELECT coalesce(checkout_state, '') FROM ticket_board.ticket_context_restores "
                  "WHERE ticket_id = 'PGU-740' AND role = 'audit' ORDER BY id DESC LIMIT 1;") == "preparing",
          "checkout is preparing")
    # Hold again while preparing, then return worktree to a and release.
    HOLDS[RELEASED][0](rig, "PGU-740")
    settle(rig, rounds=2)
    check(rig.sql("SELECT ticket_board.ticket_left_behind('PGU-740', 'audit');") == "t",
          "still left behind while preparing")
    rig.heads["audit"] = a
    rig.turn_ends("audit")
    mark2 = len(rig.typed)
    release(rig, "PGU-740", RELEASED)
    settle(rig)
    got = about(rig, mark2, "audit", "PGU-740")
    check(len(got) == 2 and got[0].startswith(f"Board: your saved conversation {sid} for PGU-740 is restored")
          and got[1] == f"PGU-740 -- PGU-740 is active again in Audit{HOLDS[RELEASED][2]}",
          f"finished preparing and delivered hand-off: {got}")
    check(queue(rig, "PGU-740") == [], f"nothing left in queue: {queue(rig, 'PGU-740')}")


def package_sibling_restore(rig: Rig) -> None:
    """A package sibling restored in the same conversation does not supersede its parent ticket."""
    attach_sessions(rig)
    rig.seed("PGU-750", "in_progress", "app")
    settle(rig)
    sid = rig.sql("SELECT coalesce(session_id, '') FROM ticket_board.ticket_role_contexts "
                  "WHERE ticket_id = 'PGU-750' AND role = 'app';")
    check(bool(sid), f"PGU-750 bound to a session: {sid!r}")
    # Pass PGU-750 through its release gate so package sibling PGU-751 continues in the same conversation.
    rig.do("PGU-750", "submit_to_inspection", "app")
    if rig.sql("SELECT state FROM ticket_board.tickets WHERE id = 'PGU-750';") == "inspection":
        rig.do("PGU-750", "inspector_sign_off", "inspector")
    rig.do("PGU-750", "audit_sign_off", "audit", text="Audited.")
    settle(rig)
    rig.seed("PGU-751", "in_progress", "app")
    rig.sql("SET ticket_board.caller_role = 'director'; "
            "UPDATE ticket_board.tickets SET parent_id = 'PGU-750' WHERE id = 'PGU-751';")
    settle(rig)
    sibling_sid = rig.sql("SELECT coalesce(session_id, '') FROM ticket_board.ticket_role_contexts "
                          "WHERE ticket_id = 'PGU-751' AND role = 'app';")
    check(sibling_sid == sid, f"sibling continued in same session {sid!r}, got {sibling_sid!r}")
    # Simulate a provider restart while PGU-751 is open so repair_pass restores PGU-751 in the same session.
    rig.emit_session_start("app", "app-restarted", "startup")
    settle(rig)
    check(rig.sql("SELECT count(*) FROM ticket_board.ticket_context_restores "
                  "WHERE ticket_id = 'PGU-751' AND role = 'app' AND outcome = 'confirmed' "
                  f"AND session_id = '{sid}';") == "1",
          "sibling restored in the same conversation")
    rig.do("PGU-751", "force_move", "director", state="done", assignee="unassigned")
    check(rig.sql("SELECT ticket_board.ticket_context_superseded('PGU-750', 'app');") == "f",
          "sibling restore in same conversation must not supersede PGU-750")
    check(rig.sql("SELECT ticket_board.ticket_left_behind('PGU-750', 'app');") == "f",
          "PGU-750 is not left behind")
    # Return PGU-750 to app: must NOT trigger /resume, and a subsequent hold+release sends one update.
    mark_return = len(rig.typed)
    rig.do("PGU-750", "force_move", "director", state="in_progress", assignee="app")
    settle(rig)
    check(not any(m.startswith("/resume") or m == "/clear" for m in texts(rig, mark_return, "app")),
          f"returning PGU-750 in same conversation must not /resume or /clear: {texts(rig, mark_return, 'app')}")
    held(rig, "PGU-750", RELEASED)
    mark = len(rig.typed)
    release(rig, "PGU-750", RELEASED)
    settle(rig)
    expected_update = (f"PGU-750 -- PGU-750 (in in_progress, that you own) was changed by director: "
                       f"external blocker released ({PERSON}): The key is in place. -- re-read it before continuing.")
    check(about(rig, mark, "app", "PGU-750") == [expected_update],
          f"same conversation gets one update, no /resume or /clear: {rig.typed[mark:]}")
    check(queue(rig, "PGU-750") == [], f"nothing left in queue: {queue(rig, 'PGU-750')}")


def held_again_after_restore(rig: Rig) -> None:
    """Once restored, a later hold with nothing else in between sends an ordinary update, not a second restore."""
    attach_sessions(rig)
    blockers(rig)
    sid = review(rig, "PGU-710")
    held(rig, "PGU-710", RELEASED)
    review(rig, "PGU-711")
    sign_off(rig, "PGU-711")
    mark = len(rig.typed)
    release(rig, "PGU-710", RELEASED)
    settle(rig)
    check_restored_handoff(rig, mark, "audit", "PGU-710", sid, RELEASED)
    held(rig, "PGU-710", RELEASED)
    mark = len(rig.typed)
    release(rig, "PGU-710", RELEASED)
    settle(rig)
    check(about(rig, mark, "audit", "PGU-710") == [f"PGU-710 -- PGU-710 {TOLD[RELEASED]}"],
          f"already back in its own conversation: {rig.typed[mark:]}")


def held_during_second_restore(rig: Rig) -> None:
    """A hold set again during a ticket's second restore: that one, not the finished first, says it is still left."""
    attach_sessions(rig)
    blockers(rig)
    sid = review(rig, "PGU-760")
    held(rig, "PGU-760", RELEASED)
    review(rig, "PGU-761")
    sign_off(rig, "PGU-761")
    mark = len(rig.typed)
    release(rig, "PGU-760", RELEASED)
    settle(rig)
    check_restored_handoff(rig, mark, "audit", "PGU-760", sid, RELEASED)
    held(rig, "PGU-760", RELEASED)
    review(rig, "PGU-762")
    sign_off(rig, "PGU-762")
    rig.resume_mode[0] = "pending"
    mark = len(rig.typed)
    release(rig, "PGU-760", RELEASED)
    rig.passes()
    check(about(rig, mark, "audit", "PGU-760") == [f"/resume {sid}"],
          f"second resume sent and still open: {about(rig, mark, 'audit', 'PGU-760')}")
    HOLDS[RELEASED][0](rig, "PGU-760")
    rig.emit_session_start("audit", sid, "resume")
    rig.passes(2)
    mark = len(rig.typed)
    release(rig, "PGU-760", RELEASED)
    settle(rig)
    got = about(rig, mark, "audit", "PGU-760")
    check(len(got) == 2 and got[0].startswith(f"Board: your saved conversation {sid} for PGU-760 is restored")
          and got[1] == f"PGU-760 -- PGU-760 is active again in Audit{HOLDS[RELEASED][2]}",
          f"finished the second restore and delivered one hand-off: {got}")
    check(queue(rig, "PGU-760") == [], f"nothing left in queue: {queue(rig, 'PGU-760')}")


def upgraded_board(rig: Rig) -> None:
    """The base's board, upgraded while the ticket is held on a pull workflow."""
    attach_sessions(rig)
    blockers(rig)
    sid = review(rig, "PGU-800")
    held(rig, "PGU-800", RELEASED)
    review(rig, "PGU-801")
    sign_off(rig, "PGU-801")
    UPGRADE(rig)
    mark = len(rig.typed)
    release(rig, "PGU-800", RELEASED)
    settle(rig)
    check_restored_handoff(rig, mark, "audit", "PGU-800", sid, RELEASED)


CASES = {case.__name__: (case, workflow) for case, workflow in (
    (done_in_between_1, pull_workflow),
    (done_in_between_2, pull_workflow),
    (still_open_1, pull_workflow),
    (still_open_2, pull_workflow),
    (nothing_in_between, pull_workflow),
    (cannot_restore_mismatch, pull_workflow),
    (cannot_restore_unresumable_runtime, lambda: pull_workflow(audit_runtime="codex")),
    (implementer, pull_workflow),
    (two_held_alternating, pull_workflow),
    (restored_twice_moves_checkout, pull_workflow),
    (held_during_restore_before_confirm, pull_workflow),
    (held_while_preparing, pull_workflow),
    (package_sibling_restore, pull_workflow),
    (held_again_after_restore, pull_workflow),
    (held_during_second_restore, pull_workflow),
    (upgraded_board, pull_workflow),
)}


def same_on_both() -> None:
    """A fresh board and an upgraded one run the same functions: each, by its text."""
    schema = (ROOT / "scripts/ticket_board/schema.sql").read_text()
    migration = (ROOT / "scripts/ticket_board/migrations/pgu1151_syrd1246_pull_released_after_another_ticket.sql").read_text()
    functions = re.findall(r"^CREATE OR REPLACE FUNCTION .*?^\$\$;", migration, re.S | re.M)
    # Some were replaced since (SYRD-1260): the latest migration's is the one both run.
    replaced = {}
    # And ticket_context_status once more (SYRD-1300).
    for name in ("pgu1163_syrd1260_research_keeps_conversation", "pgu1170_syrd1300_restarted_notices"):
        later = (ROOT / f"scripts/ticket_board/migrations/{name}.sql").read_text()
        replaced.update((one.split("(")[0], one)
                        for one in re.findall(r"^CREATE OR REPLACE FUNCTION .*?^\$\$;", later, re.S | re.M))
    functions = [replaced.get(one.split("(")[0], one) for one in functions]
    assert len(functions) == 4 and all(schema.count(one) == 1 for one in functions), len(functions)


def main(names: list[str]) -> int:
    same_on_both()
    names = names or list(CASES)
    with temporary_cluster(prefix="s1246", shutdown="immediate") as cluster, \
            tempfile.TemporaryDirectory(prefix="syrd1246.") as tmp:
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
    print(f"pull_released_after_another_ticket_test: {len(names)} cases passed")
    return 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["--case"]:
        rig_board.build_board = lambda cluster, dbname, before=None: fixture.conninfo(cluster.socket_dir, cluster.port, dbname)
        UPGRADE = lambda rig: rig_board.migrate(rig.admin)  # noqa: E731
        rigs.CASES = {sys.argv[5]: CASES[sys.argv[5]]}
        raise SystemExit(rigs.run_case(sys.argv[5], *sys.argv[2:5]))
    raise SystemExit(fixture_processes.owned_main(lambda: main(sys.argv[1:])))  # SYRD-1270: nothing it starts outlives it
