#!/usr/bin/env python3
"""SYRD-1179: while a drain stands, the board says Draining until everyone is idle, and Drained then.

A production-built board, the real server and listener, and real role panes in a private tmux server, each running a
stand-in provider that starts commands the way a CLI's tool does: in a session of their own. Pane states are the hook
files the listener reads.

* a role in a turn, and the Director in one, keep it Draining, named with their ticket;
* a background run after the turn ended keeps it Draining; one left by a ticket that is no longer the role's does not,
  and is named;
* a role with no pane is idle; one whose state is unknown is not, and is named;
* a publication in progress keeps it Draining;
* Drained needs the idleness to hold, and a turn between two looks starts that again;
* a record the listener has not renewed, or one from before a change of mode, reads Draining;
* the listener's own thread keeps the answer current, `ticket-board-read pause` prints it, and nothing is typed.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path
import fixture_processes  # noqa: E402
from tmux_bus_isolation import isolate_tmux_bus  # noqa: E402

isolate_tmux_bus()  # the run's owner starts processes before main() does (SYRD-1270)

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

CHECKS = 0
#: The suite's own tmux socket, named in every call, under a TMUX_TMPDIR of its own.
SOCKET = "drain1179"


def private_tmux(args: list[str], **kwargs) -> subprocess.CompletedProcess:
    """The gate's and listener's tmux calls, sent to the suite's server."""
    assert args[0] == "tmux", args
    return subprocess.run(["tmux", "-L", SOCKET, *args[1:]], **kwargs)


PROVIDER = """
import json, subprocess, sys, time
from pathlib import Path
spool, running = Path(sys.argv[1]), []
while True:
    for request in sorted(spool.glob("*.run")):
        asked = json.loads(request.read_text())
        child = subprocess.Popen(asked["argv"], cwd=asked["cwd"], start_new_session=True)
        running.append(child)
        request.with_suffix(".pid").write_text(str(child.pid))
        request.unlink()
    for child in running:
        child.poll()
    if (spool / "moving").exists():
        print(time.monotonic(), flush=True)  # a screen with something running in it
    time.sleep(0.05)
"""


def check(condition: object, detail: object) -> None:
    global CHECKS
    CHECKS += 1
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")


def wait_for(found, detail: str, seconds: float = 30.0):
    deadline = time.monotonic() + seconds
    while True:
        value = found()
        if value:
            return value
        if time.monotonic() > deadline:
            check(False, detail)
        time.sleep(0.1)


class Rig:
    """One board, its server, a listener with a real pane gate, and the panes it looks at."""

    def __init__(self, fixture, cluster, work: Path, nl) -> None:
        from assigned_implementation_queue_test import build_board, workflow

        self.fixture, self.work, self.nl = fixture, work, nl
        self.admin = build_board(fixture, cluster, ROOT, "board")
        self.app = fixture.TicketBoardApp(cluster.root / "frames", cluster.root / "assets", project="pgu",
                                          ticket_prefix="PGU", database_url=fixture.conninfo(
                                              cluster.socket_dir, cluster.port, "board", fixture.SERVICE_ROLE))
        document = workflow(ROOT)
        self.runtimes = {}
        for role in document["roles"]:
            if role.get("runtime"):
                role["runtime"] = "claude"
                self.runtimes[role["name"]] = "claude"
        self.app.apply_workflow(document, expected_revision=0, dry_run=False, caller_role="director")
        self.server = fixture.TicketBoardServer(("127.0.0.1", 0), self.app, director_notifier=fixture.QuietNotifier())
        fixture.TEST_WRITE_TOKEN = self.server.write_token
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.listener_url = fixture.conninfo(cluster.socket_dir, cluster.port, "board", "ticket_board_listener")
        self.store = nl.PaneHookStateStore(work / "state")
        self.sent: list[tuple[str, str]] = []
        self.gate = nl.PaneActivityGate(state_store=self.store, role_runtimes=dict(self.runtimes),
                                        cursor_position_runner=private_tmux, capture_pane_runner=private_tmux,
                                        pane_pid_runner=private_tmux)
        # The panes this board declares, whatever project the shell running the test belongs to.
        self.gate.role_targets = {role: f"pgu-{role}:0.0" for role in self.runtimes}
        self.gate.director_target = "pgu-director:0.0"
        self.gate.LAUNCHER_SEED_SETTLE_SECONDS = 0.3  # what a provider starts itself, a test's need not wait 10 s for
        self.listener = nl.TicketBoardNotifyListener(
            conninfo=self.listener_url, project="pgu", activity_gate=self.gate.is_working, poll_seconds=1,
            target_exists=lambda target: nl.tmux_target_exists(target, runner=private_tmux),
            sender=lambda target, message: self.sent.append((target, message)) or {})
        self.listener.role_targets = dict(self.gate.role_targets)
        self.commands: list[int] = []
        (work / "provider.py").write_text(PROVIDER)

    def sql(self, statement: str) -> str:
        return self.fixture.psql(self.admin, statement).strip()

    def tmux(self, *args: str) -> str:
        return subprocess.run(["tmux", "-L", SOCKET, *args], check=True, capture_output=True, text=True,
                              timeout=20).stdout

    def pane(self, role: str, *, state: str | None = "idle") -> None:
        spool = self.work / f"spool-{role}"
        spool.mkdir(exist_ok=True)
        self.tmux("new-session", "-d", "-x", "120", "-y", "40", "-s", f"pgu-{role}",
                  sys.executable, str(self.work / "provider.py"), str(spool))
        time.sleep(0.5)  # past what the gate counts as the provider's own start
        if state:
            self.turn(role, state)

    def no_pane(self, role: str) -> None:
        self.tmux("kill-session", "-t", f"=pgu-{role}")

    def turn(self, role: str, state: str) -> None:
        source = {"busy": "claude.UserPromptSubmit", "idle": "claude.Stop",
                  "blocked": "claude.Notification.permission_prompt"}[state]
        self.store.write(f"pgu-{role}:0.0", state, source=source)

    def command(self, role: str, *argv: str, cwd: Path | None = None) -> int:
        spool = self.work / f"spool-{role}"
        name = f"c{len(self.commands)}"
        (spool / f"{name}.tmp").write_text(json.dumps({"argv": list(argv), "cwd": str(cwd or self.work)}))
        (spool / f"{name}.tmp").rename(spool / f"{name}.run")
        pid = int(wait_for(lambda: (spool / f"{name}.pid").exists() and (spool / f"{name}.pid").read_text(),
                           f"{role}'s provider did not start {argv}"))
        self.commands.append(pid)
        return pid

    def end(self, pid: int) -> None:
        os.kill(pid, 15)
        wait_for(lambda: not Path(f"/proc/{pid}").exists(), f"command {pid} did not end")

    def connect(self):
        import psycopg

        return psycopg.connect(self.listener_url, autocommit=True)

    def status(self) -> dict:
        with urllib.request.urlopen(self.base + "/api/work-pause", timeout=10) as response:
            return json.loads(response.read())

    def drain(self) -> dict:
        return self.status().get("drain") or {}

    def pause(self, mode: str = "drain") -> int:
        self.fixture.post_json(self.base, "/api/tickets/actions/pause_work", {"mode": mode, "reason": "reboot"},
                               caller="user")
        return int(self.sql("SELECT id FROM ticket_board.work_pauses WHERE ended_at IS NULL;"))

    def resume(self) -> None:
        self.fixture.post_json(self.base, "/api/tickets/actions/resume_work", {}, caller="user")

    def close(self) -> None:
        for pid in self.commands:
            try:
                os.kill(pid, 9)
            except ProcessLookupError:
                pass
        subprocess.run(["tmux", "-L", SOCKET, "kill-server"], capture_output=True, timeout=20)
        self.server.shutdown()
        self.server.server_close()


@contextmanager
def rig():
    from tmux_bus_isolation import isolate_tmux_bus

    isolate_tmux_bus()
    import ticket_board_write_api_test as fixture
    from scripts.ticket_board import notify_listener as nl
    from temporary_cluster import temporary_cluster

    check(Path(nl.__file__).resolve().is_relative_to(ROOT), nl.__file__)
    work = Path(tempfile.mkdtemp(prefix="d1179.", dir="/tmp"))
    outer = {key: os.environ.pop(key, None) for key in ("TMUX", "TMUX_PANE")}
    old_tmpdir = os.environ.get("TMUX_TMPDIR")
    os.environ["TMUX_TMPDIR"] = str(work)  # a tmux server of this test's own: no live pane is ever looked at
    try:
        with temporary_cluster(prefix="d1179", shutdown="immediate") as cluster:
            made = Rig(fixture, cluster, work, nl)
            try:
                yield made
            finally:
                made.close()
    finally:
        os.environ.update({key: value for key, value in outer.items() if value is not None})
        if old_tmpdir is None:
            os.environ.pop("TMUX_TMPDIR", None)
        else:
            os.environ["TMUX_TMPDIR"] = old_tmpdir
        shutil.rmtree(work, ignore_errors=True)


def worktree(work: Path, name: str) -> Path:
    """A worktree git has registered under the ticket's name, which is how a command is tied to a ticket."""
    repo, tree = work / "repo", work / name
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}
    if not repo.exists():
        subprocess.run(["git", "init", "-q", str(repo)], check=True, env=env)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "--allow-empty", "-m", "base"], check=True, env=env)
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", "--detach", str(tree)], check=True, env=env)
    return tree


def scenario(r: Rig) -> None:

    def seed(ticket: str, state: str, assignee: str) -> None:
        r.fixture.seed_postgres_ticket(r.admin, ticket, title=ticket, state=state, assignee=assignee, commit_exempt=True)

    def move(ticket: str, state: str, assignee: str) -> None:
        r.sql("BEGIN; SET LOCAL session_replication_role = replica; "
              f"UPDATE ticket_board.tickets SET state = '{state}', assignee = '{assignee}' WHERE id = '{ticket}'; COMMIT;")

    seed("PGU-1", "in_progress", "main")
    for role in ("director", "main"):
        r.pane(role)
    check("drain" not in r.status(), "nothing is said about a drain while there is none")
    pause = r.pause()
    first = r.drain()
    check(first.get("state") == "draining" and "has not looked" in first["detail"][-1],
          f"before the listener has looked, a drain reads draining, not drained: {first}")
    from scripts.ticket_board import drain_watch, execution_lease_pass, publisher, publisher_pass

    real = drain_watch.HOLD_SECONDS, drain_watch.GAP_SECONDS
    check(real == (5.0, 10.0), f"Drained needs a few seconds of idleness: {real}")
    drain_watch.HOLD_SECONDS, drain_watch.GAP_SECONDS = 0.8, 3.0  # the same rules, sooner

    with r.connect() as conn:
        r.listener.refresh_workflow(conn)
        def look() -> dict:
            drain_watch.look(r.listener, conn, pause)
            return r.drain()

        def held() -> dict:
            """A look once the hold has passed."""
            time.sleep(drain_watch.HOLD_SECONDS + 0.2)
            return look()

        def settled() -> dict:
            """Two looks, the hold apart."""
            look()
            return held()

        def named(drain: dict, kind: str, role: str) -> list[dict]:
            return [e for e in drain.get(kind) or [] if e["role"] == role]

        # ------------------------------------------------ a turn, then the hold
        r.turn("main", "busy")
        seen = settled()
        entry = named(seen, "working", "main")
        check(seen["state"] == "draining" and len(entry) == 1 and entry[0]["ticket"] == "PGU-1"
              and "in a turn since" in entry[0]["why"], f"a role in a turn is named with its ticket: {seen}")
        check(any("main on PGU-1: in a turn" in line for line in seen["detail"]), f"and in words: {seen['detail']}")
        r.turn("main", "idle")
        seen = look()
        check(seen["state"] == "draining" and not seen["working"] and not seen["unknown"]
              and "waiting a few seconds" in seen["detail"][0], f"a turn just ended is not yet drained: {seen}")
        seen = held()
        check(seen["state"] == "drained" and seen["detail"] == ["Drained: everyone is idle."],
              f"idle for the hold, and a role with no pane counts as idle: {seen}")
        r.turn("main", "busy")
        r.turn("main", "idle")
        seen = look()
        check(seen["state"] == "draining", f"a turn between two looks starts the hold again: {seen}")
        check(held()["state"] == "drained", "and it drains again")
        time.sleep(drain_watch.GAP_SECONDS + 0.2)
        check(look()["state"] == "draining", "after a gap nothing is known about, the hold starts again")

        # ------------------------------------------------ blocked, and the Director
        r.turn("main", "blocked")
        check("waiting for an answer" in named(settled(), "working", "main")[0]["why"], "a blocked turn has not ended")
        r.turn("main", "idle")
        r.turn("director", "busy")
        seen = settled()
        check(seen["state"] == "draining" and named(seen, "working", "director")
              and named(seen, "working", "director")[0]["ticket"] == "",
              f"the Director at work keeps it draining: {seen}")
        r.turn("director", "idle")

        # ------------------------------------------------ a background test run
        run = r.command("main", "sleep", "311")
        seen = settled()
        entry = named(seen, "working", "main")
        check(seen["state"] == "draining" and len(entry) == 1 and entry[0]["why"].startswith("running `sleep")
              and entry[0]["ticket"] == "PGU-1", f"a run in the background is work, after the turn ended: {seen}")
        r.end(run)
        check(settled()["state"] == "drained", "once it has ended, drained")

        # ------------------------------------------------ what a finished ticket left behind
        left = r.command("main", "sleep", "312")
        real_age, execution_lease_pass.MIN_AGE_SECONDS = execution_lease_pass.MIN_AGE_SECONDS, 0.0
        try:
            execution_lease_pass.run(r.listener, conn)
        finally:
            execution_lease_pass.MIN_AGE_SECONDS = real_age
        move("PGU-1", "done", "unassigned")
        seen = settled()
        entry = named(seen, "leftovers", "main")
        check(seen["state"] == "drained" and len(entry) == 1 and entry[0]["ticket"] == "PGU-1"
              and entry[0]["why"].startswith("running `sleep"), f"a finished ticket's command holds nothing, and is named: {seen}")
        check(any(line.startswith("Left over, not waited for: main on PGU-1") for line in seen["detail"]),
              f"and in words: {seen['detail']}")
        r.end(left)

        # ...and one with no lease, as the Director's commands are: left over only if it ran when the ticket left.
        tree = worktree(r.work, "pgu-2")
        seed("PGU-2", "analysis", "director")
        seed("PGU-3", "analysis", "director")
        old = r.command("director", "sleep", "313", cwd=tree)
        time.sleep(0.2)
        move("PGU-2", "done", "unassigned")
        r.sql("UPDATE ticket_board.ticket_notification_state SET current_assignment_at = clock_timestamp() "
              "WHERE ticket_id = 'PGU-2';")
        seen = settled()
        check(seen["state"] == "drained" and named(seen, "leftovers", "director")[0]["ticket"] == "PGU-2",
              f"the Director's command left by a finished ticket is named, not waited for: {seen}")
        r.end(old)
        new = r.command("director", "sleep", "314", cwd=tree)
        seen = settled()
        check(seen["state"] == "draining" and named(seen, "working", "director"),
              f"a run started after that, in the finished ticket's worktree, is current work: {seen}")
        r.end(new)
        theirs = worktree(r.work, "pgu-3")
        held_elsewhere = r.command("director", "sleep", "315", cwd=theirs)
        time.sleep(0.2)
        move("PGU-3", "in_progress", "app")
        r.sql("UPDATE ticket_board.ticket_notification_state SET current_assignment_at = clock_timestamp() "
              "WHERE ticket_id = 'PGU-3';")
        seen = settled()
        check(seen["state"] == "draining" and named(seen, "working", "director"),
              f"a run over a ticket that is not finished is waited for, whoever holds it: {seen}")
        r.end(held_elsewhere)
        move("PGU-3", "analysis", "director")

        # ------------------------------------------------ no session, and states nobody can know
        r.pane("app", state=None)
        seen = settled()
        check(seen["state"] == "draining" and named(seen, "unknown", "app")
              and "no record of its turns" in named(seen, "unknown", "app")[0]["why"],
              f"a pane with no record is unknown, and never drained: {seen}")
        check(any(line.startswith("Unknown: app") for line in seen["detail"]), f"named in words: {seen['detail']}")
        r.turn("app", "idle")
        check(settled()["state"] == "drained", "with a turn's end recorded it is idle")
        r.store.write("pgu-app:0.0", "busy", source="claude.UserPromptSubmit", now=time.time() - 3600)
        seen = settled()
        check(seen["state"] == "draining" and "from before its session started" in named(seen, "unknown", "app")[0]["why"],
              f"a record from before the session is out of date: {seen}")
        r.store.write("pgu-app:0.0", "idle", source="claude.Stop", now=time.time() - 3600)
        seen = settled()
        check(seen["state"] == "draining" and "from before its session started" in named(seen, "unknown", "app")[0]["why"],
              f"an idle record from before the session is out of date: {seen}")
        r.turn("app", "idle")
        check(settled()["state"] == "drained", "a current turn's end clears a stale idle record")
        # A record a turn's end did not write: a session's start is also how a compaction mid-turn reports.
        r.turn("app", "busy")
        r.store.write("pgu-app:0.0", "idle", source="claude.SessionStart")
        check(settled()["state"] == "drained", "restored, and its screen still: idle")
        (r.work / "spool-app" / "moving").touch()
        time.sleep(0.3)
        seen = settled()
        check(seen["state"] == "draining" and "screen is moving" in named(seen, "unknown", "app")[0]["why"],
              f"restored, and its screen moving: unknown: {seen}")
        r.turn("app", "idle")
        check(settled()["state"] == "drained", "a turn's end is believed, whatever the screen draws")
        (r.work / "spool-app" / "moving").unlink()
        r.store.write("pgu-app:0.0", "idle", source="codex.Stop")
        seen = settled()
        check(seen["state"] == "draining" and "written by codex" in named(seen, "unknown", "app")[0]["why"],
              f"another runtime's record says nothing about this one: {seen}")

        # A turn that ended on a sub-agent still running has not ended the work.
        r.turn("app", "idle")
        record = r.store._target_path("pgu-app:0.0")
        written = json.loads(record.read_text())
        pane_pid = r.gate._pane_pid("pgu-app:0.0")

        def background(kind: str) -> None:
            record.write_text(json.dumps({**written, "background_work": {
                "pane_pid": pane_pid, "pane_start_time": 1, "session_id": "s", "tasks": [{"id": "a", "type": kind}]}}))

        background("subagent")
        seen = settled()
        check(seen["state"] == "draining" and "background work" in named(seen, "working", "app")[0]["why"]
              and "subagent" in named(seen, "working", "app")[0]["why"],
              f"a sub-agent still running is work and names its type: {seen}")
        background("workflow")
        seen = settled()
        check(seen["state"] == "draining" and "workflow" in named(seen, "working", "app")[0]["why"],
              f"a workflow still running is work and names its type: {seen}")
        background("MCP task")
        seen = settled()
        check(seen["state"] == "draining" and "MCP task" in named(seen, "working", "app")[0]["why"],
              f"an MCP task still running is work and names its type: {seen}")
        background("unexpected_future_task")
        seen = settled()
        check(seen["state"] == "draining" and "unexpected_future_task" in named(seen, "working", "app")[0]["why"],
              f"an unknown task type holds the drain and is named: {seen}")
        background("monitor")
        check(settled()["state"] == "drained", "a monitor watch does not hold a drain back")
        background("shell")
        check(settled()["state"] == "drained", "a shell it names is judged by the process walk, which finds none")
        background("local_bash")
        check(settled()["state"] == "drained", "a local_bash it names is judged by the process walk, which finds none")

        r.no_pane("app")
        check(settled()["state"] == "drained", "with its pane gone, app has no session and is idle")

        # ------------------------------------------------ a publication in progress
        release, began = threading.Event(), threading.Event()

        def publishing(_conn, ticket, **_kwargs):
            began.set()
            release.wait(30)
            return {"outcome": "published", "recorded": True}

        real_publish, publisher.publish_ticket = publisher.publish_ticket, publishing
        try:
            r.listener.publisher_held = {}
            r.listener.publisher_worker = threading.Thread(target=publisher_pass.work, args=(r.listener, ["PGU-3"]),
                                                           daemon=True)
            r.listener.publisher_worker.start()
            check(began.wait(20), "the Publisher's worker did not start")
            seen = settled()
            check(seen["state"] == "draining" and named(seen, "working", "Publisher") == [
                {"role": "Publisher", "ticket": "PGU-3", "why": "publishing"}], f"a publication holds it: {seen}")
        finally:
            release.set()
            publisher.publish_ticket = real_publish
        r.listener.publisher_worker.join(20)
        check(settled()["state"] == "drained", "published, drained again")
        # One ready and not yet picked up is about to run; one whose last run recorded nothing waits its retry out.
        due = drain_watch.publication_stage, publisher.Journal.pending
        drain_watch.publication_stage, publisher.Journal.pending = (lambda _workflow: "publication",
                                                                   lambda _journal: ["PGU-3"])
        try:
            r.listener.publisher_held = {}
            seen = settled()
            check(seen["state"] == "draining" and named(seen, "working", "Publisher")[0]["why"] == "about to publish",
                  f"a publication due holds it: {seen}")
            r.listener.publisher_held = {"PGU-3": time.monotonic() + 3600}
            check(settled()["state"] == "drained", "one held for a later retry does not")
        finally:
            drain_watch.publication_stage, publisher.Journal.pending = due

        # ------------------------------------------------ an old answer is not an answer
        r.sql("UPDATE ticket_board.work_pause_drain SET seen_at = clock_timestamp() - interval '20 seconds';")
        stale = r.drain()
        check(stale["state"] == "draining" and "has not looked" in stale["detail"][-1],
              f"a look the listener has not renewed reads draining: {stale}")
        check(settled()["state"] == "drained", "looked at again, drained")
        r.pause("stop")
        check("drain" not in r.status(), "stop now is not a drain")
        check(drain_watch.look(r.listener, conn, pause) and r.drain() == {}, "and nothing is said during one")
        r.pause("drain")
        changed = r.drain()
        check(changed["state"] == "draining" and "has not looked" in changed["detail"][-1],
              f"a look from before the change to drain says nothing about now: {changed}")
        r.resume()
        check("drain" not in r.status(), "resumed, nothing is said")
    check(not r.sent, f"the looks typed nothing: {r.sent}")

    # ---------------------------------------------------- the listener's own thread, and the CLI
    r.turn("main", "busy")
    stop = r.listener.stop_event
    loop = threading.Thread(target=r.listener.run_forever, daemon=True)
    loop.start()
    try:
        r.pause()
        wait_for(lambda: any(e["role"] == "main" for e in r.drain().get("working") or []),
                 f"the listener's thread looks on its own: {r.drain()}")
        r.turn("main", "idle")
        wait_for(lambda: r.drain()["state"] == "drained", f"and keeps the answer current: {r.drain()}")
        env = {k: v for k, v in os.environ.items() if not k.startswith(("TICKET_BOARD_", "PGU_"))}
        shown = subprocess.run([sys.executable, str(ROOT / "scripts/ticket-board-read"), "--board-url", r.base, "pause"],
                               capture_output=True, text=True, timeout=30, env=env).stdout
        check("\n  Drained: everyone is idle.\n" in shown, f"ticket-board-read pause prints it: {shown}")
        r.turn("main", "busy")
        wait_for(lambda: r.drain()["state"] == "draining", f"a new turn turns it back: {r.drain()}")
        r.resume()
        wait_for(lambda: not any(t.name == "ticket-board-drain-watch" for t in threading.enumerate()),
                 "the look ends with the drain")
    finally:
        stop.set()
        r.sql("SELECT pg_notify('ticket_state_changed', '');")
        loop.join(30)


def main() -> int:
    with rig() as made:
        scenario(made)
    print(f"drain_watch_test: OK ({CHECKS} checks)")
    return 0


if __name__ == "__main__":
    raise SystemExit(fixture_processes.owned_main(main))  # SYRD-1270: nothing it starts outlives it
