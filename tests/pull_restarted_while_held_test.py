#!/usr/bin/env python3
"""SYRD-1257: on a pull board, a reviewer whose provider restarted while its ticket was held is told of the release.

The listener puts a restarted conversation back only for tickets in implementation, and a change notice never starts a
restore. The end of a hold queued such a notice, so it was held (`ticket_context_hold`) for good: the reviewer was never
told. When a hold ends through manual control nothing was queued at all.

On SYRD-1246's rig (a real pull workflow, the real HTTP server and listener, real hook states and pane gate):

* restarted while held, then released, each way a hold can end: one `/resume`, one restored note, one hand-off;
* not restarted: one change notice, as before (none when manual control ends), and no restore -- also when a second
  release comes while the note of the first still stands;
* the listener waits neither for a release being written nor for a conversation row somebody holds, and nor does the
  release, so none of them can deadlock;
* restarted and not held: nothing is typed until a notice about the ticket comes, which restores it (SYRD-1300);
* restarted after the release, before its notice was delivered: restored and handed over too;
* where the conversation cannot be restored: parked, and the Director is told once;
* a ticket that moved on before the listener looked, an implementer, and a role that keeps one conversation get
  nothing new;
* an upgraded board built from this ticket's base commit and migrated while the ticket is held.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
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
from hold_ended_hand_over_test import HOLDS, PERSON, queue, tree_at  # noqa: E402
from open_ticket_hold_test import Rig, check, fixture, rig_board, temporary_cluster  # noqa: E402
from pull_released_after_another_ticket_test import (  # noqa: E402
    RELEASED, TOLD, about, attach_sessions, blockers, check_restored_handoff, held, pull_workflow, release, review,
    settle, sign_off)

#: Main's commit this ticket is cut from.
BEFORE = "15f2f941ad263b4697ddb9bda54b8c08c1bd0154"
MIGRATION = "scripts/ticket_board/migrations/pgu1162_syrd1257_restarted_while_held.sql"
#: The upgrade, for the case that has one.
UPGRADE = None


def restart(rig: Rig, role: str = "audit") -> None:
    """The role's provider starts again: a new session in its pane, where its launch puts it."""
    rig.emit_session_start(role, f"{role}-restarted", "startup")


def note(rig: Rig, ticket: str, role: str = "audit") -> str:
    """What the board left for the listener to look at."""
    return rig.sql(f"SELECT coalesce(to_jsonb(x)->>'hold_ended', '') FROM ticket_board.ticket_role_contexts x "
                   f"WHERE ticket_id = '{ticket}' AND role = '{role}';")


def restores(rig: Rig, ticket: str, role: str = "audit") -> str:
    return rig.sql("SELECT coalesce(string_agg(reason || ':' || coalesce(outcome, 'open'), ' ' ORDER BY id), '') "
                   f"FROM ticket_board.ticket_context_restores WHERE ticket_id = '{ticket}' AND role = '{role}';")


def due(rig: Rig, ticket: str) -> None:
    rig.sql(f"UPDATE ticket_board.ticket_notification_queue SET next_attempt_at = clock_timestamp() WHERE ticket_id = '{ticket}';")


def released(rig: Rig, ticket: str, way: str) -> None:
    """The hold ends, and the listener has looked: a hand-off that waits for the comment to follow is due at once."""
    release(rig, ticket, way)
    rig.passes()
    due(rig, ticket)
    settle(rig)


def ways(part: int) -> list[tuple[int, str]]:
    return [(number, way) for number, way in enumerate(HOLDS) if number % 2 == part]


def restarted_while_held(rig: Rig, part: int) -> None:
    attach_sessions(rig)
    blockers(rig)
    for number, way in ways(part):
        ticket = f"PGU-{100 + number}"
        sid = review(rig, ticket)
        held(rig, ticket, way)
        mark = len(rig.typed)
        restart(rig)
        settle(rig)
        check(about(rig, mark, "audit", ticket) == [], f"{way}: nothing while it is held: {rig.typed[mark:]}")
        mark = len(rig.typed)
        released(rig, ticket, way)
        check_restored_handoff(rig, mark, "audit", ticket, sid, way)
        check(restores(rig, ticket) == "restart:confirmed", f"{way}: one restore: {restores(rig, ticket)}")
        check(note(rig, ticket) == "", f"{way}: nothing left to look at: {note(rig, ticket)}")
        mark = len(rig.typed)
        settle(rig)
        check(about(rig, mark, "audit", ticket) == [], f"{way}: and nothing after it: {rig.typed[mark:]}")
        sign_off(rig, ticket)


def restarted_while_held_1(rig: Rig) -> None:
    restarted_while_held(rig, 0)


def restarted_while_held_2(rig: Rig) -> None:
    restarted_while_held(rig, 1)


def not_restarted(rig: Rig) -> None:
    attach_sessions(rig)
    blockers(rig)
    for number, (way, told) in enumerate(TOLD.items()):
        ticket = f"PGU-{300 + number}"
        review(rig, ticket)
        held(rig, ticket, way)
        mark = len(rig.typed)
        released(rig, ticket, way)
        check(about(rig, mark, "audit", ticket) == ([f"{ticket} -- {ticket} {told}"] if told else []),
              f"{way}: as before: {rig.typed[mark:]}")
        check(queue(rig, ticket) == [] and restores(rig, ticket) == "" and note(rig, ticket) == "",
              f"{way}: no restore, nothing left: {queue(rig, ticket)} {restores(rig, ticket)} {note(rig, ticket)}")
        # A restart after all this is no release: nothing is typed about it.
        mark = len(rig.typed)
        restart(rig)
        settle(rig)
        check(about(rig, mark, "audit", ticket) == [], f"{way}: told once already: {rig.typed[mark:]}")
        sign_off(rig, ticket)


def restarted_not_held(rig: Rig) -> None:
    attach_sessions(rig)
    blockers(rig)
    review(rig, "PGU-320")
    mark = len(rig.typed)
    restart(rig)
    settle(rig)
    check(about(rig, mark, "audit", "PGU-320") == [], f"as before: {rig.typed[mark:]}")
    check(queue(rig, "PGU-320") == [] and restores(rig, "PGU-320") == "" and note(rig, "PGU-320") == "",
          f"nothing recorded: {restores(rig, 'PGU-320')} {note(rig, 'PGU-320')}")


def restarted_before_its_notice_was_delivered(rig: Rig) -> None:
    attach_sessions(rig)
    blockers(rig)
    sid = review(rig, "PGU-330")
    held(rig, "PGU-330", RELEASED)
    rig.in_a_turn("audit")
    mark = len(rig.typed)
    release(rig, "PGU-330", RELEASED)
    rig.passes(2)
    check(about(rig, mark, "audit", "PGU-330") == [] and [row[1] for row in queue(rig, "PGU-330")] == ["ticket_update"],
          f"the notice waits for the busy pane: {rig.typed[mark:]} {queue(rig, 'PGU-330')}")
    restart(rig)
    settle(rig)
    check_restored_handoff(rig, mark, "audit", "PGU-330", sid, RELEASED)


def held_again_before_the_listener_looked(rig: Rig) -> None:
    attach_sessions(rig)
    blockers(rig)
    sid = review(rig, "PGU-340")
    held(rig, "PGU-340", RELEASED)
    restart(rig)
    release(rig, "PGU-340", RELEASED)
    HOLDS[RELEASED][0](rig, "PGU-340")
    mark = len(rig.typed)
    settle(rig)
    check(about(rig, mark, "audit", "PGU-340") == [] and restores(rig, "PGU-340") == "" and note(rig, "PGU-340") == "",
          f"held again: {rig.typed[mark:]} {restores(rig, 'PGU-340')} {note(rig, 'PGU-340')}")
    mark = len(rig.typed)
    released(rig, "PGU-340", RELEASED)
    check_restored_handoff(rig, mark, "audit", "PGU-340", sid, RELEASED)


def told_then_a_comment_restores(rig: Rig) -> None:
    """Once the release's own notice has gone, a later notice still queued does not keep the note: a restart after that is
    no release, so no hand-off; the notice restores the conversation itself (SYRD-1300)."""
    attach_sessions(rig)
    blockers(rig)
    sid = review(rig, "PGU-360")
    held(rig, "PGU-360", RELEASED)
    release(rig, "PGU-360", RELEASED)
    rig.listener.listen_once(max_notifications=rig.listener.delivered_count + 20)
    rig.in_a_turn("audit")
    rig.do("PGU-360", "add_comment", "director", text="One more thing.")
    rig.passes(2)
    check([row[1] for row in queue(rig, "PGU-360")] == ["ticket_update"], f"the comment waits: {queue(rig, 'PGU-360')}")
    check(note(rig, "PGU-360") == "", f"the release was told: {note(rig, 'PGU-360')}")
    mark = len(rig.typed)
    restart(rig)
    settle(rig)
    got = about(rig, mark, "audit", "PGU-360")
    check(restores(rig, "PGU-360") == "restart:confirmed" and len(got) == 3 and got[0] == f"/resume {sid}"
          and got[1].startswith("Board: your saved conversation") and "new comment" in got[2],
          f"the comment, in its own conversation, and no hand-off: {rig.typed[mark:]} {restores(rig, 'PGU-360')}")


def the_hand_off_waits_for_the_comment(rig: Rig) -> None:
    """A cleared wait is usually followed by a comment: the hand-off keeps its half minute (SYRD-797)."""
    attach_sessions(rig)
    blockers(rig)
    sid = review(rig, "PGU-350")
    held(rig, "PGU-350", "wait cleared")
    restart(rig)
    mark = len(rig.typed)
    release(rig, "PGU-350", "wait cleared")
    rig.passes(2)
    left = rig.sql("SELECT kind || ' ' || round(extract(epoch FROM next_attempt_at - clock_timestamp())) FROM "
                   "ticket_board.ticket_notification_queue WHERE ticket_id = 'PGU-350' AND target_role = 'audit';")
    found = re.fullmatch(r"transition (\d+)", left)
    check(bool(found) and 15 <= int(found[1]) <= 30, f"one hand-off, not yet due: {left!r}")
    check(about(rig, mark, "audit", "PGU-350") == [], f"nothing typed yet: {rig.typed[mark:]}")
    due(rig, "PGU-350")
    settle(rig)
    check_restored_handoff(rig, mark, "audit", "PGU-350", sid, "wait cleared")


def released_again_while_the_note_stands(rig: Rig) -> None:
    """Never restarted: an old note alone is no reason to hand the ticket over."""
    attach_sessions(rig)
    blockers(rig)
    review(rig, "PGU-370")
    held(rig, "PGU-370", RELEASED)
    rig.in_a_turn("audit")
    mark = len(rig.typed)
    release(rig, "PGU-370", RELEASED)
    rig.passes(2)
    check(note(rig, "PGU-370") != "", "the note is kept while the notice waits")
    HOLDS[RELEASED][0](rig, "PGU-370")
    release(rig, "PGU-370", RELEASED)
    rig.passes()
    settle(rig)
    got = about(rig, mark, "audit", "PGU-370")
    check(got == [f"PGU-370 -- PGU-370 {TOLD[RELEASED]}"], f"the update, and no hand-off: {rig.typed[mark:]}")
    check(restores(rig, "PGU-370") == "" and note(rig, "PGU-370") == "" and queue(rig, "PGU-370") == [],
          f"nothing left: {restores(rig, 'PGU-370')} {note(rig, 'PGU-370')} {queue(rig, 'PGU-370')}")


def a_noted_release(rig: Rig, ticket: str) -> None:
    """A release the listener has not finished with: the reviewer is busy, so its note stands."""
    attach_sessions(rig)
    blockers(rig)
    review(rig, ticket)
    held(rig, ticket, RELEASED)
    rig.in_a_turn("audit")
    release(rig, ticket, RELEASED)
    rig.passes()
    check(note(rig, ticket) != "", "a note stands")
    HOLDS[RELEASED][0](rig, ticket)


def releasing(rig: Rig, ticket: str) -> psycopg.Connection:
    """The board's own release, as its service runs it, not yet committed. Nothing in it waits more than a few seconds."""
    conn = psycopg.connect(rig.service)
    conn.execute("SET lock_timeout = '5s'")
    conn.execute("SELECT set_config('ticket_board.caller_role', 'director', true)")
    conn.execute("SELECT ticket_board.release_external_blocker(%s, %s, %s, %s::text)", (ticket, PERSON, "Done.", ""))
    return conn


def committed(writer: psycopg.Connection) -> str:
    """What the release raised at its commit, where its hold's end is seen."""
    try:
        writer.commit()
    except psycopg.Error as exc:
        return str(exc).splitlines()[0]
    finally:
        writer.close()
    return ""


def looked(rig: Rig, ticket: str) -> str:
    """The listener's look, as for a restarted pane: what it raised, if it had to wait."""
    with psycopg.connect(rig.listener_url, autocommit=True) as conn:
        conn.execute("SET lock_timeout = '5s'")
        try:
            conn.execute("SELECT ticket_board.settle_hold_ended_context(%s, 'audit', true)", (ticket,))
        except psycopg.Error as exc:
            return str(exc).splitlines()[0]
    return ""


def the_listener_does_not_wait_for_a_release(rig: Rig) -> None:
    a_noted_release(rig, "PGU-380")
    before = note(rig, "PGU-380")
    writer = releasing(rig, "PGU-380")
    said = looked(rig, "PGU-380")
    check(said == "", f"it waited behind the release: {said}")
    check(note(rig, "PGU-380") == before, f"left for the next look: {note(rig, 'PGU-380')}")
    said = committed(writer)
    check(said == "", f"the release failed: {said}")


def nothing_waits_for_a_held_conversation_row(rig: Rig) -> None:
    """A provider switch deletes a conversation's row and then writes more about its ticket, so a release that waited for
    the row would deadlock with it."""
    a_noted_release(rig, "PGU-390")
    before = note(rig, "PGU-390")
    with psycopg.connect(rig.admin) as holder:
        holder.execute("SELECT FROM ticket_board.ticket_role_contexts WHERE ticket_id = 'PGU-390' FOR UPDATE")
        said = looked(rig, "PGU-390")
        check(said == "", f"the listener waited for the row: {said}")
        said = committed(releasing(rig, "PGU-390"))
        check(said == "", f"the release waited for the row: {said}")
    check(rig.sql("SELECT ticket_board.ticket_is_held('PGU-390');") == "f", "released")
    check(note(rig, "PGU-390") == before, f"the row was passed over: {note(rig, 'PGU-390')}")


def parked_and_told(rig: Rig, mark: int, ticket: str, why: str, typed: list[str]) -> None:
    check(about(rig, mark, "audit", ticket) == typed, f"no hand-off: {rig.typed[mark:]}")
    check(rig.sql(f"SELECT ticket_board.ticket_context_parked('{ticket}', 'audit');") == "t", f"parked: {restores(rig, ticket)}")
    director = [m for r, m in rig.typed[mark:] if r == "director" and ticket in m and why in m]
    check(len(director) == 1, f"the Director is told once: {[m for r, m in rig.typed[mark:] if r == 'director']}")
    check(queue(rig, ticket) == [], f"nothing left in queue: {queue(rig, ticket)}")


def cannot_restore_mismatch(rig: Rig) -> None:
    attach_sessions(rig, resume_mode="mismatch")
    blockers(rig)
    sid = review(rig, "PGU-400")
    held(rig, "PGU-400", RELEASED)
    restart(rig)
    mark = len(rig.typed)
    released(rig, "PGU-400", RELEASED)
    parked_and_told(rig, mark, "PGU-400", "could not be restored", [f"/resume {sid}"])


def cannot_restore_moved_worktree(rig: Rig) -> None:
    """It restarts at another commit than its last turn ended at: the conversation is back, the work is not."""
    attach_sessions(rig)
    blockers(rig)
    sid = review(rig, "PGU-405")
    held(rig, "PGU-405", RELEASED)
    rig.heads["audit"] = "c" * 40
    restart(rig)
    mark = len(rig.typed)
    released(rig, "PGU-405", RELEASED)
    parked_and_told(rig, mark, "PGU-405", "its worktree is not at", [f"/resume {sid}"])


def cannot_restore_unresumable_runtime(rig: Rig) -> None:
    attach_sessions(rig)
    blockers(rig)
    rig.seed("PGU-410", "audit", "audit")
    settle(rig)
    check(rig.sql("SELECT state FROM ticket_board.ticket_role_contexts WHERE ticket_id = 'PGU-410';") == "bound", "bound")
    held(rig, "PGU-410", "manual control ended")
    restart(rig)
    mark = len(rig.typed)
    released(rig, "PGU-410", "manual control ended")
    parked_and_told(rig, mark, "PGU-410", "no verified in-session resume", [])


def moved_on_before_the_listener_looked(rig: Rig) -> None:
    """The ticket left the reviewer's stage: the move tells of itself, and the end of the hold adds nothing."""
    attach_sessions(rig)
    blockers(rig)
    review(rig, "PGU-500")
    held(rig, "PGU-500", RELEASED)
    restart(rig)
    mark = len(rig.typed)
    release(rig, "PGU-500", RELEASED)
    rig.do("PGU-500", "force_move", "director", state="in_progress", assignee="app")
    settle(rig)
    check(not [m for m in about(rig, mark, "audit", "PGU-500") if m.startswith("/")], f"no restore for audit: {rig.typed[mark:]}")
    app = about(rig, mark, "app", "PGU-500")
    check(len(app) == 2 and app[0] == "/clear" and "released by" not in app[1], f"the move's own hand-off: {rig.typed[mark:]}")
    check(restores(rig, "PGU-500") == "" and note(rig, "PGU-500") == "",
          f"nothing left: {restores(rig, 'PGU-500')} {note(rig, 'PGU-500')}")


def implementer_is_repaired_as_before(rig: Rig) -> None:
    """The listener repairs an implementer's restart itself: its release is still a change notice."""
    attach_sessions(rig)
    rig.seed("PGU-600", "in_progress", "app")
    settle(rig)
    sid = rig.sql("SELECT session_id FROM ticket_board.ticket_role_contexts WHERE ticket_id = 'PGU-600' AND role = 'app';")
    held(rig, "PGU-600", RELEASED)
    restart(rig, "app")
    rig.in_a_turn("app")
    mark = len(rig.typed)
    release(rig, "PGU-600", RELEASED)
    rig.passes(2)
    check(about(rig, mark, "app", "PGU-600") == [] and note(rig, "PGU-600", "app") == "",
          f"busy, and nothing noted: {rig.typed[mark:]} {note(rig, 'PGU-600', 'app')}")
    settle(rig)
    got = about(rig, mark, "app", "PGU-600")
    check(len(got) == 3 and got[0] == f"/resume {sid}" and got[1].startswith("Board: your saved conversation")
          and got[2] == f"PGU-600 -- PGU-600 (in in_progress, that you own) was changed by director: external blocker "
                        f"released ({PERSON}): The key is in place. -- re-read it before continuing.",
          f"repaired, then told of the change: {got}")


def one_conversation_is_left_alone(rig: Rig) -> None:
    """A role that keeps one conversation has no ticket's own to go back to, whatever an earlier record says."""
    attach_sessions(rig)
    blockers(rig)
    review(rig, "PGU-700")
    held(rig, "PGU-700", RELEASED)
    rig.sql("SET session_replication_role = replica; "
            "UPDATE ticket_board.workflow_roles SET definition = definition || '{\"ephemeral\": false}'::jsonb "
            "WHERE name = 'audit'; "
            "UPDATE ticket_board.workflow_configuration SET document = jsonb_set(document, '{roles}', (SELECT jsonb_agg("
            "CASE WHEN r->>'name' = 'audit' THEN r || '{\"ephemeral\": false}'::jsonb ELSE r END) "
            "FROM jsonb_array_elements(document->'roles') r)) WHERE singleton;", rig.admin)
    restart(rig)
    mark = len(rig.typed)
    released(rig, "PGU-700", RELEASED)
    check(about(rig, mark, "audit", "PGU-700") == [f"PGU-700 -- PGU-700 {TOLD[RELEASED]}"], f"as before: {rig.typed[mark:]}")
    check(restores(rig, "PGU-700") == "" and note(rig, "PGU-700") == "", f"nothing recorded: {note(rig, 'PGU-700')}")


def upgraded_board(rig: Rig) -> None:
    """The base's board, upgraded while the ticket is held and its reviewer has already restarted."""
    attach_sessions(rig)
    blockers(rig)
    sid = review(rig, "PGU-800")
    held(rig, "PGU-800", RELEASED)
    restart(rig)
    settle(rig)
    UPGRADE(rig)
    mark = len(rig.typed)
    released(rig, "PGU-800", RELEASED)
    check_restored_handoff(rig, mark, "audit", "PGU-800", sid, RELEASED)


CASES = {case.__name__: (case, workflow) for case, workflow in (
    (restarted_while_held_1, pull_workflow),
    (restarted_while_held_2, pull_workflow),
    (not_restarted, pull_workflow),
    (restarted_not_held, pull_workflow),
    (restarted_before_its_notice_was_delivered, pull_workflow),
    (held_again_before_the_listener_looked, pull_workflow),
    (told_then_a_comment_restores, pull_workflow),
    (the_hand_off_waits_for_the_comment, pull_workflow),
    (released_again_while_the_note_stands, pull_workflow),
    (the_listener_does_not_wait_for_a_release, pull_workflow),
    (nothing_waits_for_a_held_conversation_row, pull_workflow),
    (cannot_restore_mismatch, pull_workflow),
    (cannot_restore_moved_worktree, pull_workflow),
    (cannot_restore_unresumable_runtime, lambda: pull_workflow(audit_runtime="codex")),
    (moved_on_before_the_listener_looked, pull_workflow),
    (implementer_is_repaired_as_before, pull_workflow),
    (one_conversation_is_left_alone, pull_workflow),
    (upgraded_board, pull_workflow),
)}


def same_on_both() -> None:
    """A fresh board and an upgraded one run the same functions: each, by its text."""
    schema = (ROOT / "scripts/ticket_board/schema.sql").read_text()
    migration = (ROOT / MIGRATION).read_text()
    functions = re.findall(r"^CREATE OR REPLACE FUNCTION .*?^\$\$;", migration, re.S | re.M)
    assert len(functions) == 3 and all(schema.count(one) == 1 for one in functions), len(functions)


def main(names: list[str]) -> int:
    names = names or list(CASES)
    with temporary_cluster(prefix="s1257", shutdown="immediate") as cluster, \
            tempfile.TemporaryDirectory(prefix="syrd1257.") as tmp:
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
    same_on_both()
    print(f"pull_restarted_while_held_test: {len(names)} cases passed")
    return 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["--case"]:
        rig_board.build_board = lambda cluster, dbname, before=None: fixture.conninfo(cluster.socket_dir, cluster.port, dbname)
        UPGRADE = lambda rig: rig_board.migrate(rig.admin)  # noqa: E731
        rigs.CASES = {sys.argv[5]: CASES[sys.argv[5]]}
        raise SystemExit(rigs.run_case(sys.argv[5], *sys.argv[2:5]))
    raise SystemExit(fixture_processes.owned_main(lambda: main(sys.argv[1:])))  # SYRD-1270: nothing it starts outlives it
