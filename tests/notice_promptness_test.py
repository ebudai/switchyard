#!/usr/bin/env python3
"""SYRD-1109: a notice reaches its pane when the pane is free, not minutes later.

On 2026-12-23 the User accepted a ticket and the idle Director pane heard nothing for minutes: the listener's rounds took
about 100 s, because each sweep looked at one pane after another, each look sleeping between captures; the pane was free
for 81 s between two tries; and a busy pane's delay doubled up to five minutes.

The sweep cases use the real PaneActivityGate on the real clock. The board cases use a production-built board and the real
listener with its real gate and hook state files; only tmux and directorctl are stood in for. The before-run is main's
code, in a child built from a git archive.
"""

from __future__ import annotations

import io
import json
import logging
import os
import subprocess
import fixture_processes  # SYRD-1252: a child that runs this suite dies with it
import signal
import sys
import tarfile
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BEFORE = "365a26f6f9a44e66346781407b3022b1007c6a03"  # main before SYRD-1109
PANE_ENV_PREFIXES = ("TICKET_BOARD_", "PGU_TICKET_BOARD_", "DIRECTORCTL")
ROLES = ("director", "main", "app", "ops", "audit", "inspector", "perf", "research")
TARGETS = {role: f"pgu-{role}:0.0" for role in ROLES}
CHECKS = 0


def check(condition: object, detail: str) -> None:
    global CHECKS
    assert condition, f"FAILED CHECK: {detail}"
    CHECKS += 1


class Panes:
    """Eight tmux panes showing an idle prompt. `moving` names those whose screen changes at each capture."""

    def __init__(self) -> None:
        self.moving: set[str] = set()
        self.captures = 0

    def tmux(self, argv, **_kwargs):
        target = argv[argv.index("-t") + 1].lstrip("=")
        if argv[1] == "capture-pane":
            self.captures += 1
            drawn = str(self.captures) if target in self.moving else ""
            return subprocess.CompletedProcess(argv, 0, f"  ready {drawn}\n› \n", "")
        if "cursor_x" in argv[-1]:
            return subprocess.CompletedProcess(argv, 0, "2 1 40\n", "")
        return subprocess.CompletedProcess(argv, 0, "700\n" if argv[-1] == "#{pane_pid}" else "0\n", "")


def gate_on(nl, panes: Panes, store):
    gate = nl.PaneActivityGate(state_store=store, cursor_position_runner=panes.tmux, capture_pane_runner=panes.tmux,
                               pane_pid_runner=panes.tmux, process_table_reader=lambda: [(700, 1, 50, 700, 1.0)],
                               role_runtimes={role: "codex" for role in ROLES})
    gate.role_targets = dict(TARGETS)
    return gate


def sweep_cases(nl) -> dict:
    """How long a look at every pane takes, and what it says of each."""
    seen: dict = {}
    panes = Panes()
    panes.moving.add(TARGETS["ops"])
    with tempfile.TemporaryDirectory(prefix="syrd1109-sweep.") as state_dir:
        store = nl.PaneHookStateStore(Path(state_dir))
        for target in TARGETS.values():
            store.write(target, "idle", source="codex.Stop", now=time.time() - 600)
        for name in ("idle_since_by_role", "turn_end_idle_since_by_role"):
            gate = gate_on(nl, panes, store)
            began = time.monotonic()
            idle = getattr(gate, name)(list(ROLES))
            seen[name] = {"seconds": round(time.monotonic() - began, 2), "idle": sorted(idle)}
        began = time.monotonic()
        gate_on(nl, panes, store).pre_send_busy(TARGETS["main"])
        seen["one_look"] = round(time.monotonic() - began, 2)
    return seen


def scenario(root: Path, prefix: str) -> dict:
    for extra in (str(root), str(root / "tests"), str(ROOT / "tests")):
        if extra not in sys.path:
            sys.path.insert(0, extra)
    from tmux_bus_isolation import isolate_tmux_bus

    isolate_tmux_bus()
    import ticket_board_write_api_test as fixture
    from assigned_implementation_queue_test import build_board, workflow
    from scripts.ticket_board import notify_listener as nl
    from temporary_cluster import temporary_cluster

    seen: dict = {"sweep": sweep_cases(nl)}
    director = TARGETS["director"]
    with temporary_cluster(prefix=prefix, shutdown="immediate") as cluster, \
            tempfile.TemporaryDirectory(prefix="syrd1109-state.") as state_dir:
        admin = build_board(fixture, cluster, root, "board")
        app = fixture.TicketBoardApp(cluster.root / "frames", cluster.root / "assets", project="pgu", ticket_prefix="PGU",
                                     database_url=fixture.conninfo(cluster.socket_dir, cluster.port, "board", fixture.SERVICE_ROLE))
        server = fixture.TicketBoardServer(("127.0.0.1", 0), app, director_notifier=fixture.QuietNotifier())
        fixture.TEST_WRITE_TOKEN = server.write_token
        threading.Thread(target=server.serve_forever, daemon=True).start()
        app.apply_workflow(workflow(root), expected_revision=0, dry_run=False, caller_role="director")
        store = nl.PaneHookStateStore(Path(state_dir))
        panes = Panes()
        gate = gate_on(nl, panes, store)
        for target in TARGETS.values():
            store.write(target, "idle", source="codex.Stop", now=time.time() - 600)
        store.write(director, "busy", source="codex.UserPromptSubmit")
        sends: list[tuple[float, str, str]] = []

        def directorctl(target: str, message: str) -> dict:
            sends.append((time.time(), target, message))
            store.write(target, "busy", source="codex.UserPromptSubmit")
            return {}

        def sql(statement: str) -> str:
            return fixture.psql(admin, statement).strip()

        def queued() -> dict:
            return json.loads(sql(
                "SELECT coalesce(json_object_agg(ticket_id, json_build_array(coalesce(last_error, ''), "
                "extract(epoch FROM next_attempt_at - clock_timestamp()))), '{}')::text "
                "FROM ticket_board.ticket_notification_queue WHERE target_role = 'director';"))

        def wait_for(ready, seconds: float) -> bool:
            deadline = time.time() + seconds
            while time.time() < deadline:
                if ready():
                    return True
                time.sleep(0.05)
            return False

        # Another notice for the Director is queued first; then the User accepts a ticket in User Review.
        fixture.seed_postgres_ticket(admin, "PGU-902", title="Other", state="analysis", assignee="director")
        sql("DELETE FROM ticket_board.ticket_notification_queue;")
        fixture.post_json(f"http://127.0.0.1:{server.server_port}", "/api/tickets/PGU-902/actions/add_comment",
                          {"text": "Please look.", "urgent": True}, caller="ops")
        fixture.seed_postgres_ticket(admin, "PGU-901", title="Accepted", state="user_review", assignee="user",
                                     needs_user_signoff=True, commit_exempt=True, needs_audit=False)
        app.perform_workflow_action("PGU-901", "user_sign_off", {}, caller_role="user")
        sql("DELETE FROM ticket_board.ticket_notification_queue WHERE target_role <> 'director' "
            "OR ticket_id NOT IN ('PGU-901', 'PGU-902');")

        listener = nl.TicketBoardNotifyListener(
            conninfo=fixture.conninfo(cluster.socket_dir, cluster.port, "board", "ticket_board_listener"), project="pgu",
            sender=directorctl, activity_gate=gate.is_working, target_exists=lambda _target: True, poll_seconds=30,
            submission_confirm_seconds=0.4, submission_poll_seconds=0.05)
        listener.delivery_submitter = lambda _target: None
        listener.role_targets = dict(TARGETS)
        listener._wait_timeout_seconds = lambda _conn: 30.0  # only a turn end or a NOTIFY may cut a wait short
        waiting: list[float] = []  # when the wait it is in now began
        wait_for_notification = listener._wait_for_notification

        def watched_wait(conn):
            waiting.append(time.monotonic())
            try:
                return wait_for_notification(conn)
            finally:
                waiting.clear()

        listener._wait_for_notification = watched_wait
        runner = threading.Thread(target=listener.listen_once, daemon=True)
        runner.start()

        seen["held"] = wait_for(lambda: [row[0] for row in queued().values()] == ["pane busy"] * 2, 30)
        seen["held_delays"] = sorted(row[1] for row in queued().values())
        # What the old backoff reaches after a handful of tries: due again in five minutes.
        sql("UPDATE ticket_board.ticket_notification_queue SET next_attempt_at = clock_timestamp() + interval '300 seconds';")
        sql(f"NOTIFY {nl.CHANNEL};")  # another round, after which the listener waits its whole 30 s poll
        time.sleep(1)
        seen["waiting"] = wait_for(lambda: waiting and time.monotonic() - waiting[0] > 3, 60)  # the round is over
        seen["sent_while_busy"] = len(sends)
        ended = time.time()
        store.write(director, "idle", source="codex.Stop", now=ended)  # the Stop hook
        seen["arrived"] = wait_for(lambda: sends, 45)
        seen["after_turn_end"] = round(sends[0][0] - ended, 1) if sends else None
        seen["first"] = sends[0][2].split(" ")[0] if sends else None
        time.sleep(2)
        seen["sends"] = [message.split(" ")[0] for _at, _target, message in sends]
        listener.stop_event.set()
        runner.join(60)

        if (root / "scripts/ticket_board/turn_end_wake.py").exists():
            seen.update(wake_cases(nl, gate, store, listener.conninfo))

        # The order the listener claims due notices in: the User's decisions, oldest first, then the rest.
        sql("DELETE FROM ticket_board.ticket_notification_queue;")
        payloads = [("lease", {"kind": "nudge"}), ("hold", {"kind": "ticket_update", "actor": "main"}),
                    ("back", {"kind": "transition", "old_state": "user_review", "new_state": "in_progress"}),
                    ("question", {"kind": "uat_question"}), ("comment", {"kind": "ticket_update", "actor": "user"}),
                    ("relayed", {"kind": "ticket_update", "actor": "user (through the board UI)"}),
                    ("username", {"kind": "ticket_update", "actor": "userland"})]
        for age, (name, payload) in zip(range(len(payloads), 0, -1), payloads):
            sql("INSERT INTO ticket_board.ticket_notification_queue (ticket_id, kind, target_role, message, payload, "
                f"dedupe_key, next_attempt_at) VALUES ('PGU-902', 'ticket_update', 'director', '{name}', "
                f"'{json.dumps(payload)}', '{name}', clock_timestamp() - interval '{age} minutes');")
        sql("INSERT INTO ticket_board.ticket_notification_queue (ticket_id, kind, target_role, message, payload, "
            "dedupe_key, next_attempt_at) VALUES ('PGU-902', 'ticket_update', 'director', 'not due', "
            "'{\"kind\": \"uat_question\"}', 'later', clock_timestamp() + interval '1 hour');")
        import psycopg

        with psycopg.connect(listener.conninfo, autocommit=True) as conn:
            claimed = []
            while row := conn.execute("SELECT message FROM ticket_board.claim_notification()").fetchone():
                claimed.append(listener._decode_text(row[0]))
        seen["claimed"] = claimed
        if (root / "scripts/ticket_board/turn_end_wake.py").exists():
            sql("DELETE FROM ticket_board.ticket_notification_queue;")
            for name, error, age in (("new", None, 0), ("at once", "complexity_switch_retry", 0), ("held now", "pane busy", 0),
                                     ("held before", "pane busy", 60)):
                sql("INSERT INTO ticket_board.ticket_notification_queue (ticket_id, kind, target_role, message, payload, "
                    f"dedupe_key, last_error, next_attempt_at, updated_at) VALUES ('PGU-902', 'ticket_update', 'director', "
                    f"'{name}', '{{}}', '{name}', {'NULL' if error is None else repr(error)}, "
                    f"clock_timestamp() - interval '{age} seconds', clock_timestamp() + interval '1 second' - interval '{age} seconds');")
            with psycopg.connect(listener.conninfo, autocommit=True) as conn:
                listener.activity_hold.begin_pass(conn)
                in_pass = []
                while row := conn.execute("SELECT message FROM ticket_board.claim_notification()").fetchone():
                    in_pass.append(listener._decode_text(row[0]))
            seen["claimed_in_pass"] = sorted(in_pass)
            seen["long_pass"] = long_pass(nl, fixture, admin, gate, store, panes, listener.conninfo, sql)
        definition = ("SELECT md5(pg_get_functiondef('ticket_board.claim_notification(timestamptz, interval)'"
                      "::regprocedure));")
        fixture.run(["createdb", "-h", str(cluster.socket_dir), "-p", str(cluster.port), "-U", "postgres", "fresh"])
        fresh = fixture.conninfo(cluster.socket_dir, cluster.port, "fresh")
        fixture.psql(fresh, (root / "scripts/ticket_board/schema.sql").read_text())
        seen["parity"] = fixture.psql(fresh, definition).strip() == sql(definition)
        server.shutdown()
        server.server_close()
    return seen


def long_pass(nl, fixture, admin: str, gate, store, panes: Panes, conninfo: str, sql) -> dict:
    """Notices held for one long-busy, visibly working pane: more looking than their retry delay lasts."""
    import psycopg
    from scripts.ticket_board import notification_ledger

    target = TARGETS["director"]
    held = 3
    sql("DELETE FROM ticket_board.ticket_notification_queue;")
    for number in range(held):
        fixture.seed_postgres_ticket(admin, f"PGU-{910 + number}", title="T", state="analysis", assignee="director")
    sql("DELETE FROM ticket_board.ticket_notification_queue;")
    for number in range(held):
        sql("INSERT INTO ticket_board.ticket_notification_queue (ticket_id, kind, target_role, message, payload, "
            f"dedupe_key, attempts, last_error) VALUES ('PGU-{910 + number}', 'transition', 'director', "
            f"'PGU-{910 + number} -- T entered Analysis', "
            '\'{"kind": "transition", "old_state": "backlog", "new_state": "analysis"}\', '
            f"'long{number}', 7, 'pane busy');")
    store.write(target, "busy", source="codex.UserPromptSubmit", now=time.time() - 600)
    panes.moving.add(target)  # each look at it takes over a second
    cap, notification_ledger.BUSY_REQUEUE_CAP_SECONDS = notification_ledger.BUSY_REQUEUE_CAP_SECONDS, 0.001  # due again at once
    listener = nl.TicketBoardNotifyListener(conninfo=conninfo, project="pgu", sender=lambda *_a: {},
                                            activity_gate=gate.is_working, target_exists=lambda _target: True)
    listener.role_targets = dict(TARGETS)
    claims: list[int] = []
    claim = listener._claim_notification

    def counted(conn):
        row = claim(conn)
        if row is not None:
            claims.append(row[0])
        return row

    listener._claim_notification = counted
    looks: list[str] = []
    look = gate.is_busy

    def seen_look(target_asked, *args, **kwargs):
        looks.append(target_asked)
        return look(target_asked, *args, **kwargs)

    gate.is_busy = seen_look  # what is_working, the first look, asks
    passes = []
    try:
        with psycopg.connect(conninfo, autocommit=True) as conn:
            for _pass in range(2):
                claims.clear()
                looks.clear()
                worker = threading.Thread(target=listener.process_due_notifications, args=(conn,), daemon=True)
                worker.start()
                worker.join(20)
                ended = not worker.is_alive()
                listener.stop_event.set()
                worker.join(30)
                listener.stop_event.clear()
                passes.append([ended, len(claims), len(set(claims)), len(looks)])
                time.sleep(1.2)  # every hold is due again
    finally:
        notification_ledger.BUSY_REQUEUE_CAP_SECONDS = cap
        panes.moving.discard(target)
        del gate.is_busy
    return {"held": held, "passes": passes}


def wake_cases(nl, gate, store, conninfo: str) -> dict:
    """What a turn end does to a wait."""
    from scripts.ticket_board import turn_end_wake

    seen: dict = {}
    target = TARGETS["director"]
    freed: list[object] = []

    class Quiet:
        def notifies(self, **_kw):
            return iter(())

    def fresh_listener():
        listener = nl.TicketBoardNotifyListener(conninfo=conninfo, project="pgu", sender=lambda *_a: {},
                                                activity_gate=gate.is_working, target_exists=lambda _target: True,
                                                poll_seconds=0)
        listener.role_targets = dict(TARGETS)
        listener._wait_timeout_seconds = lambda _conn: 0.0
        listener.idle_nudges._reset_busy_backoff_for_idle_roles = lambda _conn, idle: freed.append(sorted(idle)) or 0
        return listener

    def waited(listener) -> list:
        freed.clear()
        return [turn_end_wake.wait(listener, Quiet()), *freed]

    # A listener that starts after a turn ended leaves that one to its rounds; a later one is acted on, once.
    store.write(target, "idle", source="codex.Stop", now=time.time() - 60)
    listener = fresh_listener()
    seen["old_turn_end"] = waited(listener)
    store.write(target, "busy", source="codex.UserPromptSubmit")
    seen["busy"] = waited(listener)
    store.write(target, "idle", source="codex.Stop")
    seen["new_turn_end"] = [waited(listener), waited(listener)]
    store.write(target, "idle", source="listener.stale_codex_busy_recovery")  # no turn ended
    seen["not_a_turn_end"] = waited(listener)

    # A round that took long says so.
    log = io.StringIO()
    handler = logging.StreamHandler(log)
    nl.LOGGER.addHandler(handler)
    nl.LOGGER.setLevel(logging.INFO)
    try:
        threshold, turn_end_wake.SLOW_ROUND_SECONDS = turn_end_wake.SLOW_ROUND_SECONDS, 1.0
        listener = fresh_listener()
        turn_end_wake.wait(listener, Quiet())  # the end of one wait is where the next round's time starts
        turn_end_wake.wait(listener, Quiet())
        seen["quick_round_log"] = log.getvalue()
        time.sleep(1.2)  # a round that takes longer than the threshold
        turn_end_wake.wait(listener, Quiet())
        seen["slow_round_log"] = log.getvalue()
        turn_end_wake.SLOW_ROUND_SECONDS = threshold
        seen["slow_round_seconds"] = threshold
    finally:
        nl.LOGGER.removeHandler(handler)
    return seen


def tree_at(commit: str, into: Path) -> Path:
    archive = subprocess.run(["git", "-C", str(ROOT), "archive", commit], check=True, capture_output=True).stdout
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(into, filter="data")
    return into


def main() -> int:
    if len(sys.argv) == 3 and sys.argv[1] == "--scenario":
        print(json.dumps(scenario(Path(sys.argv[2]), "s1109")))
        return 0

    def child(tree: Path) -> dict:
        env = {k: v for k, v in os.environ.items() if not k.startswith(PANE_ENV_PREFIXES)}
        done = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--scenario", str(tree)], preexec_fn=fixture_processes.child_dies_with_this_process(signal.SIGTERM), cwd=tree,
                              env={**env, "PYTHONDONTWRITEBYTECODE": "1"}, text=True, capture_output=True, timeout=600)
        assert done.returncode == 0, f"{tree}: {done.stderr[-4000:]}"
        return json.loads(done.stdout.splitlines()[-1])

    now = child(ROOT)
    look = now["sweep"]["one_look"]
    quiet = sorted(set(ROLES) - {"ops", "director"})  # ops moves; the Director is held at a first look, as before
    for name in ("idle_since_by_role", "turn_end_idle_since_by_role"):
        swept = now["sweep"][name]
        check(swept["idle"] == quiet, f"{name}: each pane keeps its own verdict: {swept}")
        check(1.0 <= look and swept["seconds"] < 3 * look, f"{name}: eight panes take about one look: {swept} / {look}")

    check(now["waiting"], "the listener is inside a long wait when the turn ends")
    check(now["held"] and now["sent_while_busy"] == 0, f"a busy pane holds both notices: {now['held_delays']}")
    check(all(delay <= 15 for delay in now["held_delays"]), f"each tried again within 15 s: {now['held_delays']}")
    check(now["arrived"] and now["after_turn_end"] <= 12, f"delivered when the turn ends: {now['after_turn_end']} s")
    check(now["first"] == "PGU-901" and now["sends"] == ["PGU-901"],
          f"the User's acceptance first, and the pane then busy with it: {now['sends']}")

    check(now["old_turn_end"] == [False] and now["busy"] == [False],
          f"a turn that ended before the listener is left to its rounds: {now['old_turn_end']} {now['busy']}")
    check(now["new_turn_end"] == [[True, ["director"]], [False]],
          f"a turn end frees that role's waiting notices and starts one round: {now['new_turn_end']}")
    check(now["not_a_turn_end"] == [False], f"only a turn end: {now['not_a_turn_end']}")
    check(now["slow_round_seconds"] == 30 and now["quick_round_log"] == "" and "Listener round took 1s" in now["slow_round_log"],
          f"only a slow round is logged: {now['quick_round_log']!r} {now['slow_round_log']!r}")

    check(now["claimed"] == ["back", "question", "comment", "relayed", "lease", "hold", "username"],
          f"the User's decisions first, then the oldest; nothing before it is due: {now['claimed']}")
    check(now["claimed_in_pass"] == ["at once", "held before", "new"],
          f"a pass is not handed what it held for a busy pane; all else as before: {now['claimed_in_pass']}")
    held = now["long_pass"]["held"]
    check(now["long_pass"]["passes"] == [[True, held, held, 1]] * 2,
          f"a pass over held notices ends, takes each once, looks at their pane once; the next again: {now['long_pass']}")
    check(now["parity"], "a fresh schema.sql board installs the same function as the migrated one")

    with tempfile.TemporaryDirectory(prefix="syrd1109-before.") as scratch:
        before = child(tree_at(BEFORE, Path(scratch)))
    for name in ("idle_since_by_role", "turn_end_idle_since_by_role"):
        check(before["sweep"][name]["seconds"] > 6 * before["sweep"]["one_look"]
              and before["sweep"][name]["idle"] == quiet, f"before: {name} looked one after another: {before['sweep']}")
    check(before["held"] and (before["after_turn_end"] is None or before["after_turn_end"] > 15),
          f"before: the turn end waited for the next round: {before['after_turn_end']}")
    check(before["claimed"][0] == "lease", f"before: the oldest alert went first: {before['claimed']}")
    print(f"sweep of 8 panes: {before['sweep']['idle_since_by_role']['seconds']} s -> "
          f"{now['sweep']['idle_since_by_role']['seconds']} s; turn end to notice: {before['after_turn_end'] or 'over 45'} s -> "
          f"{now['after_turn_end']} s")
    print(f"notice_promptness_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
