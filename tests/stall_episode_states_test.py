#!/usr/bin/env python3
"""SYRD-1125: an open stall episode always has something further to come.

Since SYRD-1105 the owner of an open episode gets no idle nudge, so the episode itself must end in somebody being told.
Two cases did not, found in the review of SYRD-1123: a prompted turn that fails at once, and a Director's hand-back that
starts no turn. Two parts, both on a production-built board:

* `live`: one listener for the whole run, as production has (a restarted one reports old turn ends again, which hid
  this), the real gate, one role per case and all of them at once.
* `states`: every state an open episode can be in, set up on the board, then the clock moved forward pass by pass until
  something happens. A state either gets somebody told, or names what explains its silence, and gets somebody told once
  that is over. `real_panes` does the same with each pass's report read by the real gate: every word the hook may have
  left, over every condition the pane may be in, gone among them.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import live_boundary

live_boundary.isolate()
ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
import runtime_switch_stall_test as stall  # noqa: E402
import fixture_processes  # noqa: E402

GRACE = 600  # the states' grace, in seconds of the given clock
BUSY = 1800
LIVE_GRACE = 8  # the live run's, in real seconds
FAILED: list[str] = []
CHECKS = 0


def check(condition: object, detail: str) -> None:
    """Every state is reported, not only the first that is wrong."""
    global CHECKS
    CHECKS += 1
    if not condition:
        FAILED.append(detail)
        print(f"FAILED CHECK: {detail}", flush=True)


def iso(epoch: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(epoch)) + f".{int(epoch % 1 * 1e6):06d}+00:00"


class Board:
    def __init__(self, fixture, cluster, workflow) -> None:
        from assigned_implementation_queue_test import build_board

        import psycopg

        self.fixture = fixture
        self.admin = build_board(fixture, cluster, ROOT, "board")
        self.app = fixture.TicketBoardApp(
            cluster.root / "frames", cluster.root / "assets", project="pgu", ticket_prefix="PGU",
            database_url=fixture.conninfo(cluster.socket_dir, cluster.port, "board", fixture.SERVICE_ROLE))
        self.server = fixture.TicketBoardServer(("127.0.0.1", 0), self.app, director_notifier=fixture.QuietNotifier())
        fixture.TEST_WRITE_TOKEN = self.server.write_token
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.listener_url = fixture.conninfo(cluster.socket_dir, cluster.port, "board", "ticket_board_listener")
        self.app.apply_workflow(workflow, expected_revision=0, dry_run=False, caller_role="director")
        self.as_admin = psycopg.connect(self.admin, autocommit=True)
        self.as_listener = psycopg.connect(self.listener_url, autocommit=True)

    @staticmethod
    def first(cursor) -> object:
        """The first value of the last statement's answer; a SQL_ASCII board returns text as bytes."""
        row = cursor.fetchone() if cursor.description else None
        value = row[0] if row else None
        return value.decode() if isinstance(value, bytes) else value

    def sql(self, statement: str) -> str:
        value = self.first(self.as_admin.execute(statement))
        return "" if value is None else str(value)

    def listener(self, statement: str, params: tuple = ()):
        return self.first(self.as_listener.execute(statement, params))

    def act(self, ticket: str, action: str, body: dict, caller: str = "director") -> None:
        self.fixture.post_json(self.base, f"/api/tickets/{ticket}/actions/{action}", body, caller=caller)

    def ticket(self, ticket: str, title: str, role: str) -> None:
        self.fixture.seed_postgres_ticket(self.admin, ticket, title=title, state="analysis", assignee="director",
                                          commit_exempt=True)
        self.act(ticket, "route", {"state": "in_progress", "assignee": role})

    def register(self, role: str, runtime: str, target: str, provider) -> None:
        self.sql(f"SELECT generation FROM ticket_board.register_role_runtime('{role}', '{runtime}', '{target}', '/tmp', "
                 f"'/tmp', {provider.pid}, {provider.ticks}, {os.getuid()}, coalesce((SELECT generation FROM "
                 f"ticket_board.role_runtime_assignments WHERE role = '{role}'), 0));")

    def close(self) -> None:
        self.as_admin.close()
        self.as_listener.close()
        self.server.shutdown()
        self.server.server_close()


def live(board: Board, providers: list) -> None:
    """Four owners, one listener: a turn that fails at once, a hand-back nobody takes, an owner who works on, and one
    whose pane disappears during its prompted turn, its hook left saying busy."""
    import codex_capacity_retry_test as c594
    from scripts.ticket_board import notify_listener as nl

    shown = c594.screens()
    roles = {"main": ("PGU-901", "Quick failure"), "app": ("PGU-902", "Deaf hand-back"), "ops": ("PGU-903", "Works on"),
             "perf": ("PGU-904", "Dies mid-turn")}
    targets = {role: f"pgu-{role}:0.0" for role in (*roles, "director")}
    runtimes = {role: "codex" if role == "main" else "claude" for role in targets}  # as the test workflow declares them
    panes = {}
    with tempfile.TemporaryDirectory(prefix="s1125-state.") as state_dir:
        store = nl.PaneHookStateStore(Path(state_dir))
        for role, target in targets.items():
            providers.append(stall.Provider())
            runtime = runtimes[role]
            board.register(role, runtime, target, providers[-1])
            panes[target] = c594.Pane(shown["director" if runtime == "claude" else "recovered"], providers[-1].pid,
                                      providers[-1].started)
            store.write(target, "idle", source=f"{runtime}.Stop", now=time.time() - 3)
        tmux, table = c594.fake_tmux(panes)
        start = time.monotonic()
        sends: list[tuple[float, str, str]] = []
        by_target = {target: role for role, target in targets.items()}
        commented: list[float] = []
        died: list[float] = []

        def told(role: str, ticket: str) -> list[tuple[float, str]]:
            return [(at, message) for at, to, message in sends if to == role and ticket in message]

        def directorctl(target: str, message: str) -> dict:
            role = by_target[target]
            sends.append((round(time.monotonic() - start, 1), role, message))
            if role == "director":
                store.write(target, "busy", source="claude.UserPromptSubmit")
                store.write(target, "idle", source="claude.Stop")
                return {}
            if role == "app" and (len(told("app", "PGU-902")) > 1):
                return {}  # takes the work, and nothing typed after it starts a turn
            store.write(target, "busy", source=f"{runtimes[role]}.UserPromptSubmit")
            if role == "ops" and len(told("ops", "PGU-903")) > 1:
                panes[target].moving = True  # its prompted turn is still going when the run ends
                return {}
            if role == "perf" and len(told("perf", "PGU-904")) > 1:
                died.append(round(time.monotonic() - start, 1))
                del panes[target]
                return {}
            threading.Timer(0.6, lambda: store.write(target, "idle", source=f"{runtimes[role]}.Stop")).start()
            return {}

        gate = nl.PaneActivityGate(
            state_store=store, cursor_position_runner=tmux, capture_pane_runner=tmux, pane_pid_runner=tmux,
            process_table_reader=table, sleeper=lambda _s: None, director_startup_hold_seconds=0,
            stale_codex_busy_hook_seconds=0, role_runtimes=runtimes)
        listener = nl.TicketBoardNotifyListener(
            conninfo=board.listener_url, project="pgu", sender=directorctl, activity_gate=gate.is_working,
            target_exists=lambda target: target in panes, poll_seconds=0, submission_confirm_seconds=0.4,
            submission_poll_seconds=0.05, idle_stall_grace_seconds=1.5)
        listener.unresolved_turn_grace_seconds = LIVE_GRACE
        listener.delivery_submitter = lambda _target: None
        for role, (ticket, title) in roles.items():
            board.ticket(ticket, title, role)

        def escalated(ticket: str) -> list[tuple[float, str]]:
            return [row for row in told("director", ticket) if row[1].startswith("PRIORITY ")]

        while time.monotonic() - start < 5.5 * LIVE_GRACE:
            listener.listen_once(max_notifications=listener.delivered_count + 100)
            if not commented and escalated("PGU-902"):
                board.act("PGU-902", "add_comment", {"text": "Please carry on."})
                commented.append(round(time.monotonic() - start, 1))
            time.sleep(0.2)
    late = 4.0  # a pass, a delivery and its confirmation

    def prompts(role: str, ticket: str) -> list[float]:
        return [at for at, message in told(role, ticket) if "still yours" in message]

    quick, asked = escalated("PGU-901"), prompts("main", "PGU-901")
    gaps = [round(b - a, 1) for a, b in zip(asked, asked[1:])]
    check(len(asked) == 3 and all(LIVE_GRACE - 0.5 <= gap <= LIVE_GRACE + late for gap in gaps),
          f"a prompted turn that fails at once is prompted about again a grace later, three times in all: {asked}")
    check(len(quick) == 1 and asked and quick[0][0] >= asked[-1] and "prompted 3 times" in quick[0][1],
          f"then the Director is told once: {quick}")
    deaf, after = escalated("PGU-902"), [at for at in prompts("app", "PGU-902") if commented and at > commented[0]]
    check(len(deaf) == 2 and len(after) == 1 and commented and after[0] - commented[0] <= LIVE_GRACE + late
          and deaf[1][0] - after[0] <= LIVE_GRACE + late,
          f"a hand-back that starts no turn: one prompt within the grace of it, then the Director once: commented "
          f"{commented}, prompted {after}, told {deaf}")
    check(len(prompts("ops", "PGU-903")) == 1 and told("director", "PGU-903") == [],
          f"an owner whose prompted turn is still going gets nothing extra, nor does the Director: {told('ops', 'PGU-903')}, "
          f"{told('director', 'PGU-903')}")
    gone = escalated("PGU-904")
    check(len(died) == 1 and len(gone) == 1 and LIVE_GRACE - 0.5 <= gone[0][0] - died[0] <= LIVE_GRACE + late
          and "has a pane that is gone or cannot be read since " in gone[0][1],
          f"an owner whose pane disappears during its prompted turn: the Director once, a grace later: died {died}, told {gone}")


class Episode:
    """An open episode of `main` on one ticket, and the listener's passes over it with the clock given."""

    ticket = "PGU-910"

    def __init__(self, board: Board) -> None:
        self.board, self.number = board, 7000

    def comment(self, who: str, after: float) -> None:
        self.board.sql("INSERT INTO ticket_board.ticket_comments (ticket_id, who, text, ts, ts_text, position, source_json) SELECT "
                       f"'{self.ticket}', '{who}', 'Go on.', at, at::text, 9001, '{{\"who\": 1, \"ts\": 1, \"text\": 1}}'::jsonb FROM to_timestamp({self.at + after}) at;")

    def sent(self, kind: str = "unresolved_turn_repair") -> None:
        """A notice reached the pane, now."""
        self.number += 1
        for event in ("enqueue", "listener_claim", "send"):
            self.board.sql(f"SELECT ticket_board.record_notification_trace('{self.ticket}', {self.number}, 'main', "
                           f"'{kind}', '{event}');")

    def start(self, phase_no: int = 1, prompts: int = 1) -> None:
        """An open episode whose owner had `prompts` prompts in the phase, the last one at `self.at`."""
        sql = self.board.sql
        for table in ("ticket_notification_queue", "role_stall_episodes", "turn_continuation_lease", "notification_trace",
                      "reminder_snooze_members", "ticket_comments"):
            sql(f"DELETE FROM ticket_board.{table} WHERE ticket_id = '{self.ticket}';")
        sql(f"UPDATE ticket_board.ticket_notification_state SET current_assignment_at = clock_timestamp() - interval '1 second' "
            f"WHERE ticket_id = '{self.ticket}';")
        sql("INSERT INTO ticket_board.role_stall_episodes (ticket_id, owner_role, ticket_state, ticket_assignee, round_at, "
            "phase, phase_no, phase_started_at, phase_generation, max_attempts, phases, opened_at) SELECT "
            f"'{self.ticket}', 'main', 'in_progress', 'main', current_assignment_at, 'role', {phase_no}, clock_timestamp(), "
            "(SELECT generation FROM ticket_board.role_runtime_assignments WHERE role = 'main'), 3, "
            f"jsonb_build_array(jsonb_build_object('phase_no', {phase_no}, 'recipient', 'main')), clock_timestamp() "
            f"FROM ticket_board.ticket_notification_state WHERE ticket_id = '{self.ticket}';")
        for _ in range(prompts):
            self.sent()
        self.at = float(sql("SELECT extract(epoch FROM clock_timestamp());"))

    def pane(self, state: str | None = "idle", turn: float | None = 1, written: float = 2, **more) -> dict:
        """What the listener reports of the pane; `turn` and `written` in seconds after the last prompt."""
        if state is None:
            return {"state": None, "unreadable_since": iso(self.at + written)}
        return {"state": state, "updated_at": iso(self.at + written), "busy_still": False, "condition": None,
                "turn_started_at": None if turn is None else iso(self.at + turn), **more}

    def queue(self, role: str = "main") -> list[dict]:
        return json.loads(self.board.sql(
            "SELECT coalesce(json_agg(json_build_object('id', id, 'kind', kind, 'reason', payload->>'reason', 'message', "
            f"message, 'payload', payload, 'dead', dead_lettered_at IS NOT NULL) ORDER BY id), '[]')::text FROM "
            f"ticket_board.ticket_notification_queue WHERE ticket_id = '{self.ticket}' AND target_role = '{role}';"))

    def run(self, pane, after: float) -> str:
        """One pass `after` seconds past the last prompt; what is new: an escalation's reason, "prompt", "closed".

        `pane` is what the listener reports of the owner's pane, or a function that reads it at that time."""
        pane = pane(after) if callable(pane) else pane
        before = {row["id"] for role in ("main", "director") for row in self.queue(role) if not row["dead"]}
        self.board.listener("SELECT ticket_board.note_role_stall(%s::jsonb, 3, %s::interval, to_timestamp(%s), %s::interval)",
                      (json.dumps({"main": pane}, ensure_ascii=False), f"{GRACE} seconds", self.at + after, f"{BUSY} seconds"))
        for role in ("director", "main"):
            for row in self.queue(role):
                if row["id"] not in before and not row["dead"]:
                    return row["reason"] if role == "director" else "prompt"
        closed = self.board.sql("SELECT close_reason FROM ticket_board.role_stall_episodes "
                                f"WHERE ticket_id = '{self.ticket}' ORDER BY id DESC LIMIT 1;")
        return f"closed {closed}" if closed else ""

    def next(self, pane, begin: float = 5, end: float = 4 * BUSY) -> tuple[str, float]:
        """The clock moved forward a minute a pass: the first thing that happens, and when; ("silence", end) if none."""
        at = begin
        while at <= end:
            got = self.run(pane, at)
            if got:
                return got, at
            at += 60
        return "silence", end


def states(board: Board) -> None:
    ep = Episode(board)
    board.ticket(ep.ticket, "States", "main")
    sql, ticket = board.sql, ep.ticket

    def within(name: str, got: tuple[str, float], what: str, low: float, high: float) -> None:
        check(got[0] == what and low <= got[1] <= high, f"{name}: expected {what} between {low} and {high} s, got {got}")

    # What the owner's pane may say after its last prompt, and what comes next. No state here may end in silence.
    table = [
        # (state, phase, prompts, pane, what comes next, not before, not after)
        ("the prompted turn ended at once", 1, 1, {}, "prompt", GRACE, GRACE + 65),
        ("the prompted turn ended later", 1, 2, {"written": 900}, "prompt", 900 + GRACE, 900 + GRACE + 65),
        ("the last allowed prompt's turn ended", 1, 3, {}, "attempts_exhausted", 0, 65),
        ("the prompt started no turn", 1, 1, {"turn": -30, "written": -20}, "prompt_unanswered", GRACE, GRACE + 65),
        ("handed back, nothing sent since", 2, 0, {"turn": -30, "written": -20}, "prompt", GRACE, GRACE + 65),
        ("busy on it, nothing moving", 1, 1, {"state": "busy", "busy_still": True}, "busy_no_progress", BUSY, BUSY + 65),
        ("handed back, busy since before", 2, 0, {"state": "busy", "turn": -30, "written": -20, "busy_still": True},
         "busy_no_turn", BUSY, BUSY + 65),
        ("busy with no turn recorded", 2, 0, {"state": "busy", "turn": None, "held": "still"}, "busy_no_turn", BUSY, BUSY + 65),
        ("a question open under a busy hook", 1, 1, {"state": "busy", "held": "question"}, "question_open", BUSY, BUSY + 65),
        ("the pane's state cannot be read", 1, 1, {"state": None, "written": 300}, "pane_unreadable", 300 + GRACE,
         300 + GRACE + 65),
        ("opened on a pane that then moved on", 1, 0, {}, "closed withdrawn", 0, 65),
    ]
    for name, phase, prompts, pane, what, low, high in table:
        ep.start(phase, prompts)
        if phase > 1:
            ep.sent("ticket_update")
        within(name, ep.next(ep.pane(**pane)), what, low, high)

    # The next prompt: counted as an attempt, typed by delivery, and the same text rules as the first.
    ep.start(2, 0)
    ep.next(ep.pane())
    row = ep.queue()[0]
    check(row["kind"] == "unresolved_turn_repair" and f"{ticket} is still yours" in row["message"]
          and "transition it if the work is done" in row["message"] and row["payload"]["attempt"] == 1
          and board.listener("SELECT ticket_board.role_stall_notice_is_current(%s, 'main', %s::jsonb)",
                          (ticket, json.dumps(row["payload"]))) is True,
          f"the prompt says what the owner can do, and delivery types it: {row}")
    check(ep.next(ep.pane(), begin=GRACE + 100) == ("silence", 4 * BUSY) and len(ep.queue()) == 1,
          "one on its way is not joined by another")
    sql(f"DELETE FROM ticket_board.ticket_notification_queue WHERE ticket_id = '{ticket}';")
    sql(f"UPDATE ticket_board.notification_trace SET ts = to_timestamp({ep.at + GRACE + 5}) WHERE ticket_id = '{ticket}' "
        f"AND notification_id = {row['id']};")  # when the given clock says it was made
    dropped = [ep.run(ep.pane(), after) for after in (GRACE + 60, 2 * GRACE, 2 * GRACE + 10)]
    check(dropped == ["", "", "prompt"], f"one dropped before it went is made again a grace after it, not on every pass: {dropped}")

    # A prompt or an escalation whose pane does not exist is a dead letter at once.
    ep.start(1, 1)
    ep.next(ep.pane())
    board.listener("SELECT ticket_board.dead_letter_notification(%s, 'tmux_target_missing')::text", (ep.queue()[0]["id"],))
    got = ep.next(ep.pane(state="busy"))
    within("the prompt could not be delivered", got, "prompt_undeliverable", 0, 65)
    escalation = ep.queue("director")[0]["id"]
    board.listener("SELECT ticket_board.dead_letter_notification(%s, 'tmux_target_missing')::text", (escalation,))
    now = float(sql("SELECT extract(epoch FROM clock_timestamp());")) - ep.at
    again = [ep.run(ep.pane(state="busy"), now + GRACE - 10), ep.queue("director")[0]["dead"],
             ep.run(ep.pane(state="busy"), now + GRACE + 10), ep.queue("director")[0]["dead"], len(ep.queue("director"))]
    check(again == ["", True, "prompt_undeliverable", False, 1],
          f"an escalation the Director's pane was not there for is sent again a grace later: {again}")
    ep.start(1, 1)
    ep.next(ep.pane())
    board.listener("SELECT ticket_board.dead_letter_notification(%s, 'tmux_target_missing')::text", (ep.queue()[0]["id"],))
    ep.sent()
    check(ep.run(ep.pane(state="busy", turn=60, written=60), 120) == "",
          "a prompt that got through after one that did not: the owner is working, nothing is said")

    # The Director hands back after that: the dead letter belongs to the phase before, so the owner gets its prompt.
    ep.start(1, 1)
    ep.next(ep.pane())
    row = ep.queue()[0]
    check(row["payload"]["attempt"] == 2, f"the prompt after the first says it is the second: {row['payload']}")
    board.listener("SELECT ticket_board.dead_letter_notification(%s, 'tmux_target_missing')::text", (row["id"],))
    ep.next(ep.pane())
    row = ep.queue("director")[0]
    board.listener("SELECT ticket_board.record_notification_trace(%s, %s, 'director', 'unresolved_turn', 'send')::text",
                   (ticket, row["id"]))
    sql(f"DELETE FROM ticket_board.ticket_notification_queue WHERE id = {row['id']};")
    ep.comment("director", 1000)
    ep.run(ep.pane(), 1001)
    within("handed back after a prompt that could not be delivered", ep.next(ep.pane(), begin=1010), "prompt", 1000 + GRACE,
           1000 + GRACE + 70)

    # Unread, and what it says is over: withdrawn, whichever reason it had.
    for name, pane, reason, after, then in (
            ("the question was answered and its turn ended", {"state": "busy", "held": "question"}, "question_open",
             {"written": BUSY + 100}, "closed progress"),
            ("the busy pane without a turn went idle", {"state": "busy", "turn": -30, "written": -20, "busy_still": True},
             "busy_no_turn", {"turn": -30, "written": BUSY + 100}, ""),
            ("the pane can be read again, no new turn", {"state": None, "written": 300}, "pane_unreadable",
             {"turn": -30, "written": -20}, "")):
        ep.start(1 if reason != "busy_no_turn" else 2, 1 if reason != "busy_no_turn" else 0)
        if reason == "busy_no_turn":
            ep.sent("ticket_update")
        first = ep.next(ep.pane(**pane))
        got = [ep.run(ep.pane(**after), first[1] + 120), ep.queue("director")]
        check(first[0] == reason and got[1] == [] and (got[0] == then or reason == "busy_no_turn"),
              f"{name}: the unread {reason} is withdrawn: {first}, {got}")

    # Unread, and the idle pane's state written again (Claude's idle prompt): still the Director's to read.
    ep.start(1, 3)
    ep.run(ep.pane(), 10)
    kept = [ep.run(ep.pane(written=70), 90), [row["reason"] for row in ep.queue("director")]]
    check(kept == ["", ["attempts_exhausted"]], f"an escalation is not withdrawn by an idle pane's state written again: {kept}")
    check(ep.run(ep.pane(turn=100, written=101), 120) == "closed progress", "one is, by a turn the owner starts")

    # Told: nothing more to anyone until somebody acts, and each act has its own next step.
    ep.start(1, 3)
    ep.run(ep.pane(), 10)
    row = ep.queue("director")[0]
    board.listener("SELECT ticket_board.record_notification_trace(%s, %s, 'director', 'unresolved_turn', 'send')::text",
                (ticket, row["id"]))
    sql(f"DELETE FROM ticket_board.ticket_notification_queue WHERE ticket_id = '{ticket}';")
    check(ep.next(ep.pane()) == ("silence", 4 * BUSY), "the Director was told: once per phase, and nothing to the owner")
    ep.comment("director", 1000)
    ep.run(ep.pane(), 1001)
    within("the Director handed it back", ep.next(ep.pane(), begin=1010), "prompt", 1000 + GRACE, 1000 + GRACE + 70)

    # What explains the silence: nothing while it lasts, however long, and somebody told once it is over.
    def explained(name: str, pane: dict, hold: str, release: str, after: dict, what: str) -> None:
        ep.start(1, 1)
        sql(hold)
        during = ep.next(ep.pane(**pane))
        sql(release)
        then = ep.next(ep.pane(**after), begin=4 * BUSY + 60, end=6 * BUSY)
        check(during == ("silence", 4 * BUSY) and then[0] == what, f"{name}: during it {during}, after it {then}")

    notice = (f"SELECT ticket_board.enqueue_notification('{ticket}', '%s', 'main', 'm', '{{\"kind\": \"%s\"}}'::jsonb, "
              "'on-its-way');")
    gone = f"DELETE FROM ticket_board.ticket_notification_queue WHERE ticket_id = '{ticket}';"
    explained("working", {"state": "busy"}, "SELECT 1;", "SELECT 1;", {"written": 4 * BUSY}, "prompt")
    explained("stopped on a question its hook reported", {"state": "blocked"}, "SELECT 1;", "SELECT 1;",
              {"written": 4 * BUSY}, "prompt")
    explained("a prompt on its way", {}, notice % (("unresolved_turn_repair",) * 2), gone, {}, "prompt")
    explained("a comment on its way", {}, notice % (("ticket_update",) * 2), gone, {}, "prompt")
    explained("a continuation", {}, "INSERT INTO ticket_board.turn_continuation_lease (ticket_id, owner_role, turn_id, reason, "
              f"expires_at) VALUES ('{ticket}', 'main', 't', 'r', 'infinity');",
              f"DELETE FROM ticket_board.turn_continuation_lease WHERE ticket_id = '{ticket}';", {}, "prompt")
    explained("a provider hold", {}, "INSERT INTO ticket_board.provider_quota_holds (role, runtime, generation, state, evidence, "
              "evidence_at, deadline) SELECT role, runtime, generation, 'held', '{}'::jsonb, clock_timestamp(), "
              "clock_timestamp() + interval '10 days' FROM ticket_board.role_runtime_assignments WHERE role = 'main';",
              "UPDATE ticket_board.provider_quota_holds SET state = 'ended', ended_at = clock_timestamp() WHERE role = 'main';",
              {}, "prompt")
    ep.start(1, 1)
    snoozed = ("SELECT set_config('ticket_board.caller_role', 'director', true); SELECT ticket_board.snooze_reminders("
               f"ARRAY['{ticket}'], clock_timestamp() + interval '5 days', 'r', true);")
    import psycopg

    with psycopg.connect(board.listener_url.replace("ticket_board_listener", board.fixture.SERVICE_ROLE)) as conn:
        for part in snoozed.split("; "):
            conn.execute(part.rstrip(";"))
    during = ep.next(ep.pane())
    sql(f"DELETE FROM ticket_board.reminder_snooze_members WHERE ticket_id = '{ticket}';")
    then = ep.next(ep.pane(), begin=4 * BUSY + 60, end=6 * BUSY)
    check(during == ("silence", 4 * BUSY) and then[0] == "prompt", f"a snooze: during it {during}, after it {then}")
    ep.start(1, 1)
    sql("INSERT INTO ticket_board.execution_leases (role, child, ticket_id, pid, pgid, start_ticks, started_at, deadline, "
        f"deadline_source, state, first_seen_at, last_seen_at, ended_at) VALUES ('main', 'c', '{ticket}', 1, 1, 1, "
        f"to_timestamp({ep.at}), to_timestamp({ep.at + 900}), 'default', 'exited', to_timestamp({ep.at}), "
        f"to_timestamp({ep.at + 900}), to_timestamp({ep.at + 900}));")
    within("a bounded command until 900 s", ep.next(ep.pane()), "prompt", 900 + GRACE, 900 + GRACE + 65)
    sql(f"DELETE FROM ticket_board.execution_leases WHERE ticket_id = '{ticket}';")
    ep.start(1, 3)
    check(ep.next(ep.pane(state="busy")) == ("silence", 4 * BUSY),
          "the turn after the last allowed prompt is still going: the Director is not told it ended")
    # Time the Director paused work for does not count towards a pane's being unreadable.
    ep.start(1, 1)
    sql("INSERT INTO ticket_board.work_pauses (mode, began_at, began_by, reason, ended_at, ended_by) VALUES ('drain', "
        f"to_timestamp({ep.at + 400}), 'director', 'r', to_timestamp({ep.at + 1900}), 'director');")
    within("unreadable since 300 s, work paused from 400 to 1900 s", ep.next(ep.pane(state=None, written=300)),
           "pane_unreadable", 300 + 1500 + GRACE, 300 + 1500 + GRACE + 65)
    sql("DELETE FROM ticket_board.work_pauses;")
    ep.start(1, 1)
    ep.comment("main", 30)
    check(ep.run(ep.pane(), 60) == "closed progress", "an owner who answers ends it, and gets nothing extra")


def real_panes(board: Board) -> None:
    """The walk with every pass's report read by the real gate, on the same clock: what the hook last said, over what the
    pane is. A pane that is gone gets the Director told whatever the hook said; only work or a blocked pane is silent."""
    import codex_capacity_retry_test as c594
    from scripts.ticket_board import notify_listener as nl, stall_episode

    ep, target, shown = Episode(board), "pgu-main:0.0", c594.screens()
    #: (state, source, seconds after the last notice), as the hooks write them.
    words = {
        "nothing": [],
        "idle after a turn": [("busy", "codex.UserPromptSubmit", 1), ("idle", "codex.Stop", 2)],
        "idle since before": [("busy", "codex.UserPromptSubmit", -30), ("idle", "codex.Stop", -20)],
        "busy on it": [("busy", "codex.UserPromptSubmit", 1)],
        "busy since before": [("busy", "codex.UserPromptSubmit", -30)],
        "busy, no turn": [("busy", "codex.PreToolUse", 1)],
        "blocked": [("busy", "codex.UserPromptSubmit", 1), ("blocked", "codex.PermissionRequest", 2)],
    }
    # How the episode stands: (phase, prompts sent in it).
    stands = {"prompted": (1, 1), "handed back": (2, 0), "opened on a busy pane": (1, 0)}

    def expected(stand: str, word: str, pane: str) -> tuple[str, float]:
        """What must come next, and from when."""
        if pane == "gone" or word == "nothing":
            return "pane_unreadable", GRACE
        if word == "blocked":
            return ("closed withdrawn", 0) if stand == "opened on a busy pane" else ("silence", 0)  # SYRD-633's alert
        if word.startswith("idle"):
            if stand == "opened on a busy pane":
                return "closed withdrawn", 0
            return ("prompt_unanswered" if stand == "prompted" and word == "idle since before" else "prompt"), GRACE
        if pane == "moving":
            return ("closed withdrawn", 0) if stand == "opened on a busy pane" else ("silence", 0)
        if stand == "opened on a busy pane":  # within the grace nobody can say it is not working
            return "closed withdrawn", 0
        if pane == "question":
            return "question_open", BUSY
        if word == "busy on it":
            return "busy_no_progress", BUSY
        return ("prompt_unanswered", GRACE) if stand == "prompted" and word == "busy since before" else ("busy_no_turn", BUSY)

    with tempfile.TemporaryDirectory(prefix="s1125-real.") as state_dir:
        store = nl.PaneHookStateStore(Path(state_dir))
        panes: dict = {}
        tmux, table = c594.fake_tmux(panes)
        gate = nl.PaneActivityGate(state_store=store, cursor_position_runner=tmux, capture_pane_runner=tmux,
                                   pane_pid_runner=tmux, process_table_reader=table, sleeper=lambda _s: None)
        gate.role_targets = {"main": target}
        clock = {"now": 0.0}
        gate.wall_time = lambda: clock["now"]

        def put(pane: str) -> None:
            panes.clear()
            if pane != "gone":
                panes[target] = c594.Pane(shown["a question under the error" if pane == "question" else "recovered"], 600,
                                          time.time() - 3600)
                panes[target].moving = pane == "moving"

        def say(word: str) -> None:
            for path in Path(state_dir).iterdir():
                path.unlink()
            for state, source, after in words[word]:
                store.write(target, state, source=source, now=ep.at + after)

        def read(after: float) -> dict:
            clock["now"] = ep.at + after
            return stall_episode.report(gate, GRACE, {"main"})["main"]

        def begin(stand: str, word: str, pane: str) -> None:
            ep.start(*stands[stand])
            if stand != "prompted":
                ep.sent("ticket_update")
            gate._stall_unreadable_since = {}
            say(word)
            put(pane)

        def types() -> bool:
            """Whether delivery, asking with the hook as the gate reads it now, still types the escalation."""
            payload = {**ep.queue("director")[0]["payload"], "owner_hook": stall_episode.owner_hook(gate, "main")}
            return board.listener("SELECT ticket_board.role_stall_notice_is_current(%s, 'director', %s::jsonb)",
                                  (ep.ticket, json.dumps(payload, ensure_ascii=False)))

        for stand in stands:
            for word in words:
                for pane in ("still", "moving", "question", "gone"):
                    begin(stand, word, pane)
                    got, at = ep.next(read)
                    what, since = expected(stand, word, pane)
                    check(got == what and (got == "silence" or since <= at <= since + 130),
                          f"real gate, {stand}, hook says {word}, pane {pane}: expected {what} from {since} s, got {got} at {at} s")
                    if got not in ("silence", "prompt") and not got.startswith("closed"):
                        check(types() is True, f"real gate, {stand}, hook says {word}, pane {pane}: delivery types {got}")

        # The pane goes at each later point: nothing already due to the Director is lost, and nothing else ends in silence.
        for word, pane, reason in (("busy on it", "still", "busy_no_progress"), ("busy, no turn", "still", "busy_no_turn"),
                                   ("busy on it", "question", "question_open")):
            begin("handed back" if reason == "busy_no_turn" else "prompted", word, pane)
            got, at = ep.next(read)
            put("gone")
            kept = [ep.run(read, at + 30), ep.run(read, at + 2 * GRACE), [row["reason"] for row in ep.queue("director")]]
            check(got == reason and kept == ["", "", [reason]] and types() is True,
                  f"an unread {reason} is still the Director's once the pane is gone: {got}, {kept}")
        begin("opened on a busy pane", "busy on it", "still")
        ep.run(read, GRACE + 10)
        opened = ep.run(read, GRACE + 70)
        put("gone")
        got = ep.next(read, begin=GRACE + 130)
        check(opened == "" and got[0] == "pane_unreadable" and 2 * GRACE + 130 <= got[1] <= 2 * GRACE + 200,
              f"an episode opened on a still pane that then goes is not withdrawn: {opened}, {got}")
        begin("opened on a busy pane", "busy on it", "still")
        put("question")
        got = ep.next(read, begin=GRACE + 10)
        check(got[0] == "question_open", f"nor one whose pane then has a question open: {got}")
        # Gone for a pass or two, and back: the owner is working, and nobody is told.
        begin("prompted", "busy on it", "moving")
        said = [ep.run(read, 10)]
        for pane, after in (("gone", 70), ("gone", 130), ("moving", 190), ("gone", 700), ("moving", 1200), ("moving", 1300)):
            put(pane)
            said.append(ep.run(read, after))
        check(set(said) == {""}, f"a pane that could not be read for a pass, and then could: nobody is told: {said}")


def pane_reports() -> None:
    """What the listener says of a pane that cannot be prompted, read by the real gate."""
    import codex_capacity_retry_test as c594
    from scripts.ticket_board import notify_listener as nl, stall_episode

    with tempfile.TemporaryDirectory(prefix="s1125-pane.") as state_dir:
        store, target = nl.PaneHookStateStore(Path(state_dir)), "pgu-main:0.0"
        tmux, table = c594.fake_tmux({target: c594.Pane(c594.screens()["quota"], 600, time.time() - 3600)})
        gate = nl.PaneActivityGate(state_store=store, cursor_position_runner=tmux, capture_pane_runner=tmux,
                                   pane_pid_runner=tmux, process_table_reader=table, sleeper=lambda _s: None)
        gate.role_targets = {"main": target}
        clock = {"now": time.time()}
        gate.wall_time = lambda: clock["now"]
        check(stall_episode.report(gate, 600, set()) == {}, "a pane nobody watches that cannot be read is not reported")
        first = stall_episode.report(gate, 600, {"main", "gone"})
        clock["now"] += 50
        second = stall_episode.report(gate, 600, {"main", "gone"})
        check(first == second and set(first) == {"main", "gone"} and first["main"]["state"] is None
              and first["main"]["unreadable_since"], f"a watched one is, since it was first found so: {first}, {second}")
        store.write(target, "busy", source="codex.PreToolUse", now=clock["now"] - 700)
        got = [stall_episode.report(gate, 600, watched)["main"] for watched in (set(), {"main"})]
        check(got[0]["busy_still"] is False and "held" not in got[0] and got[1].get("held") == "still"
              and got[1]["busy_still"] is False, f"busy with no turn recorded is held only for an open episode: {got}")
        store.write(target, "busy", source="codex.UserPromptSubmit", now=clock["now"] - 700)
        gate._open_prompt_trace = lambda _target: nl.ActivityTrace(True, "open_prompt")
        got = stall_episode.report(gate, 600, {"main"})["main"]
        check(got.get("held") == "question" and got["busy_still"] is False, f"a question open under a busy hook: {got}")
        (Path(state_dir) / "pgu-main_0.0.json").unlink()
        clock["now"] += 50
        third = stall_episode.report(gate, 600, {"main"})["main"]
        check(third["unreadable_since"] != first["main"]["unreadable_since"], f"readable in between, it starts again: {third}")


def parity(cluster, fixture, board: Board) -> None:
    """A board built from schema.sql alone runs the same two functions as an upgraded one."""
    fixture.run(["createdb", "-h", str(cluster.socket_dir), "-p", str(cluster.port), "-U", "postgres", "fresh"])
    fresh = fixture.conninfo(cluster.socket_dir, cluster.port, "fresh")
    fixture.psql(fresh, (ROOT / "scripts/ticket_board/schema.sql").read_text())
    digest = " || ".join(f"md5(pg_get_functiondef('ticket_board.{f}'::regprocedure))" for f in (
        "note_role_stall(jsonb, integer, interval, timestamptz, interval)",
        "role_stall_escalation_stale_reason(jsonb, timestamptz)"))
    check(fixture.psql(fresh, f"SELECT {digest};") == fixture.psql(board.admin, f"SELECT {digest};"),
          "fresh and upgraded boards run the same functions")


def main() -> int:
    for key in [k for k in os.environ if k.startswith(stall.PANE_ENV_PREFIXES)]:
        os.environ.pop(key)
    os.environ["TICKET_BOARD_BOARD_STALL_SECONDS"] = "600"
    from tmux_bus_isolation import isolate_tmux_bus

    isolate_tmux_bus()
    import ticket_board_write_api_test as fixture
    from assigned_implementation_queue_test import workflow
    from temporary_cluster import temporary_cluster

    if sys.argv[1:] == ["--live"]:
        providers: list = []
        try:
            with temporary_cluster(prefix="s1125l", shutdown="immediate") as cluster:
                declared = workflow(ROOT)
                fourth = next(role for role in declared["roles"] if role["name"] == "perf")
                fourth.update(active=True, runtime="claude", target="pgu-perf:0.0")
                next(s for s in declared["stages"] if s["name"] == "in_progress")["owners"].append("perf")
                board = Board(fixture, cluster, declared)
                live(board, providers)
                board.close()
        finally:
            for provider in providers:
                provider.stop()
        print(f"live: {CHECKS - len(FAILED)} of {CHECKS} checks ok")
        return 1 if FAILED else 0
    # The live run waits on the real clock: beside the rest, on a board of its own.
    beside = None if sys.argv[1:] == ["--states"] else subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--live"], stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True)
    try:
        with temporary_cluster(prefix="s1125", shutdown="immediate") as cluster:
            board = Board(fixture, cluster, workflow(ROOT))
            provider = stall.Provider()
            board.register("main", "codex", "pgu-main:0.0", provider)
            states(board)
            real_panes(board)
            parity(cluster, fixture, board)
            board.close()
            provider.stop()
        pane_reports()
    finally:
        print(beside.communicate()[0] if beside else "")  # whatever became of the rest
    check(beside is None or beside.returncode == 0, "the live run, above")
    print(f"stall_episode_states_test: {CHECKS - len(FAILED)} of {CHECKS} checks ok")
    return 1 if FAILED else 0


if __name__ == "__main__":
    # A sub-mode is inside its parent's run; only the suite itself starts one (SYRD-1270).
    raise SystemExit(main() if sys.argv[1:2] == ["--live"] else fixture_processes.owned_main(main))
