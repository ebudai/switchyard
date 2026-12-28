#!/usr/bin/env python3
"""SYRD-904: every board serves GET /api/diagnostics, read-only, and says nothing secret.

A production-built board (schema.sql, rbac.sql, the real ticket-board-migrate), the real HTTP server and the real
notify listener with an injected pane check:
* before the listener has said anything, the board answers, the listener is "not running" and no pane is guessed;
* the listener's own pass publishes its health (the wiring in listen_once, not only the module);
* each role's state in words: a pane that is up with no registration says exactly that, and so do a pane that is
  missing, a registered process that is gone, and a registered process with the `--model` it was started with;
* pending notices by why they wait, from the reasons the listener records, with counts, oldest age, next attempt and
  roles; a raw error with a token in it is only `other`; the last delivery; the standing pause; the release;
* nothing secret anywhere in the answer -- no token, notice message, payload or path -- and only known keys;
* what the listener sends is kept only as booleans and a plain model name for roles the board declares;
* only the listener writes its health and only the board service reads the answer;
* the board service's request path opens no file and starts no process (it answers from the database alone);
* a listener that has been silent for a minute reads as not running, and its pane reports are no longer believed;
* schema.sql's copies are the migration's;
* SYRD-916: a listener that cannot publish its health (its grant gone) still completes its pass and delivers, and says
  why; a publish is gated by its interval; a pane check that fails leaves that pane unknown and publishes the rest;
  silence is believed at 50 s and not at 70 s; a dead letter older than a day is not counted; `seen_at` is only for
  panes the listener looked at; the build reported is the one the server started with; and importing the board's
  code starts no process.
"""
from __future__ import annotations

import atexit
import json
import logging
import os
import subprocess
import fixture_processes  # SYRD-1252: the stand-ins are started through it
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

from tmux_bus_isolation import isolate_tmux_bus  # noqa: E402

isolate_tmux_bus()

import psycopg  # noqa: E402

import ticket_board_write_api_test as fixture  # noqa: E402
from router_role_board_test import Board, example  # noqa: E402
from schema_function_drift import assert_no_drift  # noqa: E402
from scripts.ticket_board import board_diagnostics, listener_health  # noqa: E402
from scripts.ticket_board.peer_identity import read_process  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402

CHECKS = 0
SECRET = "syrdr1.pgu.0123456789abcdefSECRET"
MODEL = "claude-test-5-5"
BUILD = "syrd916-build-0123"


def check(condition: object, detail: str) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


def get(board: Board, path: str) -> dict:
    try:
        with urllib.request.urlopen(f"{board.base}{path}", timeout=30) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as exc:  # a board that cannot answer fails a named check, not the suite
        check(False, f"GET {path} answers: {exc.code} {exc.read()[:300]!r}")
        raise


def roles(answer: dict) -> dict:
    return {role["role"]: role for role in answer["roles"]}


def publish(board: Board) -> None:
    board.listener.__dict__.pop("_listener_health", None)  # due at once
    with psycopg.connect(board.listener_url, autocommit=True) as conn:
        check(listener_health.run(board.listener, conn), "the listener published its health")


#: The newest migration this tree ships, as the migrate script orders them (pgu<number>): what a board built from it ran
#: last. Read from the tree, so a later migration does not break this suite (it pinned pgu1065 until SYRD-920 added one).
NEWEST_MIGRATION = max((p.name for p in (ROOT / "scripts" / "ticket_board" / "migrations").glob("pgu*.sql")),
                       key=lambda name: int(name[3:].split("_", 1)[0]))
ALLOWED_KEYS = {
    "available", "project", "ticket_prefix", "generated_at", "roles", "role", "active", "runtime", "target", "state", "pane", "up",
    "process_live", "seen_at", "registration", "registered_at", "generation", "matches_declaration", "model",
    "listener", "running", "pid", "process_started_at", "connected_at", "published_at", "seconds_since_published",
    "build_id", "last_delivery", "at", "kind", "deliveries", "pending", "reason", "count", "oldest_age_seconds",
    "next_attempt_at", "next_attempt_in_seconds", "in_flight", "dead_lettered_last_day", "work_pause", "mode",
    "began_at", "began_by", "stop_since", "release", "started_at", "schema",
    # SYRD-920: holds behind an unsent draft -- a length, an age and a count, never the draft or its tickets.
    "unsent_drafts", "draft_age_seconds", "draft_length", "notices", "director_told",
    # SYRD-924: the project's completed flag, who changed it and when, how much is in work, and the empty spell.
    "completed", "changed_at", "changed_by", "idle_since", "escalated",
    # SYRD-1089: the roles whose pane holds a notice back: a gate reason and its fixed words, never a ticket or a message.
    "held_by_pane", "why",
}


def keys_of(value: object, path: str = "") -> set[str]:
    found: set[str] = set()
    if isinstance(value, dict):
        for key, item in value.items():
            # A pending reason's roles are keyed by role name; those are values, not fields.
            if not path.endswith(".roles{}"):
                found.add(key)
            found |= keys_of(item, f"{path}.{key}" + ("{}" if isinstance(item, dict) else ""))
    elif isinstance(value, list):
        for item in value:
            found |= keys_of(item, path)
    return found


def no_secret(answer: dict, board: Board, label: str) -> None:
    text = json.dumps(answer)
    for needle, what in ((SECRET, "the token in a raw send error"), ("PGU-", "a notice's message or ticket payload"),
                         ("is yours", "a notice's message"), ("/w/", "a registered worktree path"),
                         ("/s/", "a registered session path"), (board.server.write_token, "the board's write token"),
                         ("/home/", "a path into a home")):
        check(needle not in text, f"{label}: no {what} anywhere in the answer")
    extra = keys_of(answer) - ALLOWED_KEYS
    check(not extra, f"{label}: only known fields, none that could carry a secret: {sorted(extra)}")


def test_board(cluster) -> None:
    os.environ["TICKET_BOARD_BUILD_ID"] = BUILD  # the server resolves its build from this as it starts
    try:
        board = Board(cluster, "diagnostics", example(router=False))
    finally:
        os.environ.pop("TICKET_BOARD_BUILD_ID", None)
    # Its role panes' stand-in processes end with this process however a check ends it: a failed check before the
    # last lines left them running, holding the runner's output pipe open (SYRD-924).
    atexit.register(lambda: [sleeper.kill() for sleeper in board.sleepers])
    base = roles(get(board, board_diagnostics.PATH))
    first = get(board, board_diagnostics.PATH)
    check(first["available"] and first["listener"]["running"] is False and first["listener"]["pid"] is None,
          f"before the listener says anything: the board answers, and the listener is not running: {first['listener']}")
    check(base["director"]["state"] == "registered, process unknown" and base["director"]["pane"]["up"] is None,
          f"and no pane is guessed: {base['director']}")
    check(base["user"]["state"] == "inactive" and base["designer"]["state"] == "inactive",
          "a person and an inactive role are inactive")
    no_secret(first, board, "before")

    # The listener's own pass publishes: listen_once runs one pass and stops (max = what it has already delivered).
    board.listener.listen_once(max_notifications=board.listener.delivered_count)
    after_pass = get(board, board_diagnostics.PATH)
    check(after_pass["listener"]["running"] and after_pass["listener"]["pid"] == os.getpid()
          and after_pass["listener"]["connected_at"] and after_pass["listener"]["build_id"],
          f"the listener's own pass published its health: {after_pass['listener']}")

    # A publish is gated: a second pass inside the interval writes nothing; one past it writes again (SYRD-916).
    # (One connection throughout: a new connection publishes at once, by design.)
    with psycopg.connect(board.listener_url, autocommit=True) as conn:
        board.listener.__dict__.pop("_listener_health", None)
        check(listener_health.run(board.listener, conn, now=1000.0), "the first pass on a connection publishes")
        check(listener_health.run(board.listener, conn, now=1001.0) is False,
              "a pass inside the interval publishes nothing")
        check(listener_health.run(board.listener, conn, now=1000.0 + listener_health.INTERVAL + 1),
              "a pass past the interval publishes again")

    # A listener that cannot publish its health keeps delivering (SYRD-916): here its grant is gone.
    board.sql("REVOKE EXECUTE ON FUNCTION ticket_board.note_listener_health(integer, timestamptz, timestamptz, text, "
              "jsonb) FROM ticket_board_listener;")
    published_before = board.sql("SELECT published_at::text FROM ticket_board.listener_health;")
    fixture.seed_postgres_ticket(board.admin, "PGU-950", title="route me", state="analysis", assignee="director")
    routed = board.act("PGU-950", "route", "director", state="in_progress", assignee="main")
    check("ok" in routed, f"PGU-950 routed to main: {routed}")
    warnings: list[str] = []
    handler = logging.Handler()
    handler.emit = lambda record: warnings.append(record.getMessage())
    board.listener.logger.addHandler(handler)
    board.busy.clear()
    board.listener.__dict__.pop("_listener_health", None)  # due at once
    before, error = len(board.sent), ""
    try:
        board.listener.listen_once(max_notifications=board.listener.delivered_count + 1)
    except Exception as exc:  # noqa: BLE001 -- a pass that ends on the publish is the defect this case is about
        error = repr(exc)
    finally:
        board.listener.logger.removeHandler(handler)
    delivered = [target for target, message in board.sent[before:] if "PGU-950" in message]
    check(not error and delivered == ["pgu-main:0.0"],
          f"a listener that cannot publish its health still completes its pass and delivers: {error or board.sent[before:]}")
    check(any("listener health not published" in line and "permission denied" in line for line in warnings)
          and board.sql("SELECT published_at::text FROM ticket_board.listener_health;") == published_before,
          f"and it says why, publishing nothing: {warnings}")
    board.sql("GRANT EXECUTE ON FUNCTION ticket_board.note_listener_health(integer, timestamptz, timestamptz, text, "
              "jsonb) TO ticket_board_listener;")

    # Roles: app's pane is up but never registered; audit's pane is missing and unregistered; ops's registered process
    # is gone; main's registered process was started with --model.
    board.sql("DELETE FROM ticket_board.role_runtime_assignments WHERE role IN ('app', 'audit');")
    ops_pid = int(board.sql("SELECT process_pid FROM ticket_board.role_runtime_assignments WHERE role = 'ops';"))
    for sleeper in board.sleepers:
        if sleeper.pid == ops_pid:
            sleeper.kill()
            sleeper.wait()
    modelled = fixture_processes.standin([sys.executable, "-c", "import time; time.sleep(3600)", "--model", MODEL])
    board.sleepers.append(modelled)
    board.sql(f"UPDATE ticket_board.role_runtime_assignments SET process_pid = {modelled.pid}, "
              f"process_start_time = {read_process(modelled.pid).start_time} WHERE role = 'main';")
    board.listener.target_exists = lambda target: target not in ("pgu-audit:0.0", "pgu-inspector-2:0.0")

    # Pending notices, one per reason the listener records, plus a raw send error with a token in it.
    board.sql("DELETE FROM ticket_board.ticket_notification_queue;")  # only what this case puts there
    for number, (role, error) in enumerate((("app", "role_runtime_unassigned"), ("ops", "work_paused: pause 1"),
                                            ("main", "provider_quota_hold until 2026-11-28T20:00:00+00:00"),
                                            ("inspector", f"tmux said: Authorization Bearer {SECRET}"),
                                            ("app", "role_runtime_unassigned"), ("director", None)), start=1):
        ticket = f"PGU-{900 + number}"
        fixture.seed_postgres_ticket(board.admin, ticket, title=f"{role} work", state="in_progress", assignee="main")
        board.sql("DELETE FROM ticket_board.ticket_notification_queue WHERE ticket_id = '" + ticket + "';")
        last_error = "NULL" if error is None else "'" + error + "'"
        board.sql("INSERT INTO ticket_board.ticket_notification_queue (ticket_id, kind, target_role, message, payload, "
                  f"dedupe_key, attempts, last_error, next_attempt_at, created_at) VALUES ('{ticket}', 'transition', "
                  f"'{role}', '{ticket} is yours', jsonb_build_object('id', '{ticket}', 'secret', '{SECRET}'), "
                  f"'syrd904:{number}', {number}, {last_error}, clock_timestamp() + interval '{number} minutes', "
                  f"clock_timestamp() - interval '{10 * number} minutes');")
    fixture.seed_postgres_ticket(board.admin, "PGU-911", title="claimed", state="in_progress", assignee="main")
    fixture.seed_postgres_ticket(board.admin, "PGU-912", title="dead", state="in_progress", assignee="main")
    board.sql("DELETE FROM ticket_board.ticket_notification_queue WHERE ticket_id IN ('PGU-911', 'PGU-912');")
    board.sql("INSERT INTO ticket_board.ticket_notification_queue (ticket_id, kind, target_role, message, payload, "
              "dedupe_key, attempts, claimed_at, last_error) VALUES ('PGU-911', 'transition', 'main', 'PGU-911 is yours', "
              "'{}'::jsonb, 'syrd904:claimed', 1, clock_timestamp(), 'pane busy');")
    board.sql("INSERT INTO ticket_board.ticket_notification_queue (ticket_id, kind, target_role, message, payload, "
              "dedupe_key, attempts, dead_lettered_at, terminal_reason, last_error) VALUES ('PGU-912', 'transition', "
              "'main', 'PGU-912 is yours', '{}'::jsonb, 'syrd904:dead', 9, clock_timestamp() - interval '1 hour', "
              "'tmux_target_missing', 'tmux_target_missing');")
    fixture.seed_postgres_ticket(board.admin, "PGU-913", title="old dead", state="in_progress", assignee="main")
    board.sql("DELETE FROM ticket_board.ticket_notification_queue WHERE ticket_id = 'PGU-913';")
    board.sql("INSERT INTO ticket_board.ticket_notification_queue (ticket_id, kind, target_role, message, payload, "
              "dedupe_key, attempts, dead_lettered_at, terminal_reason, last_error) VALUES ('PGU-913', 'transition', "
              "'main', 'PGU-913 is yours', '{}'::jsonb, 'syrd916:old-dead', 9, clock_timestamp() - interval '2 days', "
              "'tmux_target_missing', 'tmux_target_missing');")  # outside the day: not counted (SYRD-916)
    board.sql("DELETE FROM ticket_board.notification_trace WHERE event IN ('send', 'send_unconfirmed');")
    board.sql("INSERT INTO ticket_board.notification_trace (ts, ticket_id, target_role, kind, event) "
              "VALUES (clock_timestamp() - interval '30 minutes', 'PGU-902', 'ops', 'nudge', 'send_unconfirmed');")
    board.sql("INSERT INTO ticket_board.work_pauses (mode, began_by, reason, ended_at, ended_by, end_reason) VALUES "
              "('stop', 'director', 'an old stop', clock_timestamp() - interval '1 day', 'director', 'done');")
    board.sql("UPDATE ticket_board.role_runtime_assignments SET actual_target = 'pgu-inspector-2:0.0' "
              "WHERE role = 'inspector';")
    board.sql("INSERT INTO ticket_board.notification_trace (ts, ticket_id, target_role, kind, event) "
              "VALUES (clock_timestamp() - interval '3 minutes', 'PGU-901', 'app', 'transition', 'send');")
    board.sql("INSERT INTO ticket_board.work_pauses (mode, began_by, reason) VALUES ('drain', 'director', 'host reboot');")
    publish(board)
    answer = get(board, board_diagnostics.PATH)
    by_role = roles(answer)
    check(by_role["app"]["state"] == "pane up, not registered" and by_role["app"]["registration"] is None
          and by_role["app"]["pane"]["up"] is True,
          f"a role whose pane is up but not registered says exactly that: {by_role['app']}")
    check(by_role["audit"]["state"] == "no pane, not registered" and by_role["audit"]["pane"]["up"] is False,
          f"a role with no pane and no registration says that: {by_role['audit']}")
    check(by_role["ops"]["state"] == "registered, process gone" and by_role["ops"]["pane"]["process_live"] is False,
          f"a registered process that has gone says that: {by_role['ops']}")
    check(by_role["main"]["state"] == "registered" and by_role["main"]["model"] == MODEL
          and by_role["main"]["registration"]["runtime"] == "codex"
          and by_role["main"]["registration"]["matches_declaration"] is True
          and by_role["main"]["registration"]["registered_at"],
          f"a registered role: its runtime, since when, and the --model its process was started with: {by_role['main']}")
    check(by_role["inspector"]["state"] == "registered" and by_role["inspector"]["pane"]["up"] is False
          and by_role["inspector"]["registration"]["matches_declaration"] is False
          and by_role["inspector"]["registration"]["target"] == "pgu-inspector-2:0.0",
          f"a registration at another target: its pane is looked for there, and it does not match: {by_role['inspector']}")
    check(by_role["director"]["state"] == "registered" and by_role["director"]["model"] is None,
          f"a process started with no --model runs its runtime's default: model null: {by_role['director']}")

    check(by_role["app"]["pane"]["seen_at"] == answer["listener"]["published_at"]
          and by_role["user"]["pane"]["seen_at"] is None,
          "a pane is seen when the listener last published; a role it does not look at was never seen")
    pending = {entry["reason"]: entry for entry in answer["deliveries"]["pending"]}
    check(set(pending) == {"role_runtime_unassigned", "work_paused", "provider_quota_hold", "other", "queued"},
          f"pending notices by why they wait, from the listener's own reasons: {sorted(pending)}")
    unassigned = pending["role_runtime_unassigned"]
    check(unassigned["count"] == 2 and unassigned["roles"] == {"app": 2}
          and 45 * 60 <= unassigned["oldest_age_seconds"] <= 55 * 60 and unassigned["next_attempt_in_seconds"] <= 60,
          f"each with its count, roles, oldest age and next attempt: {unassigned}")
    check(pending["other"]["roles"] == {"inspector": 1}, "a raw send error is only `other`")
    from scripts.ticket_board import notify_listener as nl
    samples = {nl.PANE_BUSY_REQUEUE_ERROR: nl.PANE_BUSY_REQUEUE_ERROR,
               nl.FINISH_CURRENT_REQUEUE_ERROR: nl.FINISH_CURRENT_REQUEUE_ERROR,
               nl.DELIVERY_HOLD_REQUEUE_ERROR: nl.DELIVERY_HOLD_REQUEUE_ERROR,
               "owner_background_work (claim)": "owner_background_work",
               "provider_account_hold: ops's provider account is held": "provider_account_hold",
               "ticket_context_continuation_failed": "ticket_context_continuation_failed",
               "runtime_assignment_unresolved": "runtime_assignment_unresolved",
               "tmux said: no server running": "other", "Bad Thing happened": "other", f"{SECRET}": "other",
               "": "queued", None: "queued"}
    with psycopg.connect(board.admin, autocommit=True) as conn:
        named = {error: conn.execute("SELECT ticket_board.notification_wait_reason(%s)", (error,)).fetchone()[0]
                 for error in samples}
    named = {error: value.decode() if isinstance(value, bytes) else value for error, value in named.items()}  # SQL_ASCII
    check(named == samples, f"each reason the listener records keeps its name; free text is only `other`: {named}")
    check(answer["listener"]["last_delivery"]["role"] == "app" and answer["listener"]["last_delivery"]["kind"] == "transition",
          f"the last delivery: {answer['listener']['last_delivery']}")
    check(answer["deliveries"]["in_flight"] == 1 and answer["deliveries"]["dead_lettered_last_day"] == 1
          and "pane busy" not in pending and "tmux_target_missing" not in pending,
          f"a claimed notice is in flight and a dead letter is counted, neither as pending: {answer['deliveries']}")
    check(answer["work_pause"]["mode"] == "drain" and answer["work_pause"]["reason"] == "host reboot",
          f"the standing pause: {answer['work_pause']}")
    build = get(board, "/api/build")["build_id"]
    newest = board.sql("SELECT name FROM ticket_board.schema_migrations ORDER BY seq DESC LIMIT 1;")
    check(answer["release"]["build_id"] == build == BUILD and answer["release"]["started_at"]
          and answer["release"]["schema"] == newest == NEWEST_MIGRATION,
          f"the release: the board's build as /api/build says it, its start, the newest migration: {answer['release']}")
    no_secret(answer, board, "with every case")

    # What the listener sends is kept only as booleans, a plain model and a plain effort, for declared roles.
    with psycopg.connect(board.listener_url, autocommit=True) as conn:
        conn.execute("SELECT ticket_board.note_listener_health(%s, NULL, clock_timestamp(), %s, %s::jsonb)",
                     (os.getpid(), f"bad build {SECRET}", json.dumps({
                         "app": {"pane_up": "yes", "process_live": 1, "model": f"x; cat {SECRET}", "effort": f"high {SECRET}",
                                 "token": SECRET},
                         "nosuchrole": {"pane_up": True}, "main": {"pane_up": True, "model": MODEL, "effort": "high"}})))
    stored = json.loads(board.sql("SELECT panes::text FROM ticket_board.listener_health;"))
    check(stored == {"app": {"pane_up": None, "process_live": None, "model": None, "effort": None},
                     "main": {"pane_up": True, "process_live": None, "model": MODEL, "effort": "high"}}
          and board.sql("SELECT build_id FROM ticket_board.listener_health;") == "",
          f"only booleans, a plain model and a plain build, for declared roles: {stored}")
    no_secret(get(board, board_diagnostics.PATH), board, "after a junk report")

    # Who may do what.
    with psycopg.connect(board.service, autocommit=True) as conn:
        try:
            conn.execute("SELECT ticket_board.note_listener_health(1, NULL, clock_timestamp(), '', '{}'::jsonb)")
            refused = ""
        except psycopg.Error as exc:
            refused = str(exc)
        check("permission denied" in refused, f"the board service cannot write the listener's health: {refused}")
    for role in ("ops", "ticket_board_listener"):
        url = fixture.conninfo(cluster.socket_dir, cluster.port, "diagnostics", role)
        with psycopg.connect(url, autocommit=True) as conn:
            try:
                conn.execute("SELECT ticket_board.board_diagnostics()")
                refused = ""
            except psycopg.Error as exc:
                refused = str(exc)
        check("permission denied" in refused, f"{role} cannot call board_diagnostics: only the board service reads it")

    # The board service's request path opens no file and starts no process: it answers from the database alone.
    events: list[tuple[str, str]] = []
    watching = threading.local()

    def hook(event: str, args: tuple) -> None:
        if getattr(watching, "on", False) and (event in ("open", "os.listdir", "os.scandir", "subprocess.Popen",
                                                         "os.posix_spawn", "os.exec", "os.system")):
            events.append((event, repr(args[0])[:160] if args else ""))

    sys.addaudithook(hook)
    watching.on = True
    try:
        served = board_diagnostics.serve(board.app, {})
    finally:
        watching.on = False
    check(served["available"] and served["roles"], "the route answered while watched")
    check(not events, f"the board service read no file and ran nothing to answer: {events}")

    # A listener silent for a minute is not running, and its pane reports are no longer believed.
    # A pane check that cannot be made says "unknown" for that pane, and the rest is still published (SYRD-916).
    def pane_check(target: str) -> bool:
        if target == "pgu-audit:0.0":
            raise RuntimeError("tmux cannot be asked")
        return target != "pgu-inspector-2:0.0"

    board.listener.target_exists = pane_check
    publish(board)
    unsure = roles(get(board, board_diagnostics.PATH))
    check(unsure["audit"]["state"] == "not registered, pane unknown" and unsure["audit"]["pane"]["up"] is None
          and unsure["app"]["state"] == "pane up, not registered",
          f"one pane check that fails leaves that pane unknown and publishes the rest: {unsure['audit']}")
    publish(board)  # a real report again (app's pane up, main's model), then silence either side of a minute
    fresh = roles(get(board, board_diagnostics.PATH))
    check(fresh["app"]["state"] == "pane up, not registered" and fresh["main"]["model"] == MODEL, "republished")
    board.sql("UPDATE ticket_board.listener_health SET published_at = clock_timestamp() - interval '50 seconds';")
    quiet = get(board, board_diagnostics.PATH)
    check(quiet["listener"]["running"] is True and roles(quiet)["app"]["state"] == "pane up, not registered"
          and roles(quiet)["main"]["model"] == MODEL,
          f"50 s of silence is still a running listener, believed: {quiet['listener']}")
    board.sql("UPDATE ticket_board.listener_health SET published_at = clock_timestamp() - interval '70 seconds';")
    stale = get(board, board_diagnostics.PATH)
    check(stale["listener"]["running"] is False and stale["listener"]["seconds_since_published"] >= 69
          and roles(stale)["app"]["state"] == "not registered, pane unknown"
          and roles(stale)["main"]["model"] is None,
          f"a silent listener: not running, and no pane, process or model is reported from it: {stale['listener']}")
    for sleeper in board.sleepers:
        sleeper.kill()
        sleeper.wait()


IMPORT_PROBE = """
import json, sys
sys.path.insert(0, sys.argv[1])
spawned = []
sys.addaudithook(lambda event, args: spawned.append([event, repr(args[0])[:120] if args else ""])
                 if event in ("subprocess.Popen", "os.posix_spawn", "os.exec", "os.system", "os.fork") else None)
import scripts.ticket_board.app, scripts.ticket_board.server, scripts.ticket_board.cli  # noqa: E401,F401
print(json.dumps(spawned))
"""


def test_importing_the_board_spawns_nothing() -> None:
    """SYRD-916: the build is the server's, resolved as it starts; importing the board's code runs no git."""
    done = subprocess.run([sys.executable, "-B", "-c", IMPORT_PROBE, str(ROOT)], capture_output=True, text=True,
                          stdin=subprocess.DEVNULL, timeout=120)
    lines = done.stdout.strip().splitlines()
    spawned = json.loads(lines[-1]) if done.returncode == 0 and lines else None
    check(spawned == [], f"importing ticket_board.app, .server and .cli starts no process: {spawned} {done.stderr[-400:]}")


def test_model_of(tmp: Path) -> None:
    for argv, expected in (([b"claude", b"--resume", b"x", b"--model", b"claude-opus-5-5"], "claude-opus-5-5"),
                           ([b"codex", b"-m", b"gpt-6"], "gpt-6"), ([b"agy", b"--model=gemini-4"], "gemini-4"),
                           ([b"claude", b"--resume", b"x"], None)):
        (tmp / "77").mkdir(exist_ok=True)
        (tmp / "77" / "cmdline").write_bytes(b"\0".join(argv) + b"\0")
        check(listener_health.model_of(77, proc=tmp) == expected, f"model_of {argv}: {expected}")
    check(listener_health.model_of(78, proc=tmp) is None, "an unreadable command line has no model")


def main() -> int:
    assert_no_drift("note_listener_health", "notification_wait_reason", "board_diagnostics")
    global CHECKS
    CHECKS += 1
    import tempfile
    test_importing_the_board_spawns_nothing()
    with tempfile.TemporaryDirectory() as tmp:
        test_model_of(Path(tmp))
    with temporary_cluster(prefix="syrd904-", shutdown="immediate") as cluster:
        test_board(cluster)
    print(f"board_diagnostics_test: ok ({CHECKS} checks)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
