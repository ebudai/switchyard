"""Boards for SYRD-1082's suites: production-built (schema.sql, companion roles, rbac.sql, the real ticket-board-migrate,
rbac.sql again), with the real HTTP server, the real notify listener with an injected sender, the CLIs' own main functions,
and a real git repository as the board's commit cache."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import router_role_board_test as rrt  # noqa: E402  (isolates the tmux bus)
import ticket_board_write_api_test as fixture  # noqa: E402
from scripts.ticket_board import read_client, ui_delegation, write_cli  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402

MIGRATION = ROOT / "scripts/ticket_board/migrations/pgu1097_syrd1082_review_measures.sql"
NAME = "zebrafinch"  # a name nothing else on a board could print
CHECKS = 0


def check(condition: object, detail: object) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


class Repo:
    """A bare commit cache with a main that moves, and candidates on it."""

    def __init__(self, root: Path):
        self.bare, self.work = root / "cache.git", root / "work"
        root.mkdir(parents=True)
        self.git(root, "init", "-q", "--bare", str(self.bare))
        self.git(root, "init", "-q", "-b", "main", str(self.work))
        self.git(self.work, "remote", "add", "origin", str(self.bare))
        self.main = [self.commit("main", None, {"shared.txt": "one\ntwo\nthree\n"})]
        self.main.append(self.commit("main", None, {"shared.txt": "zero\none\ntwo\nthree\n"}))
        self.git(self.work, "push", "-q", "origin", "main")

    @staticmethod
    def git(cwd: Path, *args: str) -> str:
        env = {**os.environ, **{f"GIT_{who}_{what}": f"t{'@example.com' if what == 'EMAIL' else ''}"
                                for who in ("AUTHOR", "COMMITTER") for what in ("NAME", "EMAIL")}}
        return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True, env=env).stdout.strip()

    def commit(self, branch: str, base: str | None, files: dict[str, str]) -> str:
        if base:
            self.git(self.work, "checkout", "-q", "-B", branch, base)
        for name, text in files.items():
            (self.work / name).write_text(text)
        self.git(self.work, "add", "-A")
        self.git(self.work, "commit", "-q", "-m", branch)
        if base:
            self.git(self.work, "push", "-q", "-f", "origin", branch)
        return self.git(self.work, "rev-parse", "HEAD")


class Board(rrt.Board):
    def __init__(self, cluster, dbname: str, repo: Repo, **options):
        super().__init__(cluster, dbname, rrt.example(False), **options)
        self.app.commit_git_dirs, self.app.commit_git_dir = (repo.bare,), repo.bare
        self.answers: list[tuple[str, str, object]] = []

    def do(self, ticket: str, operation: str, actor: str, **payload) -> dict:
        answer = self.act(ticket, operation, actor, **payload)
        assert "ok" in answer, (ticket, operation, answer)
        self.answers.append((actor, operation, answer))
        return answer["ok"]

    def act(self, ticket: str, operation: str, actor: str, **payload) -> dict:
        """As sent: nothing is filled in for a verdict that leaves its answers out."""
        fixture.TEST_WRITE_TOKEN = self.server.write_token
        try:
            return {"ok": fixture.post_json(self.base, f"/api/tickets/{ticket}/actions/{operation}", payload, caller=actor,
                                            answers=False)}
        except AssertionError as exc:
            return {"refused": str(exc)}

    def trial(self, actor: str = "director", **payload) -> dict:
        fixture.TEST_WRITE_TOKEN = self.server.write_token
        try:
            return {"ok": fixture.post_json(self.base, "/api/tickets/actions/review_trial", payload, caller=actor)}
        except AssertionError as exc:
            return {"refused": str(exc)}

    def page(self, ticket: str, operation: str, **payload) -> dict:
        """The User's own action on the board page: opened, prepared, confirmed and done, as the page does it."""
        with urllib.request.urlopen(self.base + "/", timeout=30) as response:
            session = response.headers["Set-Cookie"].split(";", 1)[0]

        def post(path: str, body: dict, **more: str) -> dict:
            request = urllib.request.Request(self.base + path, data=json.dumps(body).encode(), headers={
                "Content-Type": "application/json", "Cookie": session, "Origin": self.base, "Sec-Fetch-Site": "same-origin",
                fixture.WRITE_TOKEN_HEADER: self.server.write_token, fixture.CALLER_ROLE_HEADER: "user", **more})
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.loads(response.read())

        asked = {"ticket_id": ticket, "operation": operation, "payload": payload}
        try:
            version = post("/api/ui/delegations", {**asked, "prepare": True})["ticket_version"]
            token = post("/api/ui/delegations", {**asked, "ticket_version": version})["token"]
            return {"ok": post(f"/api/tickets/{ticket}/actions/{operation}", payload, **{ui_delegation.DELEGATION_HEADER: token})}
        except urllib.error.HTTPError as exc:
            return {"refused": f"{exc.code} {exc.read().decode()}"}

    def seed(self, *tickets: str) -> None:
        for ticket in tickets:
            fixture.seed_postgres_ticket(self.admin, ticket, title=f"Fixture {ticket}", assignee="director")

    def handed(self, ticket: str, role: str, runtime: str = "claude", model: str = "claude-opus-5-5", *,
               session: str = "", tokens: int | None = None) -> None:
        """The listener's own record of handing `ticket` to `role`, and later of the tokens it used."""
        self.sql(f"SELECT ticket_board.note_ticket_role_session('{ticket}', '{role}', '{runtime}', '{model}', '{session}', "
                 "NULL, NULL, '', NULL, true);", self.listener_url)
        self.sql("SELECT ticket_board.record_role_session_handed((SELECT max(id) FROM ticket_board.ticket_role_sessions "
                 f"WHERE ticket_id = '{ticket}' AND role = '{role}'), clock_timestamp(), '');", self.listener_url)
        if tokens is not None:
            number = self.sql(f"SELECT count(*) FROM ticket_board.ticket_role_sessions WHERE ticket_id = '{ticket}' AND role = '{role}';")
            self.sql(f"SELECT ticket_board.record_ticket_token_usage('{ticket}', '{role}', {number}, '', '{runtime}', '{model}', "
                     f"'', NULL, '', NULL, NULL, NULL, NULL, NULL, {tokens});", self.listener_url)

    def deliver(self) -> None:
        self.busy.clear()
        self.one_pass()

    def get(self, path: str) -> bytes:
        try:
            with urllib.request.urlopen(self.base + path, timeout=30) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            return b"%d " % exc.code + exc.read()


def read_cli(board: Board, *argv: str, role: str) -> str:
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.dict(os.environ, {"TICKET_BOARD_CALLER_ROLE": role}), mock.patch.object(sys, "argv", ["cli"]), contextlib.redirect_stdout(out), \
            contextlib.redirect_stderr(err):
        try:
            code = read_client.main(["--board-url", board.base, *argv])
        except SystemExit as exc:
            code = exc.code
    return f"{code}\n{out.getvalue()}\n{err.getvalue()}"


def write_cli_run(argv: list[str], role: str) -> tuple[object, str]:
    out = io.StringIO()
    with mock.patch.dict(os.environ, {"TICKET_BOARD_CALLER_ROLE": role}), mock.patch.object(sys, "argv", ["cli"]), contextlib.redirect_stdout(out), \
            contextlib.redirect_stderr(out):
        try:
            return write_cli.main(argv), out.getvalue()
        except SystemExit as exc:
            return exc.code, out.getvalue()


def run(name: str, *parts: Callable[..., None]) -> int:
    """Each part with a cluster and a directory of its own to work in."""
    with tempfile.TemporaryDirectory(prefix="review-") as tmp, temporary_cluster(prefix="review", shutdown="immediate") as cluster:
        for part in parts:
            part(cluster, Path(tmp))
    print(f"{name}: {CHECKS} checks ok")
    return 0
