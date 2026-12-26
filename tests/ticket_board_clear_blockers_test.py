#!/usr/bin/env python3
"""SYRD-1171: `set-blockers --clear` removes a ticket's blockers and their reason, and nothing else.

Before this change the Director could not remove a ticket's last blocker: `--blocked-by ''` was refused by the CLI
without a reason, and by the board with one ("set_blockers needs something to wait on"), and edit-fields cannot
change blocked_by. The board itself always allowed clearing; only the command line did not offer it.

Driven against a real cluster through the real HTTP server, the real write client and the real CLI parser, because
the refusals are split across all three: the CLI refuses the empty reason, the server refuses an empty list with a
reason, and the database refuses to drop an external blocker that still stands.

Checks:
- the CLI refusals that must stay (no flags, a list without a reason, --clear with either);
- the three board refusals the ticket names, each unchanged by the new option;
- clearing a local blocker, the list and the reason both emptied, in the database as well as the API;
- clearing while an operator blocker stands is refused and names release-external-blocker, the blocker stays, and
  after the release the clear goes through;
- a ticket whose blocker was cleared is told to its owner the way a ticket whose blocker resolved is.
"""

from __future__ import annotations

import contextlib
import io
import json
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(ROOT / "tests"))

from tmux_bus_isolation import isolate_tmux_bus  # noqa: E402

isolate_tmux_bus()

import ticket_board_write_api_test as t  # noqa: E402
from scripts.ticket_board import write_cli  # noqa: E402
from scripts.ticket_board.blocker_request import set_blocker_request  # noqa: E402
from scripts.ticket_board import write_client as wc  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402

OPERATOR = "operator:tester"


def parse(argv: list[str]):
    parser = write_cli._build_parser()
    args = parser.parse_args(argv)
    write_cli.resolve_free_text_arguments(args, parser)
    return parser, args


def request(argv: list[str]) -> dict[str, object]:
    """What the CLI would send for this set-blockers command line."""
    parser, args = parse(argv)
    return set_blocker_request(args, parser)


def refusal(argv: list[str]) -> str:
    """The message the CLI prints when it refuses this command line, without exiting the test."""
    buffer = io.StringIO()
    try:
        with contextlib.redirect_stderr(buffer):
            request(argv)
    except SystemExit:
        return buffer.getvalue()
    return ""


def cli_help() -> str:
    buffer = io.StringIO()
    try:
        with contextlib.redirect_stdout(buffer):
            write_cli._build_parser().parse_args(["set-blockers", "--help"])
    except SystemExit:
        pass
    return buffer.getvalue()


def cli(base: str, token: str, role: str, *argv: str) -> tuple[int, str]:
    """The real ticket-board-write command line, over HTTP, as `role`: the dispatch the refusals sit in."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = write_cli.main(["--board-url", base, "--caller-role", role, f"--write-token={token}", *argv])
        except SystemExit as exc:
            code = int(exc.code or 0)
    return code, out.getvalue() + err.getvalue()


def psql_value(conn: str, sql: str) -> str:
    return t.psql(conn, sql).strip()


def main() -> int:
    checks = 0
    with temporary_cluster(prefix="syrd1171-clear-blockers-", shutdown="immediate") as cluster:
        root, sock, port = cluster.root, cluster.socket_dir, cluster.port
        db = "syrd1171_clear_blockers"
        admin = t.conninfo(sock, port, db)
        t.run(["createdb", "-h", str(sock), "-p", str(port), "-U", "postgres", db])
        t.psql(admin, t.SCHEMA_PATH.read_text(encoding="utf-8"))
        t.create_roles(admin)
        t.psql(admin, t.RBAC_PATH.read_text(encoding="utf-8"))
        # One active ticket per owner, so serial focus does not hold back any notice under test.
        t.seed_postgres_ticket(admin, "PGU-1", title="Ticket PGU-1", state="analysis", assignee="director", commit_exempt=True)
        t.seed_postgres_ticket(admin, "PGU-2", title="Ticket PGU-2", state="in_progress", assignee="app", commit_exempt=True)
        t.seed_postgres_ticket(admin, "PGU-3", title="Ticket PGU-3", state="in_progress", assignee="ops", commit_exempt=True)
        t.seed_postgres_ticket(admin, "PGU-5", title="Ticket PGU-5", state="in_progress", assignee="main", commit_exempt=True)
        t.seed_postgres_ticket(admin, "PGU-6", title="Ticket PGU-6", state="in_progress", assignee="perf", commit_exempt=True)
        (root / "frames").mkdir(exist_ok=True)
        (root / "assets").mkdir(exist_ok=True)
        app = t.TicketBoardApp(
            root / "frames", root / "assets", project="cerulean", ticket_prefix="PGU",
            database_url=t.conninfo(sock, port, db, t.SERVICE_ROLE),
        )
        server = t.TicketBoardServer(("127.0.0.1", 0), app, director_notifier=t.QuietNotifier())
        t.TEST_WRITE_TOKEN = server.write_token
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"

        def client(caller: str) -> wc.TicketBoardWriteClient:
            #: socket_path=None: this can only reach the disposable board above.
            return wc.TicketBoardWriteClient(base, caller, socket_path=None, write_token=t.TEST_WRITE_TOKEN or "")

        def blockers_of(ticket_id: str) -> tuple[list[str], str]:
            row = app.get_ticket(ticket_id)
            return list(row.get("blocked_by") or []), str(row.get("blocked_reason") or "")

        def queued(ticket_id: str) -> list[dict[str, object]]:
            raw = psql_value(admin, f"""
SELECT coalesce(jsonb_agg(jsonb_build_object('id', id, 'kind', kind, 'target_role', target_role, 'message', message) ORDER BY id), '[]'::jsonb)::text
FROM ticket_board.ticket_notification_queue WHERE ticket_id = '{ticket_id}';
""")
            return json.loads(raw)

        def new_since(ticket_id: str, before: list[dict[str, object]]) -> list[dict[str, object]]:
            seen = {int(item["id"]) for item in before}
            return [item for item in queued(ticket_id) if int(item["id"]) not in seen]

        try:
            director = client("director")

            # 1. The CLI: what it sends, and what it refuses. Only --clear sends an empty list and reason.
            assert request(["set-blockers", "PGU-2", "--clear"]) == {"blocked_by": [], "blocked_reason": ""}
            checks += 1
            assert request(["set-blockers", "PGU-2", "--blocked-by", "PGU-1", "--blocked-reason", "waiting"]) == {
                "blocked_by": ["PGU-1"], "blocked_reason": "waiting"}
            checks += 1
            for argv, fragment, label in (
                (["set-blockers", "PGU-2", "--clear", "--blocked-by", "PGU-1"], "removes every blocker", "clear with a blocker"),
                (["set-blockers", "PGU-2", "--clear", "--blocked-reason", "why"], "removes every blocker", "clear with a reason"),
                (["set-blockers", "PGU-2", "--blocked-by", "PGU-1"], "--clear", "blocker without a reason"),
                (["set-blockers", "PGU-2", "--blocked-by", "", "--blocked-reason-file", "/nonexistent-syrd1171"],
                 "no such file", "blocker with a missing reason file"),
                (["set-blockers", "PGU-2", "--blocked-by", ""], "must not be empty", "empty blocker, no reason"),
                (["set-blockers", "PGU-2"], "needs --blocked-by", "neither --blocked-by nor --clear"),
                (["set-blockers", "PGU-2", "--blocked-reason", "why"], "needs --blocked-by", "reason alone"),
            ):
                message = refusal(argv)
                assert message, (label, "no refusal")
                assert fragment in message, (label, message[-200:])
                checks += 1
            assert "--clear" in cli_help(), "help does not name --clear"
            checks += 1

            # 2. The three board refusals the ticket names, each still in place.
            director.set_blockers("PGU-2", blocked_by=["PGU-1"], blocked_reason="waiting on PGU-1")
            assert blockers_of("PGU-2") == (["PGU-1"], "waiting on PGU-1"), blockers_of("PGU-2")
            checks += 1
            try:
                director.set_blockers("PGU-2", blocked_by=[""], blocked_reason="a reason with nothing to wait on")
            except wc.TicketBoardWriteError as exc:
                assert "needs something to wait on" in str(exc) and "--clear" in str(exc), str(exc)
            else:
                raise AssertionError("a reason with an empty blocker list was accepted")
            checks += 1
            try:
                director.edit_fields("PGU-2", {"blocked_by": []})
            except wc.TicketBoardWriteError as exc:
                assert "cannot update: blocked_by" in str(exc), str(exc)
            else:
                raise AssertionError("edit-fields changed blocked_by")
            checks += 1
            assert blockers_of("PGU-2") == (["PGU-1"], "waiting on PGU-1"), "a refusal changed the blockers"
            checks += 1

            # 3. Clearing a local blocker: the list and the reason both go, in the API and in the database.
            director.set_blockers("PGU-2", **request(["set-blockers", "PGU-2", "--clear"]))
            assert blockers_of("PGU-2") == ([], ""), blockers_of("PGU-2")
            assert psql_value(admin, "SELECT count(*) FROM ticket_board.ticket_blockers WHERE ticket_id = 'PGU-2';") == "0"
            checks += 2

            # 3b. The same through the command's own dispatch: set, then clear, then the refusal the dispatch prints.
            code, output = cli(base, t.TEST_WRITE_TOKEN or "", "director", "set-blockers", "PGU-2",
                               "--blocked-by", "PGU-1", "--blocked-reason", "waiting on PGU-1")
            assert code == 0 and blockers_of("PGU-2") == (["PGU-1"], "waiting on PGU-1"), (code, output, blockers_of("PGU-2"))
            code, output = cli(base, t.TEST_WRITE_TOKEN or "", "director", "set-blockers", "PGU-2", "--clear")
            assert code == 0 and blockers_of("PGU-2") == ([], ""), (code, output, blockers_of("PGU-2"))
            code, output = cli(base, t.TEST_WRITE_TOKEN or "", "director", "set-blockers", "PGU-2",
                               "--clear", "--blocked-by", "PGU-1")
            assert code != 0 and "removes every blocker" in output, (code, output)
            checks += 3

            # 4. An operator blocker stands: --clear is refused and names the release; the wait is kept.
            director.set_blockers("PGU-3", blocked_by=[OPERATOR], blocked_reason="waiting on the operator")
            try:
                director.set_blockers("PGU-3", **request(["set-blockers", "PGU-3", "--clear"]))
            except wc.TicketBoardWriteError as exc:
                assert "release-external-blocker" in str(exc) and "stands" in str(exc), str(exc)
            else:
                raise AssertionError("--clear removed a standing operator blocker")
            code, output = cli(base, t.TEST_WRITE_TOKEN or "", "director", "set-blockers", "PGU-3", "--clear")
            assert code != 0 and "release-external-blocker" in output and "stands" in output, (code, output)
            checks += 1
            assert blockers_of("PGU-3") == ([OPERATOR], "waiting on the operator"), blockers_of("PGU-3")
            checks += 2

            # Released, the same clear goes through.
            director.release_external_blocker("PGU-3", ref=OPERATOR, reason="the operator answered")
            director.set_blockers("PGU-3", **request(["set-blockers", "PGU-3", "--clear"]))
            assert blockers_of("PGU-3") == ([], ""), blockers_of("PGU-3")
            checks += 1

            # 5. Handed to the owner the way a resolved blocker hands it over.
            #    PGU-5 and PGU-6 both wait on PGU-1. PGU-6's wait is cleared; PGU-5's resolves.
            director.set_blockers("PGU-5", blocked_by=["PGU-1"], blocked_reason="waiting on PGU-1")
            director.set_blockers("PGU-6", blocked_by=["PGU-1"], blocked_reason="waiting on PGU-1")
            # The "new ticket" notices seeded above are undelivered history. Left queued they suppress the
            # owner's notice for the same ticket, so they are removed, as the blocked-handoff suite does.
            t.psql(admin, "DELETE FROM ticket_board.ticket_notification_queue WHERE ticket_id IN ('PGU-5', 'PGU-6');")
            pgu5_before, pgu6_before = queued("PGU-5"), queued("PGU-6")
            director.set_blockers("PGU-6", **request(["set-blockers", "PGU-6", "--clear"]))
            cleared = new_since("PGU-6", pgu6_before)
            service = t.conninfo(sock, port, db, t.SERVICE_ROLE)
            t.psql(
                service,
                "SELECT set_config('ticket_board.caller_role', 'director', false);\n"
                "SELECT set_config('ticket_board.force_move', 'on', true);\n"
                "SELECT ticket_board.force_move('PGU-1', 'done', 'director', false);\n",
            )
            resolved = new_since("PGU-5", pgu5_before)
            assert cleared, "clearing the only blocker notified nobody"
            assert resolved, "resolving the blocker notified nobody"
            # Each is the same hand-over, to its own owner: a transition notice that names the ticket as new work.
            assert [item["kind"] for item in cleared] == ["transition"] == [item["kind"] for item in resolved], (cleared, resolved)
            assert [item["target_role"] for item in cleared] == ["perf"], cleared
            assert [item["target_role"] for item in resolved] == ["main"], resolved
            assert all(item["message"].startswith("New ticket for you: PGU-") for item in cleared + resolved), (cleared, resolved)
            assert blockers_of("PGU-6") == ([], ""), blockers_of("PGU-6")
            checks += 6
        finally:
            server.shutdown()
            thread.join(timeout=5)
    print(f"ticket_board_clear_blockers_test: {checks} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
