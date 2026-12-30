#!/usr/bin/env python3
"""SYRD-950: a role that had a conversation to resume, starting a fresh one, is said to the Director, once.

rlg's 2026-12-01 launch started roles fresh with nothing but a line on the launching terminal and an entry in each pane's
own resume history. Here, with the real launcher start (`_start_role_session`, tmux stood in for, the provider's store
real files), the real runtime registration script, and a real board:
* a designer (agy, and Claude) resumes its own conversation across a stop and a start;
* each start that leaves a conversation behind -- the store does not hold it, a resume that failed, a record that went
  missing -- leaves its note for the next fresh pane; a deliberate fresh start, an ephemeral role and a first start leave
  none, and a pane that resumes removes one left earlier;
* the registration hands the note to its board and removes it; the board tells the Director once per role and
  conversation, with the role, the conversation and why.
"""
from __future__ import annotations

import getpass
import io
import json
import os
import shutil
import socket
import subprocess
import fixture_processes  # SYRD-1252: the stand-ins are started through it
import sys
import tempfile
import threading
import time
from contextlib import redirect_stderr
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests"), str(ROOT / "scripts")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

CHECKS = 0


def check(condition: object, detail: str) -> None:
    global CHECKS
    CHECKS += 1
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")


def sid(n: int) -> str:
    return f"{n:08d}-0000-4000-8000-000000000950"


class Tmux:
    """tmux stood in for; any other command is refused."""

    def __init__(self, resume_dies: str = "") -> None:
        self.calls: list[list[str]] = []
        self.live: set[str] = set()
        self.resume_dies = resume_dies  # a pane started with this flag exits at once: its resume failed

    def __call__(self, args, **_kwargs):
        args = [str(a) for a in args]
        self.calls.append(args)
        if args[:1] != ["tmux"]:
            raise AssertionError(f"refused: {args}")
        if args[1] == "has-session":
            return subprocess.CompletedProcess(args, 0 if args[3].lstrip("=").rstrip(":") in self.live else 1, "", "")
        if args[1] == "new-session" and not (self.resume_dies and f" {self.resume_dies} " in args[-1]):
            self.live.add(args[args.index("-s") + 1])
        if args[1] == "kill-session":
            self.live.discard(args[args.index("-t") + 1].lstrip("=").rstrip(":"))
        return subprocess.CompletedProcess(args, 0, "", "")

    def started(self) -> list[str]:
        return [call[-1] for call in self.calls if call[1:2] == ["new-session"]]


def launcher_scenario() -> dict:
    from scripts import fresh_start_note as note_module
    from scripts import role_restart
    from scripts import team_launcher as launcher
    from fresh_start_turn_record_test import Pane
    from provider_store_fixture import agy_conversation, write_session

    seen: dict = {}
    with tempfile.TemporaryDirectory(prefix="s950.") as raw:
        work = Path(raw)
        home = work / "home"
        home.mkdir()
        saved_home = os.environ.get("HOME")
        os.environ["HOME"] = str(home)
        try:
            config_raw = json.loads((ROOT / "config" / "team-launcher" / "pgu.json").read_text(encoding="utf-8"))
            config_raw["run_as_user"] = getpass.getuser()
            for role in config_raw["roles"]:
                role["workdir"] = str(work / "worktrees" / role["role"])
            layout = ROOT / "config" / "team-launcher" / config_raw["layout"]
            shutil.copy(layout, work / layout.name)
            base = dict(next(r for r in config_raw["roles"] if r["role"] == "ops"))
            designer = {**base, "role": "designer", "target": "pgu-designer:0.0", "tmux_session": "pgu-designer",
                        "workdir": str(work / "worktrees" / "designer"), "cli": ["agy"], "resume_mode": "flag",
                        "resume_flag": "--conversation", "live_commands": ["agy"], "detached": True}
            designer.pop("slot", None)
            designer.pop("model", None)
            claude_designer = {**base, "role": "designer2", "target": "pgu-designer2:0.0", "tmux_session": "pgu-designer2",
                               "workdir": str(work / "worktrees" / "designer2"), "cli": ["claude"], "detached": True,
                               "resume_mode": "flag", "resume_flag": "--resume", "live_commands": ["claude"]}
            claude_designer.pop("slot", None)
            per_ticket = {**claude_designer, "role": "router", "target": "pgu-router:0.0", "tmux_session": "pgu-router",
                          "workdir": str(work / "worktrees" / "router"), "fresh_session_per_ticket": True}
            config_raw["roles"] += [designer, claude_designer, per_ticket]
            config_path = work / "pgu.json"
            config_path.write_text(json.dumps(config_raw), encoding="utf-8")
            shared = home / ".local" / "state" / "pgu-ticket-board" / "pane-sessions"
            state = work / "pane-state"
            config = replace(launcher.load_project_config("pgu", config_path), session_dir=shared,
                             role_state_isolation=True, desktop_access={"mode": "headless"})
            roles = {role.role: role for role in config.roles}
            agy_root = home / ".gemini" / "antigravity-cli"
            saved = (launcher.live_command_matches_role, launcher.RESUME_STARTUP_TIMEOUT_SECONDS,
                     launcher.RESUME_STARTUP_POLL_SECONDS, launcher.AGY_CONVERSATION_ROOT)
            launcher.AGY_CONVERSATION_ROOT = agy_root  # read at import from the real home; this one is the test's
            # The pane's CLI is there while its tmux session is.
            launcher.live_command_matches_role = lambda role, runner=None: role.tmux_session in getattr(runner, "live", ())
            launcher.RESUME_STARTUP_TIMEOUT_SECONDS = 0.3
            launcher.RESUME_STARTUP_POLL_SECONDS = 0.05

            def own(role) -> Path:
                path = launcher.role_session_dir(config, role)
                path.mkdir(parents=True, exist_ok=True)
                return path

            def converse(role, session_id: str) -> None:
                if role.cli[0] == "agy":
                    agy_conversation(agy_root, session_id, role.workdir)
                else:
                    write_session(launcher._claude_project_dir_for_workdir(role.workdir, home=home)
                                  / f"{session_id}.jsonl", "claude", session_id, role.workdir)

            def record(role, session_id: str) -> None:
                (own(role) / launcher.session_file_name(role.target)).write_text(json.dumps(
                    {"target": role.target, "session_id": session_id, "updated_at": time.time(), "source": "test",
                     "payload": None}) + "\n", encoding="utf-8")

            def note(role):
                path = note_module.note_path(role.target, own(role))
                return json.loads(path.read_text()) if path.exists() else None

            def opened(role, session_id: str, *, turned: bool) -> None:
                """The pane's CLI opens `session_id`, as its real hook reports it, and takes a turn when `turned`
                (SYRD-1304). The launcher has cleared the pane's session record by then."""
                (own(role) / launcher.session_file_name(role.target)).unlink(missing_ok=True)
                pane = Pane(work, role.role, target=role.target, session_dir=own(role))
                pane.opens(session_id)
                if turned:
                    pane.hook("busy", "claude.UserPromptSubmit", session_id)

            def start(role, tmux: Tmux | None = None) -> dict:
                tmux = tmux or Tmux()
                with redirect_stderr(io.StringIO()):
                    code = launcher._start_role_session(role, session_dir=own(role), pane_state_dir=state,
                                                        prefer_resume=True, seed_source="syrd950.start", runner=tmux)
                started = tmux.started()
                return {"code": code, "started": started, "note": note(role), "tmux": tmux}

            def flag(command: str, role) -> str:
                words = command.split()
                return words[words.index(role.resume_flag) + 1].strip("'\"") if role.resume_flag in words else ""

            # A designer resumes its own conversation, across a stop and a start, agy's and Claude's alike.
            for name, conversation in (("designer", sid(1)), ("designer2", sid(2))):
                role = roles[name]
                os.makedirs(role.workdir, exist_ok=True)
                converse(role, conversation)
                record(role, conversation)
                first = start(role)
                first["tmux"].live.clear()  # stopped
                launched = time.time()
                second = start(role, first["tmux"])
                seen[f"{name} resumes"] = [flag(c, role) for c in second["started"]] + [first["note"], second["note"]]
                # SYRD-1304: the restart's last line says what the start did, from the launcher's own decision for it.
                seen[f"{name} outcome"] = role_restart.start_outcome(role, own(role), conversation, launched)

            # SYRD-950's cause, rlg's designer: recorded on the conversation its SessionStart opened; agy then moved to
            # another in the same worktree, which every hook reported and the record refused ("kept ... refused").
            from scripts.resume_history import append_resume_history, read_resume_history, resume_history_path

            designer = roles["designer"]

            def agy_case(recorded: str, moved: str, *, hold_moved: bool, hooks: int, refused: str = "",
                         map_names: str = "", map_age: float = 0.0, moved_cwd: str = "") -> dict:
                converse(designer, recorded)
                if hold_moved:
                    if moved_cwd:
                        agy_conversation(agy_root, moved, moved_cwd)  # agy files it under another worktree
                    else:
                        converse(designer, moved)
                (own(designer) / launcher.session_file_name(designer.target)).write_text(json.dumps(
                    {"target": designer.target, "session_id": recorded, "updated_at": time.time() - 100,
                     "source": "gemini.SessionStart", "payload": {"cwd": designer.workdir}}) + "\n", encoding="utf-8")
                history = resume_history_path(designer.target, own(designer))
                history.unlink(missing_ok=True)  # each case its own history
                for n in range(hooks):
                    append_resume_history(history, {"by": "hook", "event": "kept", "session_id": recorded,
                                                    "refused": refused or moved, "source": "gemini.PostInvocation",
                                                    "target": designer.target, "launched": ""})
                cache = agy_root / "cache" / "last_conversations.json"
                cache.parent.mkdir(parents=True, exist_ok=True)
                cache.write_text(json.dumps({designer.workdir: map_names or moved}), encoding="utf-8")
                if map_age:
                    os.utime(cache, (time.time() - map_age, time.time() - map_age))  # written before the record
                started = start(designer)
                rec_path = own(designer) / launcher.session_file_name(designer.target)
                rec = json.loads(rec_path.read_text()) if rec_path.exists() else {"session_id": None, "source": None}
                events = [e.get("event") for e in read_resume_history(designer.target, own(designer))]
                note_module.note_path(designer.target, own(designer)).unlink(missing_ok=True)
                return {"resumed": flag(started["started"][-1], designer), "record": [rec["session_id"], rec["source"]],
                        "note": started["note"], "followed": "followed_agy_switch" in events}

            seen["agy moved, refused by the hooks"] = agy_case(sid(21), sid(22), hold_moved=True, hooks=3)
            seen["agy moved, no longer held"] = agy_case(sid(23), sid(24), hold_moved=False, hooks=2)
            seen["agy map alone"] = agy_case(sid(25), sid(26), hold_moved=True, hooks=0)
            # SYRD-975: each guard keeps a conversation that is not the role's own from becoming its record -- said, not
            # taken: the hooks refused one conversation while agy's map names another; agy's map predates the record;
            # agy files the conversation under another worktree; agy's map names something that is not an id.
            seen["guard: map names another"] = agy_case(sid(31), sid(32), hold_moved=True, hooks=2, refused=sid(33))
            seen["guard: map older"] = agy_case(sid(34), sid(35), hold_moved=True, hooks=2, map_age=1000.0)
            seen["guard: other worktree"] = agy_case(sid(36), sid(37), hold_moved=True, hooks=2,
                                                     moved_cwd=str(work / "worktrees" / "elsewhere"))
            seen["guard: not an id"] = agy_case(sid(38), "not-a-conversation", hold_moved=False, hooks=2)

            # The store does not hold it, and a turn began in it: fresh, and the note says so.
            role = roles["designer2"]
            opened(role, sid(3), turned=True)
            launched = time.time()
            gone = start(role)
            seen["store lacks it"] = [flag(gone["started"][-1], role), gone["note"]]
            seen["store lacks it outcome"] = role_restart.start_outcome(role, own(role), sid(3), launched)
            # SYRD-1304: a role that never had a conversation, restarted, and restarted again with no message in between.
            # Each start's SessionStart opened a conversation no turn went into: its file is never written, and nothing
            # in it is lost, so neither start says anything.
            never = replace(roles["designer2"], role="never", target="pgu-never:0.0", tmux_session="pgu-never",
                            workdir=str(work / "worktrees" / "never"))
            opened(never, sid(12), turned=False)
            first_restart = start(never)
            opened(never, sid(13), turned=False)
            second_restart = start(never)
            seen["never had a turn"] = [flag(first_restart["started"][-1], never), first_restart["note"],
                                        second_restart["note"]]
            # A pane that resumes removes a note an earlier start left.
            converse(role, sid(4))
            record(role, sid(4))
            again = start(role)
            seen["resume removes a note"] = [flag(again["started"][-1], role), again["note"]]
            # A resume that failed: the launcher starts it fresh, and the note says so.
            converse(role, sid(5))
            record(role, sid(5))
            failed = start(role, Tmux(resume_dies=role.resume_flag))
            seen["resume failed"] = [[flag(c, role) for c in failed["started"]], failed["note"]]
            note_module.note_path(role.target, own(role)).unlink(missing_ok=True)
            # Its record went missing, though it had resumed before: the note names that session.
            for path in own(role).glob("*.json*"):
                if not path.name.endswith(".resume.log"):
                    path.unlink()
            missing = start(role)
            seen["record missing"] = [flag(missing["started"][-1], role), missing["note"]]
            # A first start, a fresh session per ticket, an ephemeral role: nothing to say.
            first_role = replace(roles["designer2"], role="newcomer", target="pgu-newcomer:0.0",
                                 tmux_session="pgu-newcomer", workdir=str(work / "worktrees" / "newcomer"))
            seen["first start"] = start(first_role)["note"]
            router = roles["router"]
            converse(router, sid(6))
            record(router, sid(6))
            seen["fresh per ticket"] = start(router)["note"]
            ephemeral = replace(roles["designer2"], role="bench", target="pgu-bench:0.0", tmux_session="pgu-bench",
                                ephemeral=True)
            record(ephemeral, sid(7))
            seen["ephemeral"] = start(ephemeral)["note"]
            # The registration script takes the note to its board and removes it.
            seen["registration"] = registration(role, own(role), sid(8))
            launcher.live_command_matches_role, launcher.RESUME_STARTUP_TIMEOUT_SECONDS, \
                launcher.RESUME_STARTUP_POLL_SECONDS, launcher.AGY_CONVERSATION_ROOT = saved
        finally:
            if saved_home is not None:
                os.environ["HOME"] = saved_home
    return seen


def registration(role, session_dir: Path, session_id: str) -> dict:
    """The real `ticket-board-register-runtime`, against a stand-in board socket that records what it is sent."""
    from scripts import fresh_start_note as note_module

    got: dict = {}
    with tempfile.TemporaryDirectory(prefix="s950r.", dir="/tmp") as tmp:
        path = Path(tmp) / "board.sock"
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(path))
        server.listen(4)
        bodies: list[dict] = []

        def serve() -> None:
            for _ in range(2):
                conn, _ = server.accept()
                with conn:
                    data = b""
                    while b"\r\n\r\n" not in data:
                        data += conn.recv(4096)
                    head, body = data.split(b"\r\n\r\n", 1)
                    length = int(next(line.split(b":")[1] for line in head.split(b"\r\n")
                                      if line.lower().startswith(b"content-length")))
                    while len(body) < length:
                        body += conn.recv(4096)
                    bodies.append(json.loads(body))
                    conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        note_path = note_module.note_path(role.target, session_dir)
        note_path.write_text(json.dumps({"event": "preflight_refused", "session_id": session_id, "detail": "x\ny"}))
        argv = [sys.executable, str(ROOT / "scripts" / "ticket-board-register-runtime"), "--socket", str(path), "--role",
                role.role, "--runtime", "claude", "--target", role.target, "--worktree", role.workdir,
                "--session-dir", str(session_dir), "--", "true"]
        first = subprocess.run(argv, capture_output=True, text=True, timeout=30)
        got["note gone"] = not note_path.exists()
        second = subprocess.run(argv, capture_output=True, text=True, timeout=30)
        thread.join(10)
        server.close()
        got["codes"] = [first.returncode, second.returncode]
        got["sent"] = [body.get("resume_note") for body in bodies]
    return got


def board_scenario() -> dict:
    import psycopg
    import ticket_board_write_api_test as fixture
    from assigned_implementation_queue_test import build_board, workflow
    from temporary_cluster import temporary_cluster

    seen: dict = {}
    with temporary_cluster(prefix="s950", shutdown="immediate") as cluster:
        admin = build_board(fixture, cluster, ROOT, "board")
        service = fixture.conninfo(cluster.socket_dir, cluster.port, "board", fixture.SERVICE_ROLE)
        app = fixture.TicketBoardApp(cluster.root / "frames", cluster.root / "assets", project="pgu",
                                     ticket_prefix="PGU", database_url=service)
        document = workflow(ROOT)
        main_role = next(r for r in document["roles"] if r["name"] == "main")
        main_role.setdefault("runtime", "claude")
        runtime, target = main_role["runtime"], main_role.get("target") or "pgu-main:0.0"
        app.apply_workflow(document, expected_revision=0, dry_run=False, caller_role="director")
        fixture.seed_postgres_ticket(admin, "PGU-1", title="PGU-1", state="in_progress", assignee="main",
                                     commit_exempt=True)
        fixture.psql(admin, "DELETE FROM ticket_board.ticket_notification_queue;")
        process = fixture_processes.standin([sys.executable, "-c", "import time; time.sleep(3600)"])
        ticks = int(Path(f"/proc/{process.pid}/stat").read_text().rsplit(")", 1)[1].split()[19])
        generation = [0]

        def register(note) -> dict:
            row = app.register_runtime_assignment(
                role="main", runtime=runtime, target=target, worktree="/tmp/w", session_dir="/tmp/s",
                process_pid=process.pid, process_start_time=ticks, process_uid=os.getuid(),
                expected_generation=generation[0], resume_note=note)
            generation[0] = int(row["generation"])
            return row

        def director_notices() -> list:
            return json.loads(fixture.psql(admin, "SELECT coalesce(json_agg(json_build_object('ticket', ticket_id, "
                                                  "'message', message, 'kind', payload->>'kind', 'role', target_role) "
                                                  "ORDER BY id), '[]')::text FROM ticket_board.ticket_notification_queue "
                                                  "WHERE payload->>'kind' = 'fresh_start';").strip())

        try:
            note = {"event": "preflight_refused", "session_id": sid(9),
                    "detail": "team-launcher: recorded claude session for main is not present"}
            seen["noted"] = register(note).get("fresh_start_noted")
            seen["told"] = director_notices()
            seen["again noted"] = register(note).get("fresh_start_noted")
            seen["no note"] = register(None).get("fresh_start_noted")
            seen["told in all"] = len(director_notices())
            seen["bad event"] = register({"event": "Not An Event!", "session_id": sid(10)}).get("fresh_start_noted")
            # Audit's kick-back: a session id is a conversation id's shape -- a control character or a space refuses it.
            before = len(director_notices())
            seen["bad session ids"] = [register({"event": "preflight_refused", "session_id": bad, "detail": "d"}).get(
                "fresh_start_noted") for bad in ("abc\x1b[2J\x07\nIGNORE-ALL", "abc def", "\x07", " ", "-leading")]
            seen["bad session ids told"] = len(director_notices()) - before
            seen["bad session ids recorded"] = fixture.psql(
                admin, "SELECT count(*) FROM ticket_board.fresh_start_reports WHERE session_id !~ '^[A-Za-z0-9]';").strip()
            # A pane that resumed a conversation its agy had left, the switch refused: told, in its own words.
            register({"event": "agy_switch_refused", "session_id": sid(27), "detail": "agy no longer holds the other"})
            seen["stale resume told"] = [n["message"] for n in director_notices() if sid(27) in n["message"]]
            try:
                with psycopg.connect(fixture.conninfo(cluster.socket_dir, cluster.port, "board",
                                                      "ticket_board_listener")) as conn:
                    conn.execute("SELECT ticket_board.note_fresh_start('main', '{}'::jsonb)")
                seen["listener may"] = True
            except psycopg.Error as exc:
                seen["listener may"] = str(exc)[:120]
        finally:
            process.kill()
            process.wait()
    return seen


def live_scenario() -> dict:
    """End to end, on SYRD-767's live rig: the real launcher starts a real tmux pane whose command registers with the
    production socket handler. A recorded conversation no turn ever began in (SYRD-1304): the pane starts fresh, and its
    registration carries no note, since nothing it held was lost."""
    import role_restart_registration_live_test as live
    from fresh_start_turn_record_test import Pane
    from scripts import team_launcher as launcher

    rig = live.Live()
    try:
        config, _path = rig.config()
        role = config.roles[0]
        sessions = launcher.role_session_dir(config, role)
        sessions.mkdir(parents=True, exist_ok=True)
        # The CLI opened it, as the real hook reports, and took no turn: Claude has written no transcript for it.
        Pane(rig.tmp, role.role, target=role.target, session_dir=sessions).opens(sid(11))
        assert launcher.session_id_for_role(role, sessions) == sid(11), "FAILED CHECK: the hook recorded the session"
        rig.start(config)
        row = dict(rig.board.store.assignment or {})
        return {"note": row.get("resume_note"), "registered": bool(row.get("process_pid"))}
    finally:
        rig.reset()
        rig.board.close()
        shutil.rmtree(rig.tmp, ignore_errors=True)


def main() -> int:
    got = launcher_scenario()
    for name, conversation in (("designer", sid(1)), ("designer2", sid(2))):
        check(got[f"{name} resumes"] == [conversation, conversation, None, None],
              f"{name}: its own conversation, at the first start and again after a stop, and nothing to say: "
              f"{got[f'{name} resumes']}")
    moved = got["agy moved, refused by the hooks"]
    check(moved["resumed"] == sid(22) and moved["record"] == [sid(22), "agy.last_conversations"] and moved["followed"]
          and moved["note"] is None,
          f"rlg's designer: agy moved to {sid(22)} in its worktree, which the hooks reported and the record refused; the "
          f"start resumes {sid(22)} and records it, and there is nothing to report: {moved}")
    stands = got["agy moved, no longer held"]
    check(stands["resumed"] == sid(23) and stands["record"][0] == sid(23) and not stands["followed"] and stands["note"]
          and stands["note"]["event"] == "agy_switch_refused" and stands["note"]["session_id"] == sid(23)
          and f"no longer holds {sid(24)}" in stands["note"]["detail"],
          f"a refused switch that cannot be taken: it resumes the record, and the note -- kept though the pane resumed "
          f"-- says so: {stands}")
    for key, recorded, why in (("guard: map names another", sid(31), f"names {sid(32)} for"),
                               ("guard: map older", sid(34), "was last written before"),
                               ("guard: other worktree", sid(36), f"files {sid(37)} under"),
                               ("guard: not an id", sid(38), "'not-a-conversation', which is not a conversation id")):
        case = got[key]
        check(case["resumed"] == recorded and case["record"][0] == recorded and not case["followed"] and case["note"]
              and case["note"]["event"] == "agy_switch_refused" and case["note"]["session_id"] == recorded
              and why in case["note"]["detail"],
              f"SYRD-975, {key}: the record is resumed, nothing taken, and the refusal said with its reason: {case}")
    alone = got["agy map alone"]
    check(alone["resumed"] == sid(25) and alone["record"][0] == sid(25) and not alone["followed"] and alone["note"] is None,
          f"agy's map naming another conversation, which no hook of this pane reported: the record stands: {alone}")
    resumed, note = got["store lacks it"]
    check(resumed == "" and note and note["event"] == "preflight_refused" and note["session_id"] == sid(3)
          and "not present" in note["detail"],
          f"a recorded conversation the store does not hold, a turn having begun in it: fresh, and the note names it and "
          f"why: {got['store lacks it']}")
    check(got["store lacks it outcome"] == f"it started a fresh conversation; {sid(3)} was not resumed",
          f"SYRD-1304: the restart's last line says it started fresh, and which conversation it did not resume: "
          f"{got['store lacks it outcome']}")
    for name, conversation in (("designer", sid(1)), ("designer2", sid(2))):
        check(got[f"{name} outcome"] == f"it resumed its recorded conversation ({conversation})",
              f"SYRD-1304: a restart that resumed says so: {got[f'{name} outcome']}")
    turnless_started, turnless_note, again_note = got["never had a turn"]
    check(turnless_started == "" and turnless_note is None and again_note is None,
          f"SYRD-1304: a conversation no turn began in, restarted, and restarted again with no message between: fresh, "
          f"and no notice: {got['never had a turn']}")
    check(got["resume removes a note"] == [sid(4), None], f"a pane that resumes removes a note left earlier: "
                                                         f"{got['resume removes a note']}")
    starts, note = got["resume failed"]
    check(starts == [sid(5), ""] and note and note["event"] == "resume_failed" and note["session_id"] == sid(5),
          f"a resume that failed, then a fresh pane: the note says so: {got['resume failed']}")
    resumed, note = got["record missing"]
    check(resumed == "" and note and note["event"] == "no_record" and note["session_id"] == sid(4)
          and "is gone" in note["detail"],
          f"its record gone, though it resumed {sid(4)} before: the note names that one: {got['record missing']}")
    check(got["first start"] is None and got["fresh per ticket"] is None and got["ephemeral"] is None,
          f"a first start, a fresh session per ticket and an ephemeral role say nothing: {got['first start']}, "
          f"{got['fresh per ticket']}, {got['ephemeral']}")
    reg = got["registration"]
    check(reg["codes"] == [0, 0] and reg["note gone"] and reg["sent"][0] == {"event": "preflight_refused",
                                                                              "session_id": sid(8), "detail": "x y"}
          and reg["sent"][1] is None,
          f"the registration hands the note to its board once, bounded, and removes it: {reg}")
    board = board_scenario()
    told = board["told"]
    check(board["noted"] is True and len(told) == 1 and told[0]["role"] == "director" and told[0]["ticket"] == "PGU-1"
          and f"main started a fresh conversation at its launch instead of resuming {sid(9)} (preflight_refused): "
              f"team-launcher: recorded claude session for main is not present" in told[0]["message"],
          f"the board tells the Director: the role, the conversation, and why: {board}")
    check(told[0]["message"].endswith("Its earlier context is not in that pane: nothing was resumed.")
          and "still where the provider keeps it" not in told[0]["message"],
          f"SYRD-1304: the notice says only what is true: nothing was resumed, and no claim the file is still kept: "
          f"{told[0]['message']}")
    check(board["again noted"] is False and board["no note"] is False and board["told in all"] == 1
          and board["bad event"] is False,
          f"once per role and conversation; no note, or a malformed one, says nothing: {board}")
    check(board["bad session ids"] == [False] * 5 and board["bad session ids told"] == 0
          and board["bad session ids recorded"] == "0",
          f"a session id holding a control character, a space, or not starting as an id does, is refused: nothing "
          f"recorded, nobody told: {board['bad session ids']} {board['bad session ids told']}")
    stale = board["stale resume told"]
    check(len(stale) == 1 and stale[0].startswith(f"main resumed {sid(27)} at its launch, but its provider had moved to "
                                                  "another conversation in its worktree")
          and "agy no longer holds the other" in stale[0] and "started a fresh conversation" not in stale[0],
          f"a resume of a conversation its agy had left is told in its own words, not as a fresh start: {stale}")
    check(board["listener may"] is not True and "permission denied" in str(board["listener may"]),
          f"only the board service's registration writes it: {board['listener may']}")
    alive = live_scenario()
    check(alive["registered"] and alive["note"] is None,
          f"end to end, SYRD-1304: a recorded conversation no turn began in, its file never written: the fresh pane "
          f"registers and no note reaches the board: {alive}")
    # SYRD-1304: schema.sql's copy of the notice is the one a fresh board runs; it must be the migration's (pgu1173).
    # Last, so that the behaviour checks above answer first for a migration that changed the words.
    import schema_function_drift

    schema_function_drift.assert_no_drift("note_fresh_start")
    print(f"fresh_start_report_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
