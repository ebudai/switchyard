#!/usr/bin/env python3
"""SYRD-1153: a finished ticket's scratchpad goes, and nothing else does.

A production-built board, one real notify listener, the real pane hook writing each session's record, real folders and real
processes. Only the panes' typing and tmux are stood in for (`open_ticket_hold_test`'s rig).

* `goes`: a finished ticket's folder, with its session's record; and the listener says so.
* `stays`: one of an open ticket, of a pane's current session, one a process uses, one an open ticket names, one a Claude Code
  outside the panes is in, one of a session the board has down for no ticket, or for an open one too; and each goes once that ends.
* `stays_for_a_session`: the board has no name yet for an open ticket's session, or means to resume it, or two sessions share a folder.
* `never`: a folder no pane recorded, one that is not a scratchpad of this account, a link.
* `kept_in_mind`: a restarted listener, a pane record that cannot be read, a folder that is gone, a board that refuses.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import fixture_processes  # SYRD-1252: the stand-ins are started through it
import signal
import sys
import tempfile
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

import open_ticket_hold_test as rigs  # noqa: E402  (isolates the tmux bus)
import psycopg  # noqa: E402
from scripts.ticket_board import session_scratchpads as scratch  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402

HOOK = ROOT / "scripts" / "ticket-board-pane-idle-hook"
CHECKS = 0


def check(cond: object, detail: object) -> None:
    global CHECKS
    assert cond, detail
    CHECKS += 1


class Said(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


class Desk(rigs.Rig):
    def __init__(self, cluster, name: str, tmp: Path) -> None:
        super().__init__(cluster, name, rigs.document(), tmp)
        self.sessions = tmp / name / "pane-sessions"
        self.pads = tmp / name / f"claude-{os.geteuid()}" / "s"
        self.pads.mkdir(parents=True)
        for role in self.targets:
            (self.sessions / "roles" / role).mkdir(parents=True)
            self.sql(f"UPDATE ticket_board.role_runtime_assignments SET session_dir = '{self.sessions}/roles/{role}' WHERE role = '{role}';")
        self.said, self.count, self.whole = Said(), 0, name == "goes"
        self.listener.logger.addHandler(self.said)
        self.listener.logger.setLevel(logging.INFO)
        self.passes()

    def state(self) -> dict:
        return self.listener.__dict__.setdefault("_session_scratchpads", {"stores": {}, "note_at": 0.0, "clean_at": 0.0})

    def look(self) -> None:
        """The listener's own whole pass in `goes`; elsewhere only this step of it, on its connection's account."""
        if self.whole:
            return self.passes()
        with psycopg.connect(self.listener_url, autocommit=True) as conn:
            scratch.run(self.listener, conn)

    def note(self) -> None:
        """A pass that only reads the panes' records."""
        self.state().update(note_at=0.0, clean_at=time.monotonic() + 3600)
        self.look()

    def clean(self) -> None:
        """A pass that starts a removal, and one that hears what it did."""
        self.state().update(note_at=0.0, clean_at=0.0)
        self.look()
        if child := self.state().get("child"):
            child.wait(timeout=60)
        self.note()
        check("child" not in self.state(), "the removal was heard out")

    def hook(self, role: str, payload: dict) -> None:
        env = {"PATH": "/usr/bin:/bin", "HOME": os.environ["HOME"], "TICKET_BOARD_PANE_TARGET": self.targets[role],
               "TICKET_BOARD_CALLER_ROLE": role, "TICKET_BOARD_PANE_SESSION_DIR": str(self.sessions / "roles" / role)}
        done = subprocess.run([sys.executable, "-B", str(HOOK), "idle", "--source", "claude.SessionStart", "--record-session",
                               "--state-dir", str(self.sessions / "states"), "--session-dir", str(self.sessions)],
                              input=json.dumps(payload), env=env, capture_output=True, text=True, timeout=60)
        check(done.returncode == 0, done.stderr)

    def session(self, role: str = "main", *, path: str | None = None, sid: str = "") -> tuple[str, Path]:
        """The role's pane starts a session, which the listener sees, and works in its scratchpad."""
        self.count += 1
        sid, folder = sid or str(uuid.uuid4()), Path(path) if path else self.pads / f"{self.count:012d}" / "scratchpad"
        if path is None:
            (folder / "clone" / ".git").mkdir(parents=True)
            (folder / "clone" / "big").write_bytes(b"x" * 3 * 1024 * 1024)
        for record in (self.sessions / "roles" / role).glob("*.json"):
            record.unlink()  # as a launch that starts fresh does; the hook takes a new session only from the pane's own CLI
        self.hook(role, {"hook_event_name": "SessionStart", "source": "clear", "session_id": sid, "scratchpad_dir": str(folder),
                         "cwd": "/work"})
        self.note()
        return sid, folder

    def ticket(self, state: str, *sessions: str, role: str = "main", runtime: str = "claude", body: str = "") -> str:
        self.count += 1
        ticket = f"PGU-{5000 + self.count}"
        owner = {"done": "unassigned", "cancelled": "unassigned", "audit": "audit"}.get(state, role)
        self.seed(ticket, state, owner)
        if body:
            self.sql("SELECT set_config('ticket_board.caller_role', 'director', false); "
                     f"UPDATE ticket_board.tickets SET body = '{body}' WHERE id = '{ticket}';")
        for session in sessions:
            self.sql("INSERT INTO ticket_board.ticket_role_sessions (ticket_id, role, runtime, session_id, handed_at) VALUES "
                     f"('{ticket}', '{role}', '{runtime}', '{session}', clock_timestamp());")
        return ticket

    def finish(self, ticket: str) -> None:
        self.do(ticket, "force_move", "director", state="done", assignee="unassigned")

    def known(self) -> dict:
        path = self.sessions / "session-scratchpads" / "known.json"
        return json.loads(path.read_text()) if path.exists() else {}


def goes(desk: Desk) -> None:
    sid, folder = desk.session()
    check(sid in desk.known(), "the listener's own pass noted the session")
    check(desk.known()[sid]["paths"] == [str(folder)] and desk.known()[sid]["role"] == "main", desk.known())
    done, dropped = desk.ticket("done", sid), desk.ticket("cancelled", sid)
    (folder.parent / "note").write_text("the session's folder holds more than its scratchpad")
    desk.session()
    desk.clean()
    check(not folder.exists() and (folder.parent / "note").exists(), f"the scratchpad went, and only that: {desk.said.lines}")
    check(sid not in desk.known(), desk.known())
    said = [line for line in desk.said.lines if str(folder) in line]
    check(len(said) == 1 and said[0].startswith("Removed") and done in said[0] and dropped in said[0] and "3 MiB" in said[0], said)

    sid, folder = desk.session()
    desk.ticket("done", sid)
    desk.session()
    desk.clean()
    check(not folder.parent.exists(), "a session's folder with nothing else in it goes with it")

    # One conversation resumed after a restart has two; a review's folder goes with the ticket too.
    sid, first = desk.session("audit")
    _sid, second = desk.session("audit", sid=sid)
    check(desk.known()[sid]["paths"] == [str(first), str(second)], desk.known())
    desk.ticket("done", sid, role="audit")
    desk.session("audit")
    desk.clean()
    check(not first.exists() and not second.exists(), "both of a resumed session's")

    # Several in one pass, and no more than a round's worth.
    many = [desk.session() for _ in range(3)]
    for sid, _folder in many:
        desk.ticket("done", sid)
    desk.session()
    scratch.ROUND, before = 2, scratch.ROUND
    try:
        desk.clean()
        check([folder.exists() for _sid, folder in many] == [False, False, True], "the oldest two")
        desk.clean()
        check(not many[2][1].exists(), "and the third in the next round")

        # Folders that have to stay are the oldest, and as many as a round takes.
        held, free = [desk.session() for _ in range(2)], [desk.session() for _ in range(3)]
        for sid, _folder in held + free:
            desk.ticket("done", sid)
        desk.session()
        users = [fixture_processes.standin(["sleep", "600"], cwd=folder) for _sid, folder in held]
        try:
            for left in (3, 1, 0):
                desk.clean()
                check(sum(folder.exists() for _sid, folder in free) == left, f"those not tried yet come first: {left} left")
            check(all(folder.exists() for _sid, folder in held), "in use")
        finally:
            for user in users:
                user.kill()
                user.wait()
        desk.clean()
        check(not any(folder.exists() for _sid, folder in held), "they are tried again")
    finally:
        scratch.ROUND = before


def stays(desk: Desk) -> None:
    sid, folder = desk.session()
    ticket = desk.ticket("in_progress", sid)
    desk.session()
    desk.clean()
    check((folder / "clone" / "big").exists(), "an open ticket keeps its folder")
    desk.do(ticket, "force_move", "director", state="audit", assignee="audit")
    desk.clean()
    check(folder.exists(), "while Audit reads it too")
    other = desk.ticket("done", sid)
    desk.clean()
    check(folder.exists(), f"and although {other}, which the session was for too, is done")
    desk.finish(ticket)
    desk.clean()
    check(not folder.exists(), "it goes once both are")

    sid, folder = desk.session()
    desk.ticket("done", sid)
    desk.clean()
    check(folder.exists(), "the pane is still in the session")
    desk.session()
    desk.clean()
    check(not folder.exists(), "and has another now")

    sid, folder = desk.session()
    desk.ticket("done", sid)
    desk.session()
    child = fixture_processes.standin(["sleep", "600"], cwd=folder / "clone")
    try:
        desk.clean()
        check((folder / "clone" / "big").exists(), "a process works in it")
        desk.clean()
        said = [line for line in desk.said.lines if str(folder) in line]
        check(len(said) == 1 and f"process {child.pid} (sleep)" in said[0], f"said once: {said}")
    finally:
        child.kill()
        child.wait()
    desk.clean()
    check(not folder.exists(), "the process ended")

    sid, folder = desk.session()
    desk.ticket("done", sid)
    desk.session()
    child = fixture_processes.standin(["sleep", "600"], cwd="/", env={"PATH": "/usr/bin:/bin", "CLAUDE_CODE_SESSION_ID": sid})
    try:
        desk.clean()
        check(folder.exists(), "a command the session started still runs, elsewhere")
    finally:
        child.kill()
        child.wait()

    claude = Path(os.environ["HOME"]) / ".claude" / "sessions"
    claude.mkdir(parents=True)
    (claude / "1.json").write_text(json.dumps({"pid": os.getpid(), "sessionId": sid}))
    desk.clean()
    check(folder.exists(), "somebody resumed the session outside the panes")
    (claude / "1.json").write_text(json.dumps({"pid": 2 ** 22 + 7, "sessionId": sid}))
    desk.clean()
    check(not folder.exists(), "and has left it")

    for where in ("body", "comment"):
        sid, folder = desk.session()
        desk.ticket("done", sid)
        desk.session()
        text = f"The probe is {folder}/clone/big."
        reader = desk.ticket("in_progress", body=text if where == "body" else "")
        if where == "comment":
            desk.do(reader, "add_comment", "director", text=text)
        desk.clean()
        check(folder.exists(), f"an open ticket's {where} names it")
        desk.finish(reader)
        desk.clean()
        check(not folder.exists(), f"finished: its {where} keeps nothing")

    sid, folder = desk.session()
    desk.session()
    desk.clean()
    check(folder.exists(), "the board has the session down for no ticket")
    ahead = desk.ticket("in_progress", sid)
    desk.sql(f"UPDATE ticket_board.ticket_role_sessions SET handed_at = 'infinity' WHERE ticket_id = '{ahead}';")
    desk.clean()
    check(folder.exists(), "nor for one the pane was never given")
    desk.ticket("done", sid)
    desk.clean()
    check(not folder.exists(), "and one it was never given does not hold another's back")


def stays_for_a_session(desk: Desk) -> None:
    # The board has no name yet for the session an open ticket is in: the one the role was in then.
    earlier, old = desk.session()
    sid, folder = desk.session()
    unnamed = desk.ticket("in_progress", "")
    later, new = desk.session()
    for one in (earlier, sid, later):
        desk.ticket("done", one)
    desk.sql(f"UPDATE ticket_board.ticket_role_sessions SET handed_at = '{stamp(desk, sid)}' WHERE ticket_id = '{unnamed}';")
    desk.session()
    desk.clean()
    check(not old.exists() and folder.exists() and not new.exists(), [p.exists() for p in (old, folder, new)])
    desk.finish(unnamed)
    desk.clean()
    check(not folder.exists(), "the ticket is done")

    # Another role began a session just after: the ticket is not in that one.
    sid, folder = desk.session()
    others, theirs = desk.session("app")
    unnamed = desk.ticket("in_progress", "")
    desk.ticket("done", sid)
    desk.ticket("done", others, role="app")
    desk.session()
    desk.session("app")
    [store] = desk.state()["stores"].values()
    began = time.time() - 3600
    store.sessions[sid]["at"], store.sessions[others]["at"] = began, began + 6
    store.save()
    desk.sql(f"UPDATE ticket_board.ticket_role_sessions SET handed_at = to_timestamp({began + 5}) WHERE ticket_id = '{unnamed}';")
    desk.clean()
    check(folder.exists() and not theirs.exists(), [folder.exists(), theirs.exists()])
    desk.finish(unnamed)
    desk.clean()
    check(not folder.exists(), "and it goes with its ticket")

    sid, folder = desk.session()
    desk.ticket("done", sid)
    bound = desk.ticket("in_progress")
    desk.sql(f"INSERT INTO ticket_board.ticket_role_contexts (ticket_id, role, runtime, session_id, state) VALUES ('{bound}', 'main', 'claude', '{sid}', 'bound');")
    desk.session()
    desk.clean()
    check(folder.exists(), "an open ticket is to be resumed in it")
    desk.finish(bound)
    desk.clean()
    check(not folder.exists(), "no longer")

    # Two sessions with one folder: a fork.
    sid, folder = desk.session()
    fork, _same = desk.session(path=str(folder))
    desk.ticket("done", sid)
    still = desk.ticket("in_progress", fork)
    desk.session()
    desk.clean()
    check(folder.exists(), "the fork's ticket is open")
    desk.finish(still)
    desk.clean()
    check(not folder.exists() and sid not in desk.known() and fork not in desk.known(), "both are done")


def stamp(desk: Desk, sid: str) -> str:
    """Put the sessions known so far an hour apart, in the order they began, and say when this one's ticket was given."""
    desk.note()
    for store in desk.state()["stores"].values():
        order = sorted(store.sessions, key=lambda s: store.sessions[s]["at"])
        for index, one in enumerate(reversed(order)):
            store.sessions[one]["at"] = time.time() - 3600 * (index + 1)
        store.save()
        # The pane is typed its ticket a moment after its session began.
        given = store.sessions[sid]["at"] + 5
    return desk.sql(f"SELECT to_timestamp({given});")


def never(desk: Desk) -> None:
    stranger = desk.pads / "999999999999" / "scratchpad"
    stranger.mkdir(parents=True)
    sid, folder = desk.session()
    desk.ticket("done", sid)
    precious = desk.pads.parents[1] / "precious"
    precious.mkdir()
    (precious / "file").write_text("the User's")
    for path in (precious, f"{desk.pads}/1/scratchpad/../../../../precious", f"{desk.pads.parent}/../precious",
                 str(desk.pads).replace(f"claude-{os.geteuid()}", f"claude-{os.geteuid() + 1}") + "/1/scratchpad",
                 desk.pads / "1" / "work", desk.pads.parent / "-work-app" / "another-session" / "scratchpad", "scratchpad",
                 f"{desk.pads.parents[1]}/precious/../claude-{os.geteuid()}/s/7/scratchpad"):
        other, _path = desk.session(path=str(path))
        desk.ticket("done", other)
        check(other not in desk.known(), f"{path} is no scratchpad of this session's: {desk.known()}")
    # A record whose folder was named for another session than the one it is about.
    record = next((desk.sessions / "roles" / "main").glob("*.json"))
    mixed = json.loads(record.read_text())
    mixed["session_id"], mixed["payload"]["scratchpad_dir"] = (about := str(uuid.uuid4())), str(stranger)
    record.write_text(json.dumps(mixed))
    desk.note()
    check(mixed["payload"]["session_id"] != about and about not in desk.known(), desk.known())
    desk.ticket("done", about)
    worktree = desk.pads.parent / "-work-main" / (old := str(uuid.uuid4())) / "scratchpad"
    worktree.mkdir(parents=True)
    desk.session(path=str(worktree), sid=old)
    desk.ticket("done", old)
    # The recorded name is a link by the time it is looked at; and so is a part of the path to another.
    linked, name = desk.session()
    desk.ticket("done", linked)
    subprocess.run(["rm", "-rf", str(name)], check=True)
    name.symlink_to(precious)
    through, way = desk.session()
    desk.ticket("done", through)
    subprocess.run(["rm", "-rf", str(way.parent)], check=True)
    (precious / "scratchpad").mkdir()
    (precious / "scratchpad" / "file").write_text("the User's")
    way.parent.symlink_to(precious)
    desk.session()
    desk.clean()
    check(not folder.exists() and not worktree.exists(), "one of either shape goes")
    check(stranger.exists(), "nobody recorded this one")
    check(name.is_symlink() and way.parent.is_symlink() and (precious / "file").exists() and (precious / "scratchpad" / "file").exists(),
          "a link is not followed, nor removed")
    check(sum("refused" in line for line in desk.said.lines) == 2, desk.said.lines)


def kept_in_mind(desk: Desk) -> None:
    sid, folder = desk.session()
    desk.ticket("done", sid)
    gone, empty = desk.session()
    desk.session()
    subprocess.run(["rm", "-rf", str(empty.parent)], check=True)
    del desk.listener.__dict__["_session_scratchpads"]
    desk.clean()
    check(not folder.exists(), "a restarted listener knows whose it was")
    check(gone not in desk.known(), "a session whose folder is gone is forgotten")

    sid, folder = desk.session("app")
    desk.ticket("done", sid, role="app")
    record = next((desk.sessions / "roles" / "app").glob("*.json"))
    whole = record.read_text()
    record.write_text(whole[:40])
    desk.clean()
    check(folder.exists(), "a pane record that cannot be read ends no session")
    record.write_text(whole)

    sql, scratch.PANES_SQL = scratch.PANES_SQL, "SELECT nothing FROM nowhere"
    try:
        desk.clean()
        desk.clean()
        check(sum("were not looked at" in line for line in desk.said.lines) == 1, f"said once: {desk.said.lines}")
    finally:
        scratch.PANES_SQL = sql
    desk.session("app")
    desk.clean()
    check(not folder.exists(), "and the next pass that can look does")


PARTS = (goes, stays, stays_for_a_session, never, kept_in_mind)


def run(part) -> int:
    with tempfile.TemporaryDirectory(prefix="s1153-") as raw, temporary_cluster(prefix="s1153-", shutdown="immediate") as cluster:
        os.environ["HOME"] = str(Path(raw) / "home")
        Path(os.environ["HOME"]).mkdir()
        desk = Desk(cluster, part.__name__, Path(raw))
        try:
            part(desk)
        finally:
            desk.close()
    print(f"session_scratchpads_test {part.__name__}: ok ({CHECKS} checks)")
    return 0


def main(argv: list[str]) -> int:
    """Each part has its own cluster and process, all at once; one is run alone by its name."""
    if argv:
        return run(next(part for part in PARTS if part.__name__ == argv[0]))
    children = [subprocess.Popen([sys.executable, "-B", __file__, part.__name__], preexec_fn=fixture_processes.child_dies_with_this_process(signal.SIGTERM)) for part in PARTS]
    return 1 if any([child.wait() for child in children]) else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
