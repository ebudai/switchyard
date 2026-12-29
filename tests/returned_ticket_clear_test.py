#!/usr/bin/env python3
"""SYRD-1188: a ticket's next round does not start in another ticket's conversation.

A ticket that came back to an ephemeral role was handed over with no `/clear`, also when the role had worked on another
ticket in between, and was then done in that ticket's conversation: every call read it again, and the two could be mixed
up. SYRD-135 had said a later return never clears again. On a board with no pull policy it now does, once, when the
role was handed another ticket since it last had this one. A pull board restores the ticket's own conversation
(SYRD-540), and is left as it was.

On open_ticket_hold_test's rig: production-built boards, the real HTTP server, and one long-lived real listener with the
real pane gate and hook states; only tmux's answers and the typing are stood in for. One case runs on a board this
ticket's base built, upgraded between the other ticket's review and the return.

* a reviewer: round 2 straight after round 1, and with another review in between;
* an implementer: the same, and a question about an earlier ticket;
* news of another ticket is not "in between"; a listener restart, a provider's restart or a provider switch adds no
  second clear;
* a pane relaunched for the returning ticket is not cleared on top, and one the switch left alone is;
* an ended ticket's notice, a pull board, and an upgraded board.
"""

from __future__ import annotations

import io
import json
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
from open_ticket_hold_test import Rig, check, document, fixture, rig_board, temporary_cluster  # noqa: E402
from scripts.ticket_board import notify_listener as nl  # noqa: E402

#: Main's commit this ticket is cut from.
BEFORE = "d968e67e7d77815997a1a74de4a0843e7e18038a"
#: The upgrade, for the case that has one.
UPGRADE = None

A, B = "PGU-700", "PGU-701"
CONFIGURED = ("claude-opus-5-6", "high")
POOL = ["claude-fable-5-2", "claude-opus-5-6", "claude-sonnet-5-6", "claude-haiku-5-5"]


def settle(rig: Rig) -> None:
    """Everything due is delivered, and every turn it started has ended."""
    for _ in range(3):
        rig.passes()
        for role in rig.targets:
            rig.turn_ends(role)


def got(rig: Rig, mark: int, role: str, ticket: str) -> list[str]:
    """Each clear typed into `role`'s pane since `mark`, and each notice naming `ticket`. The "still yours" prompt after
    a turn that resolved nothing is not one: the rig ends turns without verdicts."""
    return [m if m.startswith("/") else ticket for r, m in rig.typed[mark:]
            if r == role and (m.startswith("/") or ticket in m) and " is still yours and " not in m]


def submit(rig: Rig, ticket: str) -> None:
    rig.sql(f"SET ticket_board.caller_role = 'director'; UPDATE ticket_board.tickets SET commit_exempt = true WHERE id = '{ticket}';")
    rig.do(ticket, "submit_to_audit", "app")


def send_back(rig: Rig, ticket: str) -> None:
    rig.do(ticket, "audit_kick_back", "audit", reason="One thing to fix.")


def sign_off(rig: Rig, ticket: str) -> None:
    rig.do(ticket, "audit_sign_off", "audit", text="Audited.")


def round_one(rig: Rig, ticket: str, role: str) -> None:
    """`role` is handed `ticket` for the first time: one clear, then the hand-off. A review comes from an implementer,
    who a kick-back returns it to."""
    mark = len(rig.typed)
    rig.seed(ticket, "in_progress", "app")
    if role == "audit":
        submit(rig, ticket)
    settle(rig)
    check(got(rig, mark, role, ticket) == ["/clear", ticket], f"{ticket}'s first round: {rig.typed[mark:]}")


def move(rig: Rig, ticket: str, state: str, assignee: str) -> None:
    rig.do(ticket, "force_move", "director", state=state, assignee=assignee)


def finish(rig: Rig, ticket: str) -> None:
    """The ticket leaves its implementer's slot, so that the next one starts."""
    move(rig, ticket, "done", "unassigned")
    settle(rig)


def reopen(rig: Rig, ticket: str) -> None:
    move(rig, ticket, "in_progress", "app")


def returns(rig: Rig, ticket: str, role: str, way, expected: list[str], what: str) -> None:
    mark = len(rig.typed)
    way(rig, ticket)
    settle(rig)
    check(got(rig, mark, role, ticket) == expected, f"{what}: {rig.typed[mark:]} {rig.waiting(ticket, role)}")


def reviewer(rig: Rig) -> None:
    round_one(rig, A, "audit")
    send_back(rig, A)
    settle(rig)
    returns(rig, A, "audit", submit, [A], "round 2 straight after round 1 keeps the conversation")
    send_back(rig, A)
    settle(rig)
    finish(rig, A)
    round_one(rig, B, "audit")
    sign_off(rig, B)
    settle(rig)
    finish(rig, B)
    reopen(rig, A)
    settle(rig)
    returns(rig, A, "audit", submit, ["/clear", A], f"round 3, with {B} reviewed in between, starts on a cleared one")
    send_back(rig, A)
    settle(rig)
    returns(rig, A, "audit", submit, [A], f"round 4 straight after round 3 keeps it: the return's clear counts as {A}'s")
    sign_off(rig, A)
    settle(rig)
    finish(rig, A)
    returns(rig, B, "audit", lambda r, t: move(r, t, "audit", "audit"), ["/clear", B],
            f"and {B} coming back after {A} is cleared for too")


def implementer(rig: Rig) -> None:
    round_one(rig, A, "app")
    submit(rig, A)
    settle(rig)
    returns(rig, A, "app", send_back, [A], "rework straight away keeps the conversation")
    finish(rig, A)
    round_one(rig, B, "app")
    finish(rig, B)
    returns(rig, A, "app", reopen, ["/clear", A], f"a round after {B} starts on a cleared one")
    submit(rig, A)
    settle(rig)
    returns(rig, A, "app", send_back, [A], "and the rework straight after that keeps it")
    finish(rig, A)
    returns(rig, B, "app", reopen, ["/clear", B], f"then {B}'s next round is cleared for")


def asked_again(rig: Rig) -> None:
    """A question about an earlier ticket is a hand-off of it: it is not answered in another ticket's conversation."""
    round_one(rig, A, "app")
    move(rig, A, "analysis", "director")
    settle(rig)
    round_one(rig, B, "app")
    finish(rig, B)
    returns(rig, A, "app", lambda r, t: r.do(t, "request_dependency", "director", role="app", reason="Which image?"),
            ["/clear", A], f"asked about {A} after {B}")


def news_only(rig: Rig) -> None:
    """News of another ticket, never handed over, is not "in between"."""
    rig.seed("PGU-900", "analysis", "director")
    round_one(rig, A, "audit")
    rig.in_a_turn("audit")
    rig.seed(B, "audit", "audit")
    rig.passes()
    rig.turn_ends("audit")
    mark = len(rig.typed)
    rig.do(B, "add_comment", "director", text="Look at the second file first.")
    settle(rig)
    check(got(rig, mark, "audit", B) == [B], f"Audit is told of {B}, and not handed it: {rig.typed[mark:]} {rig.waiting(B, 'audit')}")
    rig.do(B, "set_blockers", "director", blocked_by=["PGU-900"], blocked_reason="needs PGU-900")
    settle(rig)
    send_back(rig, A)
    settle(rig)
    returns(rig, A, "audit", submit, [A], f"after only news of {B}, {A}'s round 2 keeps the conversation")


def restarted(rig: Rig) -> None:
    """A new listener, as after a restart or a deploy."""
    old = rig.listener
    rig.listener = nl.TicketBoardNotifyListener(
        conninfo=rig.listener_url, project="pgu", sender=rig.type_into, activity_gate=rig.gate.is_working,
        target_exists=lambda _target: True, submission_witness=lambda *_a: True, poll_seconds=0,
        session_clear_settle_seconds=0, pre_send_recheck_delay_seconds=0)
    rig.listener._wait_for_notification = old._wait_for_notification
    rig.listener.unresolved_turn_grace_seconds = old.unresolved_turn_grace_seconds


def other_review_in_between(rig: Rig) -> None:
    """`A` reviewed and returned, then `B` reviewed: `A` waits with its implementer."""
    round_one(rig, A, "audit")
    send_back(rig, A)
    settle(rig)
    finish(rig, A)
    round_one(rig, B, "audit")
    sign_off(rig, B)
    settle(rig)
    finish(rig, B)
    reopen(rig, A)
    settle(rig)


def listener_restart(rig: Rig) -> None:
    """The listener stops after the clear and before the hand-off: the next one sends no second clear."""
    other_review_in_between(rig)
    mark = len(rig.typed)
    rig.listener.eligibility.hold_for_delivery = lambda *_a: None  # the send is held, after the clear
    submit(rig, A)
    rig.passes()
    check(got(rig, mark, "audit", A) == ["/clear"], f"cleared for {A}, not yet sent: {rig.typed[mark:]} {rig.waiting(A, 'audit')}")
    restarted(rig)
    rig.turn_ends("audit")
    settle(rig)
    check(got(rig, mark, "audit", A) == ["/clear", A], f"one clear and one hand-off across the restart: {rig.typed[mark:]}")


def provider_restart(rig: Rig) -> None:
    """The pane's provider and the listener restart between two rounds: nothing else was handed, so nothing is cleared."""
    round_one(rig, A, "audit")
    send_back(rig, A)
    settle(rig)
    restarted(rig)
    rig.store.write(rig.targets["audit"], "idle", source="claude.SessionStart")
    returns(rig, A, "audit", submit, [A], "round 2 after a restart")


def switch(rig: Rig) -> None:
    """Audit's quota fallback switch, as the board records it once its new pane is up."""
    rig.sql("SELECT ticket_board.record_role_fallback_switch('audit', 1, 'agy', 'gemini-4-neon-low', 'agy', "
            "'gemini-4-neon-low', 'claude', 'claude-opus-5-6', 'high', NULL, clock_timestamp() - interval '1 minute', "
            "'provider_quota_hold', 1, 'ticket_complexity');", rig.listener_url)
    rig.sql("UPDATE ticket_board.role_runtime_assignments SET runtime = 'claude' WHERE role = 'audit';")


def provider_switch(rig: Rig) -> None:
    """A fallback switch moves what is under way with the role, on its new pane; a ticket that had left is not."""
    round_one(rig, A, "audit")
    send_back(rig, A)
    settle(rig)
    switch(rig)
    settle(rig)
    returns(rig, A, "audit", submit, [A], "round 2 after a switch, with nothing in between")
    send_back(rig, A)
    settle(rig)
    finish(rig, A)
    round_one(rig, B, "audit")
    switch(rig)
    mark = len(rig.typed)
    settle(rig)
    check(got(rig, mark, "audit", B) == [B], f"{B}, under way, goes on on the new pane with no clear: {rig.typed[mark:]}")


def switch_while_it_waits(rig: Rig) -> None:
    """With nothing open, the returned ticket is the one the role takes next: it moves with the switch."""
    other_review_in_between(rig)
    mark = len(rig.typed)
    rig.in_a_turn("audit")
    submit(rig, A)
    rig.passes()
    check(got(rig, mark, "audit", A) == [] and rig.waiting(A, "audit") != [], f"{A} is back and still queued: {rig.typed[mark:]}")
    switch(rig)
    rig.turn_ends("audit")
    settle(rig)
    check(got(rig, mark, "audit", A) == [A], f"one hand-off and no clear, on the new pane: {rig.typed[mark:]}")


def switch_with_another_open(rig: Rig) -> None:
    """With another ticket open, that one moves; the returned one is cleared for when its turn comes."""
    round_one(rig, A, "audit")
    send_back(rig, A)
    settle(rig)
    mark = len(rig.typed)
    rig.seed(B, "audit", "audit")  # not through the implementer, whose slot A still holds
    settle(rig)
    check(got(rig, mark, "audit", B) == ["/clear", B], f"{B} is handed over, and stays open: {rig.typed[mark:]}")
    mark = len(rig.typed)
    submit(rig, A)
    settle(rig)
    check(got(rig, mark, "audit", A) == [], f"{A} waits for {B}: {rig.typed[mark:]}")
    switch(rig)
    settle(rig)
    check(got(rig, mark, "audit", B) == [B] and got(rig, mark, "audit", A) == [], f"{B} moves: {rig.typed[mark:]}")
    mark = len(rig.typed)
    sign_off(rig, B)
    settle(rig)
    check(got(rig, mark, "audit", A) == ["/clear", A], f"then {A}, after {B}, on a cleared one: {rig.typed[mark:]}")


def switch_before_it_returns(rig: Rig) -> None:
    """A switch while the ticket is still away moves nothing of it, so its return is cleared for."""
    other_review_in_between(rig)
    switch(rig)
    settle(rig)
    returns(rig, A, "audit", submit, ["/clear", A], "the return after a switch made while it was away")


def relaunches(rig: Rig, refuse: bool = False) -> list[dict]:
    """Complexity, faked where it leaves the listener: what the pane runs, and the relaunch."""
    switches: list[dict] = []
    running = {role: CONFIGURED for role in rig.targets}

    def switcher(**kw):
        switches.append(kw)
        if refuse:
            return {"status": "refused", "transient": False, "pane_killed": False, "detail": "the pane stays as it is"}
        running[kw["role"]] = (kw["model"], kw["effort"])
        return {"status": "applied", **kw}

    clearer = rig.listener.session_clear
    clearer.complexity_switcher = switcher
    clearer.complexity_running_lookup = lambda _gate, role: running[role]
    clearer.complexity_configured_lookup = lambda _role: CONFIGURED
    clearer.complexity_available_models = list(POOL)
    return switches


def returned_at_another_level(rig: Rig, refuse: bool) -> tuple[int, list[dict]]:
    """`A`, `B` in between, then `A`'s rework, rated so that the pane's model no longer suits it."""
    switches = relaunches(rig, refuse)
    round_one(rig, A, "app")
    finish(rig, A)
    round_one(rig, B, "app")
    finish(rig, B)
    check(not switches, f"nothing was rated yet: {switches}")
    rig.do(A, "set_complexity", "director", complexity=1, reason="Small.")
    mark = len(rig.typed)
    reopen(rig, A)
    settle(rig)
    check([s["role"] for s in switches] == ["app"], f"the pane is to be relaunched for {A}: {switches}")
    return mark, switches


def relaunched(rig: Rig) -> None:
    mark, switches = returned_at_another_level(rig, refuse=False)
    check(got(rig, mark, "app", A) == [A], f"a relaunched pane is fresh, and is not cleared on top: {rig.typed[mark:]}")
    submit(rig, A)
    settle(rig)
    returns(rig, A, "app", send_back, [A], f"the relaunch counts as {A}'s conversation: its next round keeps it")
    finish(rig, A)
    returns(rig, B, "app", reopen, [B], f"{B}'s next round relaunches the pane again, so it is not cleared either")
    check(len(switches) == 2, f"one relaunch each way: {switches}")


def relaunch_refused(rig: Rig) -> None:
    mark, switches = returned_at_another_level(rig, refuse=True)
    check(got(rig, mark, "app", A) == ["/clear", A], f"the pane was left alone, so it is cleared: {rig.typed[mark:]}")
    check(len(switches) == 1, f"the return is offered one relaunch, not a second by the first hand-off's path: {switches}")
    rows = rig.sql("SELECT string_agg(coalesce(complexity::text, '-'), ' ' ORDER BY id) FROM "
                   f"ticket_board.ticket_role_sessions WHERE ticket_id = '{A}' AND role = 'app';")
    check(rows.split()[0] == "-" and len(rows.split()) == 2,
          f"the first round's record keeps what it was, and the return has its own: {rows}")


def ended(rig: Rig) -> None:
    """An ended ticket has no next round: its notice is as before, neither cleared for nor dropped."""
    round_one(rig, A, "audit")
    rig.do(A, "request_dependency", "audit", role="ops", reason="Which image?")  # A waits, still Audit's
    settle(rig)
    mark = len(rig.typed)
    rig.seed(B, "audit", "audit")  # not through the implementer, whose slot A still holds
    settle(rig)
    check(got(rig, mark, "audit", B) == ["/clear", B], f"{B} is reviewed in between: {rig.typed[mark:]}")
    sign_off(rig, B)
    settle(rig)
    returns(rig, A, "audit", lambda r, t: move(r, t, "done", "audit"), [A], "a finished ticket's notice")


def pull_board(rig: Rig) -> None:
    """With a pull policy the ticket's own conversation is restored (SYRD-540): neither answer changes there."""
    round_one(rig, A, "audit")
    sign_off(rig, A)
    settle(rig)
    finish(rig, A)
    round_one(rig, B, "audit")

    def answers() -> tuple[str, str, str]:
        stamp = f"SELECT cleared_at::text FROM ticket_board.ticket_role_session_clears WHERE ticket_id = '{A}' AND role = 'audit';"
        before = rig.sql(stamp)
        left = rig.sql(f"SELECT ticket_board.role_session_left_behind('{A}', 'audit');", rig.listener_url)
        recorded = rig.sql(f"SELECT ticket_board.record_role_session_clear('{A}', 'audit');", rig.listener_url)
        return left, recorded, "moved" if rig.sql(stamp) != before else "kept"

    # The policy put in by hand: only whether there is one is read, and the validator wants a whole pull workflow.
    rig.sql("SET session_replication_role = replica; UPDATE ticket_board.workflow_configuration "
            "SET document = jsonb_set(document, '{scheduling}', '{\"mode\": \"pull\"}') WHERE singleton;", rig.admin)
    check(answers() == ("f", "f", "kept"), f"on a pull board: {answers()}")
    rig.sql("UPDATE ticket_board.workflow_configuration SET document = document - 'scheduling' WHERE singleton;", rig.admin)
    check(answers() == ("t", "t", "moved"), "with no pull policy, the same rows say the pane left it, and recording moves them")
    check(answers() == ("f", "f", "kept"), f"once recorded, {A}'s conversation is the pane's: nothing more to record")


def upgraded_board(rig: Rig) -> None:
    """The base's board, upgraded once the other ticket has been reviewed: its rows say what happened."""
    round_one(rig, A, "audit")
    send_back(rig, A)
    settle(rig)
    try:
        returns(rig, A, "audit", submit, [A], "a further round on the old board, which has nothing to ask, is delivered")
    except AssertionError:
        raise
    except Exception as exc:  # the listener's pass itself failed: that is the finding, not a broken test
        check(False, f"the listener cannot deliver a further round on a board from before the change: {exc}")
    send_back(rig, A)
    settle(rig)
    finish(rig, A)
    round_one(rig, B, "audit")
    sign_off(rig, B)
    settle(rig)
    finish(rig, B)
    reopen(rig, A)
    settle(rig)
    UPGRADE(rig)
    returns(rig, A, "audit", submit, ["/clear", A], "the return after the upgrade")


CASES = {case.__name__: (case, workflow) for case, workflow in (
    (reviewer, document), (implementer, lambda: document(ephemeral=("audit", "app"))),
    (asked_again, lambda: document(ephemeral=("audit", "app"))), (news_only, document), (listener_restart, document),
    (provider_restart, document), (provider_switch, document), (switch_while_it_waits, document),
    (switch_with_another_open, document), (switch_before_it_returns, document),
    (relaunched, lambda: document(ephemeral=("audit", "app"))),
    (relaunch_refused, lambda: document(ephemeral=("audit", "app"))), (ended, document), (pull_board, document),
    (upgraded_board, document))}


def tree_at(commit: str, into: Path) -> Path:
    archive = subprocess.run(["git", "-C", str(ROOT), "archive", commit, "scripts", "config", "examples", "tests"],
                             check=True, capture_output=True).stdout
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(into, filter="data")
    return into


def main(names: list[str]) -> int:
    """Each case in a process of its own, on its own copy of a board as production builds it: a pass is mostly waiting."""
    names = names or list(CASES)
    with temporary_cluster(prefix="s1188", shutdown="immediate") as cluster, \
            tempfile.TemporaryDirectory(prefix="syrd1188.") as tmp:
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
        print(run.stdout.strip().splitlines()[-1] if run.returncode == 0 else f"FAILED {name}\n{run.stdout}")
    failed = [name for name, run in zip(names, runs) if run.returncode]
    assert not failed, f"failed: {failed}"
    print(f"returned_ticket_clear_test: {len(names)} cases passed")
    return 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["--case"]:
        # The board is already built: this case's database is a copy of it.
        rig_board.build_board = lambda cluster, dbname, before=None: fixture.conninfo(cluster.socket_dir, cluster.port, dbname)
        UPGRADE = lambda rig: rig_board.migrate(rig.admin)  # noqa: E731
        rigs.CASES = {sys.argv[5]: CASES[sys.argv[5]]}
        raise SystemExit(rigs.run_case(sys.argv[5], *sys.argv[2:5]))
    raise SystemExit(fixture_processes.owned_main(lambda: main(sys.argv[1:])))  # SYRD-1270: nothing it starts outlives it
