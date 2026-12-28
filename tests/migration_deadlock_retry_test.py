#!/usr/bin/env python3
"""SYRD-1242: a migration that loses a deadlock to the running board is applied again.

`ticket-board-migrate` runs while the board service is still up. pgu1120 takes `ticket_blockers` and then asks for
`tickets`; a board read holding `tickets` that then asks for `ticket_blockers` closes the cycle, and when
PostgreSQL ended the migration the deploy failed.

The deadlock is made on purpose: a session reads the two tables in the board's order, in one transaction, and asks
for the second only once the migration is waiting for the first. Its deadlock check is set far off, so the
migration is always the one ended.

The server is started able to speak German: where a case sets the database's messages to it, the deadlock is still
recognised because the applying session asks for English.
"""

from __future__ import annotations

import io
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from contextlib import redirect_stderr
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

from tmux_bus_isolation import isolate_tmux_bus  # noqa: E402

isolate_tmux_bus()
import ticket_board_write_api_test as t  # noqa: E402
from scripts.ticket_board import database_admin  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402

RUNNER = ROOT / "scripts/ticket-board-migrate"
SERVICE = ROOT / "scripts/ticket-board-service.sh"
LISTENER_SERVICE = ROOT / "scripts/ticket-board-notify-listener-service.sh"
LIBRARY = ROOT / "scripts/ticket-board-psql-retry.sh"
REAL = ROOT / "scripts/ticket_board/migrations/pgu1120_syrd1150_hand_over_after_hold.sql"
#: pgu1120's lock order in its barest form.
CROSSING = ("LOCK TABLE ticket_board.ticket_blockers IN ACCESS EXCLUSIVE MODE;\n"
            "LOCK TABLE ticket_board.tickets IN ACCESS EXCLUSIVE MODE;\n")
RETRY = "lost a deadlock to the running board"
CHECKS = 0
#: Root's database step, without the account switch and against the test's cluster: argv is the source tree, the
#: release and the connection.
AS_ROOT = """
import os, subprocess, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from scripts.ticket_board import database_admin, privileged_operations
privileged_operations.TRUSTED_OWNER_UID = os.getuid()
release, admin = Path(sys.argv[2]), sys.argv[3]

def runner(command, **kwargs):
    return subprocess.run([part.replace(database_admin.admin_url("board"), admin) for part in command[4:]], **kwargs)

problems = database_admin.administer_release_database(release, "board", runner=runner,
                                                      trusted_release=lambda _name: str(release))
sys.exit("; ".join(problems) if problems else 0)
"""


def check(condition: bool, detail: str) -> None:
    global CHECKS
    assert condition, detail
    CHECKS += 1


def shapes() -> None:
    """What may be applied a second time. Each refused one is kept out by one condition alone."""
    def one_transaction(sql: str) -> bool:
        return subprocess.run(["bash", "-c", f'source "{LIBRARY}"; one_transaction'], input=sql, text=True,
                              timeout=60).returncode == 0

    body = "DO $do$\nBEGIN\n    PERFORM 1;\nEND;\n$do$;\nDO $$ BEGIN NULL; END; $$;\n"
    for label, sql in (
            ("plain", "BEGIN;\nSELECT 1;\nCOMMIT;\n"),
            ("commented", "-- COMMIT;\n\nBEGIN; -- END;\nSELECT 1;\nCOMMIT;  \n-- done\n"),
            ("function bodies", f"BEGIN;\n{body}COMMIT;\n"),
            ("a column called commit", "BEGIN;\nCREATE TABLE x (\n    commit text,\n    end_at int\n);\nCOMMIT;\n"),
            ("quotes and comments", "/* don't */\nBEGIN;\nSELECT 'it''s -- text', '/* $$', 'a\nEND;\nb';\nCOMMIT;\n"),
            ("pgu1120", REAL.read_text()),
            ("rbac.sql", t.RBAC_PATH.read_text())):
        check(one_transaction(sql), f"{label} is one transaction")
    for label, sql in (
            ("a statement before BEGIN", "SELECT 0;\nBEGIN;\nSELECT 1;\nCOMMIT;\n"),
            ("a statement after COMMIT", "BEGIN;\nSELECT 1;\nCOMMIT;\nSELECT 2;\n"),
            ("two transactions", "BEGIN;\nCOMMIT;\nBEGIN;\nCOMMIT;\n"),
            ("a COMMIT inside a line", "BEGIN;\nSELECT 1; COMMIT;\nSELECT 2;\nCOMMIT;\n"),
            ("a BEGIN inside a line", "BEGIN;\nSELECT 1; BEGIN;\nCOMMIT;\n"),
            ("a COMMIT after a body", f"BEGIN;\nDO $$ BEGIN END $$; COMMIT;\nSELECT 2;\nCOMMIT;\n"),
            ("a psql command", "BEGIN;\n\\i more.sql\nCOMMIT;\n"),
            ("a COMMIT before a comment", "BEGIN;\nCOMMIT /* c */;\nSELECT 2;\nCOMMIT;\n"),
            ("a COMMIT between two quoted $$", "BEGIN;\nSELECT '$$';\nCOMMIT;\nSELECT '$$';\nCOMMIT;\n"),
            ("PREPARE TRANSACTION", "BEGIN;\nPREPARE TRANSACTION 'x';\nSELECT 2;\nCOMMIT;\n"),
            *((end, f"BEGIN;\nSELECT 1;\n{end}\nSELECT 2;\nCOMMIT;\n") for end in
              ("END;", "ABORT;", "COMMIT WORK;", "COMMIT AND CHAIN;", "END TRANSACTION;", "ROLLBACK;"))):
        check(not one_transaction(sql), f"{label}: not one transaction")


class Reader:
    """A board read that takes `tickets`, then `ticket_blockers`, and can be told when to take the second."""

    def __init__(self, conn: str) -> None:
        self.proc = subprocess.Popen(["psql", "-X", "-q", "-tA", "-v", "ON_ERROR_STOP=1", conn],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.say("SET deadlock_timeout = '120s';\n")

    def say(self, sql: str) -> None:
        self.proc.stdin.write(sql)
        self.proc.stdin.flush()

    def hear(self, word: str) -> None:
        line = self.proc.stdout.readline().strip()
        check(line == word, f"the board-like reader was served: wanted {word!r}, got {line!r}")

    HOLD = "BEGIN; SELECT 'held' FROM (SELECT count(*) FROM ticket_board.tickets) x;\n"
    CROSS = "SELECT 'crossed' FROM (SELECT count(*) FROM ticket_board.ticket_blockers) x; COMMIT;\n"

    def close(self) -> None:
        self.proc.stdin.close()
        self.proc.wait(timeout=60)


def against_reader(admin: str, command: list[str], env: dict[str, str], times: int) -> tuple[int, str]:
    """Run `command` while a reader crosses its locks, on its first `times` attempts."""
    reader = Reader(admin)
    reader.say(Reader.HOLD)
    reader.hear("held")
    proc = subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    for crossing in range(times):
        while proc.poll() is None and not t.psql(
                admin, "SELECT 1 FROM pg_locks WHERE NOT granted AND mode <> 'AccessShareLock' "
                       "AND relation = 'ticket_board.tickets'::regclass LIMIT 1;"):
            time.sleep(0.02)
        check(proc.poll() is None, f"the command waits for tickets (crossing {crossing + 1})")
        # The next hold goes in with the crossing, so it is in place before the next attempt.
        reader.say(Reader.CROSS + (Reader.HOLD if crossing + 1 < times else ""))
        reader.hear("crossed")
        if crossing + 1 < times:
            reader.hear("held")
    output = proc.communicate(timeout=300)[0]
    reader.close()
    return proc.returncode, output


def main() -> int:
    signal.alarm(900)  # a hang guard, not a time limit
    shapes()
    os.environ["LANGUAGE"] = "de"  # for the server started below; C messages stay English
    with temporary_cluster(prefix="syrd1242-", shutdown="immediate") as cluster, \
            tempfile.TemporaryDirectory(prefix="syrd1242-files-") as scratch_name:
        sock, port, scratch = cluster.socket_dir, cluster.port, Path(scratch_name)
        db = "migration_deadlock"
        admin = t.conninfo(sock, port, db)
        t.run(["createdb", "-h", str(sock), "-p", str(port), "-U", "postgres", db])
        t.psql(admin, t.SCHEMA_PATH.read_text())
        t.create_roles(admin)
        t.psql(admin, t.RBAC_PATH.read_text())
        # New sessions: the migration's. Long enough for the reader to cross before its check.
        t.psql(admin, f"ALTER DATABASE {db} SET deadlock_timeout = '3s';")

        def messages(locale: str) -> None:
            t.psql(admin, f"ALTER DATABASE {db} SET lc_messages = '{locale}';")

        def german() -> None:
            messages("en_US.UTF-8")
            said = subprocess.run(["psql", "-X", admin, "-c", "SELECT 1/0"], capture_output=True, text=True,
                                  timeout=60).stderr
            check("Division durch Null" in said, f"the server speaks German here: {said}")

        messages("C")
        for name in ("frames", "assets"):
            (cluster.root / name).mkdir(exist_ok=True)
        app = t.TicketBoardApp(cluster.root / "frames", cluster.root / "assets", project="cerulean",
                               ticket_prefix="PGU", database_url=t.conninfo(sock, port, db, t.SERVICE_ROLE))
        server = t.TicketBoardServer(("127.0.0.1", 0), app, director_notifier=t.QuietNotifier())
        threading.Thread(target=server.serve_forever, daemon=True).start()
        t.seed_postgres_ticket(admin, "PGU-1", title="Read me", state="analysis", assignee="director")

        def serving() -> bool:
            url = f"http://127.0.0.1:{server.server_port}/api/board"
            with urllib.request.urlopen(url, timeout=120) as response:
                return response.status == 200 and b"PGU-1" in response.read()

        def env(**extra: str) -> dict[str, str]:
            return {"PATH": os.environ["PATH"], "HOME": str(scratch), "LANG": "C.UTF-8", **extra}

        def migrate_env(directory: Path) -> dict[str, str]:
            return env(TICKET_BOARD_ADMIN_DATABASE_URL=admin, TICKET_BOARD_MIGRATIONS_DIR=str(directory))

        def directory(name: str, sql: str | None = None) -> Path:
            folder = scratch / name.removesuffix(".sql")
            folder.mkdir()
            if sql is None:
                shutil.copy(REAL, folder / name)
            else:
                (folder / name).write_text(sql)
            return folder

        def recorded(name: str) -> int:
            return int(t.psql(admin, f"SELECT count(*) FROM ticket_board.schema_migrations WHERE name = '{name}';"))

        def exists(table: str) -> bool:
            return t.psql(admin, f"SELECT to_regclass('ticket_board.{table}') IS NOT NULL;") == "t"

        try:
            check(serving(), "the board serves before the migrations")

            # -- the real migration, ended once -----------------------------------
            german()
            code, output = against_reader(admin, [str(RUNNER)], migrate_env(directory(REAL.name)), times=1)
            check(code == 0, f"the runner applies it on a later try: {output}")
            check("ERROR:  deadlock detected" in output, f"after losing the deadlock: {output}")
            check(f"{REAL.name} {RETRY} (attempt 1 of 5)" in output and output.count(RETRY) == 1,
                  f"and the log says so, once: {output}")
            check("applied 1 migration(s); 0 already recorded" in output, output)
            check(recorded(REAL.name) == 1, "recorded once")
            check(serving(), "and the board goes on serving")

            messages("C")

            # -- an ordinary SQL error --------------------------------------------
            broken = ("BEGIN;\nCREATE TABLE ticket_board.syrd1242_broken (x int);\nSELECT 1/0;\nCOMMIT;\n")
            done = subprocess.run([str(RUNNER)], env=migrate_env(directory("pgu9001_broken.sql", broken)),
                                  capture_output=True, text=True, timeout=300)
            check(done.returncode != 0, "an ordinary error fails")
            check(done.stderr.count("division by zero") == 1 and RETRY not in done.stderr,
                  f"at once: {done.stderr}")
            check(recorded("pgu9001_broken.sql") == 0 and not exists("syrd1242_broken"),
                  "with nothing recorded and nothing left")

            # -- a missing include stops before anything runs ----------------------
            include = "BEGIN;\n\\ir missing.sql\nCREATE TABLE ticket_board.syrd1242_partial (x int);\nCOMMIT;\n"
            done = subprocess.run([str(RUNNER)], env=migrate_env(directory("pgu9005_include.sql", include)),
                                  capture_output=True, text=True, timeout=300)
            check(done.returncode != 0 and "missing.sql" in done.stderr, f"a missing include fails: {done.stderr}")
            check(recorded("pgu9005_include.sql") == 0 and not exists("syrd1242_partial"),
                  "with nothing of the file run")

            # -- every try lost ----------------------------------------------------
            unlucky = f"BEGIN;\nCREATE TABLE ticket_board.syrd1242_unlucky (x int);\n{CROSSING}COMMIT;\n"
            code, output = against_reader(admin, [str(RUNNER)],
                                          migrate_env(directory("pgu9002_unlucky.sql", unlucky)), times=5)
            check(code != 0 and output.count(RETRY) == 4 and "(attempt 4 of 5)" in output,
                  f"it gives up after five tries: {code} {output}")
            check(recorded("pgu9002_unlucky.sql") == 0 and not exists("syrd1242_unlucky"), "with nothing recorded")

            # -- not one transaction: never applied twice --------------------------
            for name, split in (
                    ("pgu9003_tail.sql", f"BEGIN;\n{CROSSING}COMMIT;\nSELECT 1;\n"),
                    ("pgu9004_two.sql", f"BEGIN;\nSELECT 1;\nCOMMIT;\nBEGIN;\n{CROSSING}COMMIT;\n")):
                code, output = against_reader(admin, [str(RUNNER)], migrate_env(directory(name, split)), times=1)
                check(code != 0 and "deadlock detected" in output and RETRY not in output,
                      f"{name} is not one transaction and is not retried: {output}")
                check(recorded(name) == 0, "nor recorded")

            # -- rbac.sql, in every place a tenant's own deploy applies it ----------
            release = scratch / "tenant-release"
            (release / "scripts/ticket_board").mkdir(parents=True)
            (release / "scripts/ticket-board-migrate").write_text("#!/bin/sh\nexit 0\n")
            (release / "scripts/ticket-board-migrate").chmod(0o755)
            rbac = release / "scripts/ticket_board/rbac.sql"
            rbac.write_text(f"BEGIN;\n{CROSSING}COMMIT;\n")
            settings = dict(RBAC_SQL=str(rbac), BOARD_ROOT=str(scratch / "board"),
                            TICKET_BOARD_ADMIN_DATABASE_URL=admin, TICKET_BOARD_URL="http://127.0.0.1:9")
            german()
            for label, command, done_line in (
                    ("ensure-roles", ["bash", str(SERVICE), "ensure-roles"],
                     "[ticket-board-service] ensured ticket-board database roles"),
                    ("a deploy's database step",
                     ["bash", "-c", f'source "{SERVICE}"; apply_database_migrations_for_release "$1"', "_",
                      str(release)], "[ticket-board-service] applied ticket-board database roles"),
                    ("the listener script's ensure-roles", ["bash", str(LISTENER_SERVICE), "ensure-roles"],
                     "[ticket-board-notify-listener-service] ensured ticket-board database roles")):
                code, output = against_reader(admin, command, env(**settings), times=1)
                check(code == 0 and f"rbac.sql {RETRY} (attempt 1 of 5)" in output,
                      f"rbac.sql is applied again by {label}: {code} {output}")
                check(done_line in output, f"{label}: {output}")

            # -- root's deploy, which keeps the runner's output to itself ----------
            release = scratch / "root-release"
            (release / "scripts/ticket_board/migrations").mkdir(parents=True)
            for name, source in (
                    (database_admin.MIGRATION_RUNNER, RUNNER), (database_admin.RETRY_LIBRARY, LIBRARY),
                    ("scripts/ticket_board/migration_order.py", ROOT / "scripts/ticket_board/migration_order.py"),
                    (database_admin.RBAC_SQL, t.RBAC_PATH), (f"{database_admin.MIGRATIONS}/{REAL.name}", REAL)):
                shutil.copyfile(source, release / name)
                (release / name).chmod(0o755 if name == database_admin.MIGRATION_RUNNER else 0o644)
            (release / database_admin.MIGRATIONS).chmod(0o755)
            t.psql(admin, f"DELETE FROM ticket_board.schema_migrations WHERE name = '{REAL.name}';")
            code, output = against_reader(
                admin, [sys.executable, "-B", "-c", AS_ROOT, str(ROOT), str(release), admin], env(), times=1)
            check(code == 0 and recorded(REAL.name) == 1, f"root applies it on a later try: {code} {output}")
            check(f"{REAL.name} {RETRY} (attempt 1 of 5)" in output, f"and the deploy's output says so: {output}")
            messages("C")
            check(serving(), "the board still serves")
        finally:
            server.shutdown()

        rbac_as_root(scratch)

    print(f"migration_deadlock_retry_test: {CHECKS} checks ok")
    return 0


def rbac_as_root(scratch: Path) -> None:
    """The same rule where root applies rbac.sql (database_admin)."""
    release = scratch / "release"
    (release / "scripts/ticket_board/migrations").mkdir(parents=True)
    for name in (database_admin.MIGRATION_RUNNER, database_admin.RBAC_SQL, database_admin.RETRY_LIBRARY):
        (release / name).write_text("")

    def apply(*rbac_errors: str, runner_status: int = 0, runner_said: str = "",
              runner_times_out: bool = False) -> tuple[list[str], int, int, str]:
        """The problems, how often rbac.sql and the runner ran, and what the deploy printed."""
        errors = list(rbac_errors)
        ran: list[list[str]] = []

        def runner(command, **kwargs):
            ran.append(command)
            if not command[-1].endswith(database_admin.RBAC_SQL):
                if runner_times_out:
                    raise subprocess.TimeoutExpired(command, kwargs["timeout"], stderr=runner_said.encode())
                return SimpleNamespace(returncode=runner_status, stdout="", stderr=runner_said)
            check(command[-4:-2] == ["-c", database_admin.DEADLOCK_IN_ENGLISH], f"asked in English: {command}")
            failed = bool(errors)
            return SimpleNamespace(returncode=3 if failed else 0, stdout="",
                                   stderr=errors.pop(0) if failed else "")

        log = io.StringIO()
        with redirect_stderr(log):
            problems = database_admin.administer_release_database(
                release, "board", runner=runner, trusted_release=lambda _name: str(release))
        rbac = len([c for c in ran if c[-1].endswith(database_admin.RBAC_SQL)])
        return problems, rbac, len(ran) - rbac, log.getvalue()

    from scripts.ticket_board import privileged_operations

    owner, privileged_operations.TRUSTED_OWNER_UID = privileged_operations.TRUSTED_OWNER_UID, os.getuid()
    try:
        deadlock = "psql:rbac.sql:9: ERROR:  deadlock detected"
        problems, tries, _, log = apply(deadlock)
        check(problems == [] and tries == 2 and "(attempt 1 of 5)" in log, f"once lost, applied again: {problems} {log}")
        problems, tries, _, log = apply("ERROR:  division by zero")
        check(len(problems) == 1 and tries == 1 and log == "", f"any other error stops at once: {problems}")
        problems, tries, _, log = apply(*[deadlock] * 5)
        check(len(problems) == 1 and "deadlock detected" in problems[0] and tries == 5,
              f"and five lost tries are a failure: {tries} {problems}")

        # The runner retries its own files, so root runs it once: a second run would repeat what a file that is
        # not one transaction had already done.
        problems, rbac, runs, log = apply(runner_status=3, runner_said="psql:<stdin>:4: ERROR:  deadlock detected\n")
        check(len(problems) == 1 and runs == 1 and rbac == 0, f"the runner is not run again: {runs} {problems}")

        # What the runner says of a retry reaches the deploy's output however it ends.
        line = f"[ticket-board] pgu1_x.sql {RETRY} (attempt 1 of 5); trying it again"
        said = f"[ticket-board-migrate] apply pgu1_x.sql\n{line}\n"
        problems, _, _, log = apply(runner_said=said)
        check(problems == [] and log == line + "\n", f"when it succeeds, and only that line: {log!r}")
        problems, _, _, log = apply(runner_status=3, runner_said=said + "ERROR:  division by zero\n" + "x" * 500)
        check(len(problems) == 1 and RETRY not in problems[0] and log == line + "\n",
              f"when it fails further on than the problem shows: {log!r}")
        problems, _, _, log = apply(runner_times_out=True, runner_said=said)
        check(len(problems) == 1 and "did not run" in problems[0] and log == line + "\n",
              f"and when it times out: {problems} {log!r}")

        # The runner sources the library as the cluster superuser, so it must be root's like the rest.
        (release / database_admin.RETRY_LIBRARY).chmod(0o664)
        problems, rbac, runs, _ = apply()
        check(len(problems) == 1 and database_admin.RETRY_LIBRARY in problems[0] and rbac == runs == 0,
              f"a library somebody else can write is refused: {problems}")
    finally:
        privileged_operations.TRUSTED_OWNER_UID = owner


if __name__ == "__main__":
    raise SystemExit(main())
