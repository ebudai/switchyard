#!/usr/bin/env python3
"""SYRD-1228: while work is paused the Director is not reminded to act on what the pause says to leave.

A production-built board and the real notify listener; only tmux and the panes are stand-ins (as in work_pause_test).
Time is passed by moving every stored instant of the board back by the same amount.

Cases:
* a hand-off made to the Director during a drain reaches them once, saying it can wait, and no later step does; the
  words survive directorctl's cut of a long notice; one delivered after the resume, or made after a past pause, or to
  another role, does not say so;
* every kind of reminder to the Director is held, and an ordinary notice to the Director is not;
* a prompt that the Director's own ticket is unresolved is held, one goes at the resume, and no second one follows it
  after a pause longer than the grace, over several passes; turn ends a grace apart in a pause hold one prompt;
* the clean-up at the resume keeps the newest held prompt of each of the Director's tickets and no other role's;
* the hand-off's clock stood still: nothing extra at the resume, one reminder when its unpaused time is up, also after
  a second pause; the step that goes to the Director about another role's wait is held too.
"""

from __future__ import annotations

import json
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from work_pause_test import RUNTIMES, TARGETS, Pane, fake_tmux

ROOT = Path(__file__).resolve().parents[1]
CHECKS = 0


def check(condition: object, detail: object) -> None:
    global CHECKS
    CHECKS += 1
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")


PAUSED = "Work is paused: this can wait until the resume."


def director_typed(message: str) -> str:
    """`message` as directorctl types it into the Director's pane: its own cutting function, run by bash."""
    source = (ROOT / "scripts/directorctl").read_text()
    limit = next(line for line in source.splitlines() if line.startswith("readonly DIRECTOR_SHORT_PAYLOAD_MAX="))
    start = source.index("normalize_director_payload() {")
    function = source[start:source.index("\n}\n", start) + 3]
    return subprocess.run(["bash", "-c", f'{limit}\n{function}\nnormalize_director_payload "$1"', "cut", message],
                          capture_output=True, text=True, check=True).stdout


def scenario(root: Path) -> None:
    sys.path[:0] = [str(root), str(root / "tests")]
    from tmux_bus_isolation import isolate_tmux_bus

    isolate_tmux_bus()
    import psycopg
    import ticket_board_write_api_test as fixture
    from assigned_implementation_queue_test import build_board, workflow
    from scripts.ticket_board import notify_listener as nl
    from temporary_cluster import temporary_cluster

    assert Path(nl.__file__).resolve().is_relative_to(root.resolve()), nl.__file__
    with temporary_cluster(prefix="s1228", shutdown="immediate") as cluster, \
            tempfile.TemporaryDirectory(prefix="syrd1228-state.") as state_dir:
        admin = build_board(fixture, cluster, root, "board")
        app = fixture.TicketBoardApp(cluster.root / "frames", cluster.root / "assets", project="pgu", ticket_prefix="PGU",
                                     database_url=fixture.conninfo(cluster.socket_dir, cluster.port, "board", fixture.SERVICE_ROLE))
        server = fixture.TicketBoardServer(("127.0.0.1", 0), app, director_notifier=fixture.QuietNotifier(),
                                           write_token="-x" + secrets.token_urlsafe(32))
        fixture.TEST_WRITE_TOKEN = server.write_token
        threading.Thread(target=server.serve_forever, daemon=True).start()
        listener_url = fixture.conninfo(cluster.socket_dir, cluster.port, "board", "ticket_board_listener")
        service_url = fixture.conninfo(cluster.socket_dir, cluster.port, "board", fixture.SERVICE_ROLE)
        document = workflow(root)
        for role in document["roles"]:
            if role["name"] in RUNTIMES:
                role["runtime"] = RUNTIMES[role["name"]]
        app.apply_workflow(document, expected_revision=0, dry_run=False, caller_role="director")

        def sql(statement: str) -> str:
            return fixture.psql(admin, statement).strip()

        def as_role(role: str, statement: str) -> None:
            with psycopg.connect(service_url) as conn:
                conn.execute("SELECT set_config('ticket_board.caller_role', %s, true)", (role,))
                conn.execute(statement)

        def pause() -> None:
            as_role("director", "SELECT ticket_board.pause_work('drain', 'test');")

        def resume() -> None:
            as_role("director", "SELECT ticket_board.resume_work('done');")

        def later(interval: str) -> None:
            """Every instant the reminders are reckoned from, moved back: the same as `interval` going by."""
            back = f"- interval '{interval}'"
            moved = lambda key: (f"jsonb_set(payload, '{{{key}}}', to_jsonb((payload->>'{key}')::timestamptz {back}))")
            sql(f"""
ALTER TABLE ticket_board.ticket_notification_state DISABLE TRIGGER USER;
UPDATE ticket_board.ticket_notification_state SET awaiting_since_at = awaiting_since_at {back},
       awaiting_notified_since_at = awaiting_notified_since_at {back},
       current_assignment_at = current_assignment_at {back};
ALTER TABLE ticket_board.ticket_notification_state ENABLE TRIGGER USER;
ALTER TABLE ticket_board.work_pauses DISABLE TRIGGER USER;
UPDATE ticket_board.work_pauses SET began_at = began_at {back}, ended_at = ended_at {back},
       stop_since = stop_since {back};
ALTER TABLE ticket_board.work_pauses ENABLE TRIGGER USER;
UPDATE ticket_board.ticket_notification_queue SET next_attempt_at = next_attempt_at {back}, created_at = created_at {back};
UPDATE ticket_board.ticket_notification_queue SET payload = {moved('awaiting_since_at')} WHERE kind = 'awaiting_role';
UPDATE ticket_board.ticket_notification_queue SET payload = {moved('expires_at')} WHERE kind = 'awaiting_role';
UPDATE ticket_board.notification_trace SET ts = ts {back};""")

        store = nl.PaneHookStateStore(Path(state_dir))
        panes = {role: Pane(role, 5000 + 10 * i) for i, role in enumerate(TARGETS)}
        tmux, table = fake_tmux(panes)
        for role, target in TARGETS.items():
            store.write(target, "idle", source=f"{RUNTIMES[role]}.Stop", now=time.time() - 3600)
        sends: list[tuple[str, str]] = []

        def sender(target: str, message: str) -> dict:
            sends.append((target, message))
            store.write(target, "busy", source="claude.UserPromptSubmit")
            store.write(target, "idle", source="claude.Stop")
            return {}

        gate = nl.PaneActivityGate(state_store=store, cursor_position_runner=tmux, capture_pane_runner=tmux,
                                   pane_pid_runner=tmux, process_table_reader=table, sleeper=lambda _s: None,
                                   director_startup_hold_seconds=0, role_runtimes=dict(RUNTIMES))
        gate.proc_root = Path(state_dir) / "proc"
        listener = nl.TicketBoardNotifyListener(
            conninfo=listener_url, project="pgu", sender=sender, activity_gate=gate.is_working,
            target_exists=lambda target: target in TARGETS.values(), poll_seconds=0,
            submission_confirm_seconds=0.3, submission_poll_seconds=0.05)
        listener.delivery_submitter = lambda _target: None
        listener._wait_for_notification = lambda _conn: False

        def told(ticket_id: str) -> list[str]:
            """One listener pass; what it typed into the Director's pane about this ticket."""
            start = len(sends)
            listener.listen_once(max_notifications=listener.delivered_count + 20)
            return [m for target, m in sends[start:] if target == TARGETS["director"] and ticket_id in m]

        def ticket(ticket_id: str, state: str, assignee: str, title: str = "") -> None:
            fixture.seed_postgres_ticket(admin, ticket_id, title=title or ticket_id, state=state, assignee=assignee,
                                         commit_exempt=True)

        def steps(ticket_id: str) -> str:
            return sql("SELECT coalesce(string_agg(payload->>'step', ',' ORDER BY (payload->>'step')::int), '') FROM "
                       f"ticket_board.ticket_notification_queue WHERE kind = 'awaiting_role' AND ticket_id = '{ticket_id}' "
                       "AND dead_lettered_at IS NULL;")

        def quiet() -> None:
            listener.listen_once(max_notifications=listener.delivered_count + 20)
            sql("DELETE FROM ticket_board.ticket_notification_queue;")

        # ------------------------------------------------------- a hand-off made during a drain
        long_title = "In a drain the Director is told to start nothing, and still reminded to act on a handoff " * 2
        ticket("PGU-1", "in_progress", "main", long_title)
        quiet()
        pause()
        as_role("main", "SELECT ticket_board.set_awaiting_role('PGU-1', 'director');")
        first = told("PGU-1")
        check(len(first) == 1 and "New handoff." in first[0] and PAUSED in first[0],
              f"the first notice of a hand-off reaches the Director in a pause and says it can wait: {first}")
        cut = director_typed(first[0])
        check(len(first[0]) > 200 and cut.endswith("...") and cut.startswith(f"PGU-1 -- {PAUSED}"),
              f"the words are in what directorctl types of a long notice: {cut!r}")
        later("20 minutes")
        check(told("PGU-1") == [], "no reminder of it goes to the Director while work is paused")
        later("6 hours")
        check(told("PGU-1") == [], "nor after every step's own window has passed")
        check(steps("PGU-1") == "2,3,4", f"they are held, not dropped: {steps('PGU-1')}")

        # ------------------------------------------------------- the Director's own ticket
        ticket("PGU-2", "director_review", "director")
        check(sql("SELECT ticket_board.transition_target_role('director_review', 'director');") == "director",
              "the Director owns this stage")
        sql("DELETE FROM ticket_board.ticket_notification_queue WHERE ticket_id = 'PGU-2';")

        def turn_ends(turn: str, role: str = "director") -> None:
            with psycopg.connect(listener_url, autocommit=True) as conn:
                conn.execute("SELECT ticket_board.notify_unresolved_turn_end(%s::jsonb, clock_timestamp())",
                             (json.dumps({role: turn}),))

        def prompts(ticket_id: str = "PGU-2") -> str:
            return sql("SELECT count(*) FROM ticket_board.ticket_notification_queue WHERE kind = 'unresolved_turn_repair' "
                       f"AND ticket_id = '{ticket_id}' AND dead_lettered_at IS NULL;")

        turn_ends("t1")
        first_prompts = told("PGU-2")
        later("11 minutes")
        check(first_prompts == [] and told("PGU-2") == [],
              f"no unresolved prompt goes to the Director while work is paused: {first_prompts}")
        check(prompts() == "1", f"it is held: {prompts()}")

        # ------------------------------------------------------- the resume
        resume()
        at_resume = told("PGU-2")
        check(len(at_resume) == 1 and "PGU-2 is still yours" in at_resume[0],
              f"one unresolved prompt goes at the resume: {at_resume}")
        turn_ends("t2")  # the turn that prompt woke ends, the ticket still unresolved
        after = [told("PGU-2"), told("PGU-2"), told("PGU-2")]
        check(after == [[], [], []], f"and no second one follows it, though the pause outlasted the grace: {after}")
        check(told("PGU-1") == [], "and no hand-off reminder: its clock did not run during the pause")
        later("6 minutes")
        second = told("PGU-1")
        check(len(second) == 1 and "Handoff remains unresolved." in second[0] and PAUSED not in second[0],
              f"one reminder once five unpaused minutes have passed: {second}")

        # ------------------------------------------------------- a second pause; a wait on another role
        pause()
        later("5 hours")
        check(told("PGU-1") == [], "held again by a second pause")
        resume()
        check(told("PGU-1") == [], "and again nothing is due at its resume")
        later("10 minutes")
        third = told("PGU-1")
        check(len(third) == 1 and "Handoff remains unresolved." in third[0],
              f"the third step goes when fifteen unpaused minutes have passed, both pauses left out: {third}")

        sql("DELETE FROM ticket_board.ticket_notification_queue;")
        ticket("PGU-3", "in_progress", "app")
        quiet()
        pause()
        as_role("app", "SELECT ticket_board.set_awaiting_role('PGU-3', 'main');")
        later("31 minutes")
        check(told("PGU-3") == [], "the step that tells the Director of another role's wait is held too")
        resume()
        check(told("PGU-3") == [], "and is not due at the resume")
        later("31 minutes")
        escalated = told("PGU-3")
        check(len(escalated) == 1 and "escalated to director" in escalated[0] and PAUSED not in escalated[0],
              f"it goes once thirty unpaused minutes have passed: {escalated}")

        # ------------------------------------------------------- the words are true when typed, not when queued
        sql("DELETE FROM ticket_board.ticket_notification_queue;")
        ticket("PGU-4", "in_progress", "app")
        ticket("PGU-5", "in_progress", "ops")
        quiet()
        pause()
        as_role("app", "SELECT ticket_board.set_awaiting_role('PGU-4', 'director');")
        as_role("ops", "SELECT ticket_board.set_awaiting_role('PGU-5', 'main');")
        resume()
        start = len(sends)
        listener.listen_once(max_notifications=listener.delivered_count + 20)
        late = [(target, m) for target, m in sends[start:] if "New handoff." in m]
        check(sorted(target for target, _m in late) == sorted([TARGETS["director"], TARGETS["main"]])
              and not any(PAUSED in m for _target, m in late),
              f"a hand-off queued in a pause and typed after it does not say work is paused, to anyone: {late}")
        ticket("PGU-6", "in_progress", "main")
        quiet()
        as_role("main", "SELECT ticket_board.set_awaiting_role('PGU-6', 'director');")
        fresh = told("PGU-6")
        check(len(fresh) == 1 and PAUSED not in fresh[0], f"nor does one made after a pause has ended: {fresh}")

        # ------------------------------------------------------- each kind of reminder, queued before the pause
        sql("DELETE FROM ticket_board.ticket_notification_queue;")
        reminders = ("unresolved_turn", "idle_reminder", "nudge")
        for kind in reminders + ("ticket_update",):
            sql(f"""SELECT ticket_board.enqueue_notification('PGU-2', '{kind}', 'director', 'PGU-2 queued {kind}',
                    jsonb_build_object('kind', '{kind}', 'id', 'PGU-2', 'target_role', 'director'), 'syrd1228:{kind}');""")
        pause()
        start = len(sends)
        listener.listen_once(max_notifications=listener.delivered_count + 20)
        for kind in reminders:
            row = sql("SELECT coalesce(last_error, '') FROM ticket_board.ticket_notification_queue "
                      f"WHERE dedupe_key = 'syrd1228:{kind}';")
            check(row.startswith("work_paused"), f"a queued {kind} to the Director is held by the pause: {row!r}")
        check(any("PGU-2 queued ticket_update" in m and PAUSED not in m for _target, m in sends[start:]),
              f"an ordinary notice still reaches the Director in a pause, as it was written: {sends[start:]}")
        resume()

        # ------------------------------------------------------- what the clean-up at the resume keeps
        sql("DELETE FROM ticket_board.ticket_notification_queue;")
        ticket("PGU-7", "director_review", "director")
        ticket("PGU-8", "audit", "audit")
        sql("DELETE FROM ticket_board.ticket_notification_queue;")
        later("11 minutes")
        for turn in ("u1", "u2"):  # a grace apart and never typed: two prompts wait for each ticket
            turn_ends(turn)
            turn_ends(turn, "audit")
            later("11 minutes")
        held = [prompts("PGU-2"), prompts("PGU-7"), prompts("PGU-8")]
        check(held == ["2", "2", "2"], f"two prompts wait for two Director tickets and another role's: {held}")
        pause()
        resume()
        kept = [prompts("PGU-2"), prompts("PGU-7"), prompts("PGU-8")]
        check(kept == ["1", "1", "2"],
              f"the newest of each Director ticket is kept, and another role's prompts are left alone: {kept}")

        sql("DELETE FROM ticket_board.ticket_notification_queue;")
        later("11 minutes")
        pause()
        turn_ends("p1")
        later("11 minutes")
        turn_ends("p2")
        check(prompts("PGU-7") == "1", f"turn ends a grace apart in a pause hold one prompt: {prompts('PGU-7')}")
        resume()
        later("11 minutes")
        turn_ends("p3")
        check(prompts("PGU-7") == "2", f"and a grace of unpaused time later it is prompted again: {prompts('PGU-7')}")
        server.shutdown()


def main() -> int:
    scenario(ROOT)
    print(f"{CHECKS} checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
