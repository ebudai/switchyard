#!/usr/bin/env python3
"""Regression test: board write client uses action routes with caller headers."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import subprocess
import tempfile
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.ticket_board import write_cli
from scripts.ticket_board import write_client as write_client_module
from scripts.ticket_board.server import (
    CALLER_ROLE_HEADER,
    LEGACY_CALLER_ROLE_HEADER,
    OPERATION_ALLOWED_ROLES,
    REPORT_TOKEN_HEADER,
    WRITE_TOKEN_HEADER,
)
from scripts.ticket_board.write_client import TicketBoardWriteClient


CLIENT_PARITY_EXCEPTIONS = {
    "test_batch": "the Director's record of test batches, ticket-board-write batch-start and its like (SYRD-1221, batch_testing_ops.py)",
    "review_trial": "the Director's trial commands, offered to nobody else (SYRD-1082, review_trials.py)",
    "model_tries": "the Director's switch and report, ticket-board-write and -read model-tries (SYRD-1102, model_tries_ops.py)",
    "model_results": "the Director's results per model, read with ticket-board-read model-results (SYRD-1101, model_results.py)",
    "crop_attachment": "UI-only crop payload: it depends on browser drag geometry and has no sensible CLI shape.",
    "ask_director": "The User's question from the UAT panel (SYRD-629): it refuses every caller but the User, "
                    "who has no pane, so no role's client could make it.",
    # SYRD-628: convergence's own writes, made by `switchyard worker-pool converge` (and start/stop/restart of a
    # cohort member) through cohort_client.CohortWriter. A drain by hand would hold claims back from a worker
    # nothing then stops, and a record by hand would claim a start or stop nobody made.
    "record_cohort_change": "convergence's record, written by worker-pool through CohortWriter (SYRD-628)",
    "begin_cohort_drain": "brackets a convergence stop; worker-pool's, through CohortWriter (SYRD-628)",
    "end_cohort_drain": "brackets a convergence stop; worker-pool's, through CohortWriter (SYRD-628)",
    # SYRD-924: only the User marks a project complete, from the board page; a role may only reopen one, which the
    # client and CLI offer as reopen_project / reopen-project (the same operation with completed false).
    "set_project_completed": "marked complete by the User alone, from the board page; roles reopen it with "
                             "reopen-project (SYRD-924)",
}


class RecordingHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:
        return

    def do_GET(self) -> None:  # noqa: N802
        """Only a board's public identity, which a report preview reads (SYRD-602)."""
        if self.path != "/api/client-config":
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = json.dumps({"project": "syrd", "project_name": "Switchyard", "ticket_prefix": "SYRD"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(length) or b"{}")
        caller = self.headers.get(CALLER_ROLE_HEADER)
        legacy_caller = self.headers.get(LEGACY_CALLER_ROLE_HEADER)
        report_token = self.headers.get(REPORT_TOKEN_HEADER)
        write_token = self.headers.get(WRITE_TOKEN_HEADER)
        self.server.requests.append((self.path, caller, legacy_caller, payload))  # type: ignore[attr-defined]
        self.server.report_tokens.append((self.path, report_token))  # type: ignore[attr-defined]
        self.server.write_tokens.append((self.path, write_token))  # type: ignore[attr-defined]
        ticket_id = "PGU-NEW"
        operation = self.path.rsplit("/", 1)[-1]
        if self.path.startswith("/api/tickets/PGU-") and "/actions/" in self.path:
            ticket_id = self.path.removeprefix("/api/tickets/").split("/actions/", 1)[0]
        ticket = {
            "id": ticket_id,
            "title": payload.get("title", "fixture"),
            "state": payload.get("state", "analysis"),
            "assignee": payload.get("assignee", caller or "director"),
            "blocked_by": payload.get("blocked_by", []),
            "blocked_reason": payload.get("blocked_reason", ""),
            "comments": [],
            "manually_controlled": bool(payload.get("manually_controlled", False)),
            "commit_hash": payload.get("commit_hash", ""),
        }
        if "parent_id" in payload:
            ticket["parent_id"] = payload.get("parent_id", "")
        if operation == "start_work":
            ticket["state"] = "in_progress"
        elif operation == "submit_to_inspection":
            ticket["state"] = "inspection"
            ticket["assignee"] = "inspector"
        elif operation in {"force_move", "override_move"}:
            ticket["state"] = payload.get("state", "analysis")
            ticket["assignee"] = payload.get("assignee", caller or "director")
        elif operation == "submit_to_audit":
            ticket["state"] = "audit"
        elif operation == "implementer_kick_back":
            ticket["state"] = "analysis"
            ticket["assignee"] = "director"
            ticket["comments"] = [{"who": caller, "text": payload.get("reason", "")}]
        elif operation == "request_commit_exempt":
            ticket["state"] = "analysis"
            ticket["assignee"] = "unassigned"
            ticket["comments"] = [{"who": caller, "text": f"Commit exemption requested: {payload.get('reason', '')}"}]
        elif operation == "start_task":
            ticket["state"] = "analysis"
            if payload.get("text"):
                ticket["comments"] = [{"who": caller, "text": payload.get("text", "")}]
        elif operation == "complete_task":
            ticket["state"] = "done"
            ticket["commit_exempt"] = True
            ticket["comments"] = [{"who": caller, "text": payload.get("text", "")}]
        elif operation == "await_role":
            ticket["awaiting_role"] = payload.get("role", "")
        elif operation == "clear_awaiting_role":
            ticket["awaiting_role"] = ""
        elif operation == "audit_sign_off":
            ticket["state"] = "director_review"
            ticket["comments"] = [{"who": caller, "text": payload.get("text", "")}]
        elif operation == "audit_kick_back":
            ticket["state"] = "in_progress"
            ticket["assignee"] = payload.get("target_assignee", payload.get("assignee", "ops"))
        elif operation == "director_dat_sign_off":
            ticket["state"] = "user_review"
            if payload.get("text"):
                ticket["comments"] = [{"who": caller, "text": payload.get("text", "")}]
        elif operation == "director_dat_kick_back":
            ticket["state"] = "in_progress"
            ticket["assignee"] = payload.get("target_assignee", payload.get("assignee", "ops"))
            if payload.get("reason"):
                ticket["comments"] = [{"who": caller, "text": payload.get("reason", "")}]
        elif operation == "user_sign_off":
            ticket["state"] = "director_review"
            if payload.get("text"):
                ticket["comments"] = [{"who": caller, "text": payload.get("text", "")}]
        elif operation == "user_reopen":
            ticket["state"] = "analysis"
        elif operation == "release_draft":
            ticket["state"] = "analysis"
        elif operation == "mark_done":
            ticket["state"] = "done"
        elif operation == "defer":
            ticket["state"] = "backlog"
        elif operation == "cancel":
            ticket["state"] = "cancelled"
        elif operation == "add_comment":
            ticket["comments"] = [{"who": caller, "text": payload.get("text", ""), "urgent": bool(payload.get("urgent", False))}]
        elif operation == "edit_fields":
            ticket.update(payload)
        elif operation == "file_bug":
            ticket["parent_id"] = payload.get("source_ticket_id", "")
        elif operation == "file_report":
            ticket["state"] = "analysis"
            ticket["assignee"] = "unassigned"
            ticket["origin_project"] = payload.get("origin_project", "")
            ticket["external_source_ref"] = payload.get("external_source_ref", "")
            ticket["parent_id"] = ""
        elif operation == "merge":
            source = dict(ticket)
            source["state"] = "done"
            source["commit_exempt"] = True
            target = {"id": payload.get("target_id", ""), "title": "merge target"}
            body = json.dumps({"source": source, "target": target}).encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        elif operation == "dismiss_notification":
            body = json.dumps({"notification_id": payload.get("notification_id", 772), "dismissed": True}).encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        body = json.dumps({"ticket": ticket}).encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class RecordingServer(ThreadingHTTPServer):
    def __init__(self) -> None:
        self.requests: list[tuple[str, str | None, str | None, dict[str, object]]] = []
        self.report_tokens: list[tuple[str, str | None]] = []
        self.write_tokens: list[tuple[str, str | None]] = []
        super().__init__(("127.0.0.1", 0), RecordingHandler)


def request_pairs(requests: list[tuple[str, str | None, str | None, dict[str, object]]]) -> list[tuple[str, str | None]]:
    return [(path, caller_role) for path, caller_role, _, _ in requests]


def cli_subcommands() -> set[str]:
    parser = write_cli._build_parser()
    for action in parser._actions:
        choices = getattr(action, "choices", None)
        if choices:
            return {str(choice).replace("-", "_") for choice in choices}
    raise AssertionError("write client parser has no subcommands")


def assert_write_client_surface_matches_server_actions() -> None:
    server_actions = set(OPERATION_ALLOWED_ROLES)
    exceptions = set(CLIENT_PARITY_EXCEPTIONS)
    client_methods = {
        name
        for name in dir(TicketBoardWriteClient)
        if not name.startswith("_") and callable(getattr(TicketBoardWriteClient, name))
    }
    missing_methods = sorted(server_actions - client_methods - exceptions)
    missing_cli = sorted(server_actions - cli_subcommands() - exceptions)
    assert missing_methods == [], missing_methods
    assert missing_cli == [], missing_cli


def run_git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=cwd, text=True, capture_output=True, check=True)


def setup_git_repo(root: Path) -> tuple[Path, str, str]:
    origin = root / "origin.git"
    repo = root / "repo"
    run_git(root, "init", "--bare", str(origin))
    run_git(root, "clone", str(origin), str(repo))
    run_git(repo, "config", "core.hooksPath", "")
    run_git(repo, "config", "user.name", "PGU Test")
    run_git(repo, "config", "user.email", "pgu-test@example.com")
    (repo / "README.md").write_text("initial\n", encoding="utf-8")
    run_git(repo, "add", "README.md")
    run_git(repo, "commit", "-m", "Initial commit")
    run_git(repo, "branch", "-M", "main")
    run_git(repo, "push", "-u", "origin", "main")
    pushed_hash = run_git(repo, "rev-parse", "HEAD").stdout.strip()
    (repo / "README.md").write_text("initial\nlocal only\n", encoding="utf-8")
    run_git(repo, "commit", "-am", "Local-only commit")
    local_only_hash = run_git(repo, "rev-parse", "HEAD").stdout.strip()
    return repo, pushed_hash, local_only_hash


@contextlib.contextmanager
def isolated_board_endpoint_env():
    keys = [
        "TICKET_BOARD_SOCKET",
        "PGU_TICKET_BOARD_SOCKET",
        "TICKET_BOARD_URL",
        "PGU_TICKET_BOARD_URL",
        "TICKET_BOARD_REPORT_URL",
        "PGU_TICKET_BOARD_REPORT_URL",
        "TICKET_BOARD_TENANT_REPORT_TOKEN",
        "TICKET_BOARD_TENANT_REPORT_TOKEN_FILE",
        "TICKET_BOARD_REPORT_TOKEN",
        "TICKET_BOARD_REPORT_TOKEN_FILE",
        "TICKET_BOARD_REPORT_ORIGIN_PROJECT",
    ]
    old_values = {key: os.environ.get(key) for key in keys}
    try:
        for key in keys:
            os.environ.pop(key, None)
        yield
    finally:
        for key, old_value in old_values.items():
            if old_value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old_value


@contextlib.contextmanager
def pushd(path: Path):
    previous = Path.cwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(previous)


def assert_action_requests(requests: list[tuple[str, str | None, str | None, dict[str, object]]]) -> None:
    assert requests, "client should send requests"
    pairs = request_pairs(requests)
    for path, caller_role, legacy_caller_role, _ in requests:
        if path == "/api/tickets/actions/file_report":
            assert caller_role is None, (path, caller_role)
            assert legacy_caller_role is None, (path, legacy_caller_role)
            continue
        assert caller_role, (path, caller_role)
        assert legacy_caller_role == caller_role, (path, caller_role, legacy_caller_role)
        assert "/actions/" in path, (path, caller_role)
    assert ("/api/tickets/actions/file_report", None) in pairs
    assert ("/api/tickets/actions/create_ticket", "director") in pairs
    assert ("/api/tickets/actions/file_bug", "ops") in pairs
    assert ("/api/tickets/PGU-100/actions/route", "director") in pairs
    assert ("/api/tickets/PGU-115/actions/force_move", "director") in pairs
    assert ("/api/tickets/PGU-116/actions/override_move", "director") in pairs
    assert ("/api/tickets/PGU-101/actions/start_work", "ops") in pairs
    assert ("/api/tickets/PGU-101/actions/submit_to_inspection", "ops") in pairs
    assert ("/api/tickets/PGU-101/actions/submit_to_audit", "ops") in pairs
    assert ("/api/tickets/PGU-121/actions/implementer_kick_back", "ops") in pairs
    assert ("/api/tickets/PGU-121/actions/request_commit_exempt", "ops") in pairs
    assert ("/api/tickets/PGU-124/actions/start_task", "inspector") in pairs
    assert ("/api/tickets/PGU-124/actions/complete_task", "inspector") in pairs
    assert ("/api/tickets/PGU-123/actions/await_role", "ops") in pairs
    assert ("/api/tickets/PGU-123/actions/clear_awaiting_role", "ops") in pairs
    assert ("/api/tickets/PGU-102/actions/audit_sign_off", "audit") in pairs
    assert ("/api/tickets/PGU-103/actions/audit_kick_back", "audit") in pairs
    assert ("/api/tickets/PGU-102/actions/director_dat_sign_off", "director") in pairs
    assert ("/api/tickets/PGU-102/actions/director_dat_kick_back", "director") in pairs
    assert ("/api/tickets/PGU-104/actions/user_sign_off", "user") in pairs
    assert ("/api/tickets/PGU-105/actions/user_reopen", "user") in pairs
    assert ("/api/tickets/PGU-140/actions/release_draft", "user") in pairs
    assert ("/api/tickets/PGU-106/actions/mark_done", "director") in pairs
    assert ("/api/tickets/PGU-107/actions/defer", "director") in pairs
    assert ("/api/tickets/PGU-108/actions/cancel", "director") in pairs
    assert ("/api/tickets/PGU-109/actions/set_manually_controlled", "director") in pairs
    assert ("/api/tickets/PGU-111/actions/set_blockers", "director") in pairs
    assert ("/api/tickets/PGU-112/actions/add_comment", "director") in pairs
    assert ("/api/tickets/PGU-112/actions/edit_fields", "app") in pairs
    assert ("/api/tickets/PGU-113/actions/merge", "director") in pairs
    assert ("/api/tickets/actions/dismiss_notification", "director") in pairs
    create_payload = next(payload for path, _, _, payload in requests if path == "/api/tickets/actions/create_ticket")
    assert create_payload["parent_id"] == "PGU-100", create_payload
    dismiss_payload = next(payload for path, _, _, payload in requests if path == "/api/tickets/actions/dismiss_notification")
    assert dismiss_payload == {
        "ticket_id": "PGU-772",
        "target_role": "perf",
        "kind": "transition",
        "reason": "pane detached",
    }, dismiss_payload


def exercise_client(base_url: str, repo: Path, commit_hash: str) -> None:
    with pushd(repo):
        client = TicketBoardWriteClient(base_url, "director", write_token="write-token")
        created = client.create_ticket(
            title="Client create",
            body="Created.",
            assignee="director",
            parent_id="PGU-100",
        )["ticket"]
        assert created["id"] == "PGU-NEW"
        assert created["parent_id"] == "PGU-100"
        report = client.file_report(
            title="Tenant report",
            body="Shared launcher issue.",
            origin_project="otto",
            external_source_ref="otto:OTTO-123",
            report_token="tenant-token",
        )["ticket"]
        assert report["state"] == "analysis"
        assert report["assignee"] == "unassigned"
        assert report["origin_project"] == "otto"
        assert report["external_source_ref"] == "otto:OTTO-123"
        assert client.file_bug(title="Bug", body="Body", source_ticket_id="PGU-NEW", caller_role="ops")["ticket"]["parent_id"] == "PGU-NEW"
        assert client.route("PGU-100", state="backlog", assignee="ops")["ticket"]["state"] == "backlog"
        forced = client.force_move("PGU-115", state="done", assignee="director", suppress_notification=True)
        assert forced["ticket"]["state"] == "done"
        assert forced["ticket"]["assignee"] == "director"
        overridden = client.override_move("PGU-116", state="cancelled", assignee="director", notify=False)
        assert overridden["ticket"]["state"] == "cancelled"
        assert overridden["ticket"]["assignee"] == "director"
        assert client.start_work("PGU-101", caller_role="ops")["ticket"]["state"] == "in_progress"
        inspected = client.submit_to_inspection("PGU-101", caller_role="ops")
        assert inspected["ticket"]["state"] == "inspection"
        assert inspected["ticket"]["assignee"] == "inspector"
        assert client.submit_to_audit("PGU-101", commit_hash=commit_hash, caller_role="ops")["ticket"]["state"] == "audit"
        assert client.submit_to_audit("PGU-113", caller_role="ops")["ticket"]["commit_hash"] == ""
        handed_back = client.implementer_kick_back("PGU-121", reason="Blocked by external access.", caller_role="ops")
        assert handed_back["ticket"]["state"] == "analysis"
        assert handed_back["ticket"]["assignee"] == "director"
        assert handed_back["ticket"]["comments"][-1]["text"] == "Blocked by external access."
        requested = client.request_commit_exempt("PGU-121", reason="No repo change for this ticket.", caller_role="ops")
        assert requested["ticket"]["state"] == "analysis"
        assert requested["ticket"]["assignee"] == "unassigned"
        assert "No repo change" in requested["ticket"]["comments"][-1]["text"]
        task_started = client.start_task("PGU-124", text="Starting inspection utility.", caller_role="inspector")
        assert task_started["ticket"]["state"] == "analysis"
        assert task_started["ticket"]["comments"][-1]["text"] == "Starting inspection utility."
        task_completed = client.complete_task("PGU-124", text="Inspection utility complete.", caller_role="inspector")
        assert task_completed["ticket"]["state"] == "done"
        assert task_completed["ticket"]["commit_exempt"] is True
        assert task_completed["ticket"]["comments"][-1]["text"] == "Inspection utility complete."
        assert client.await_role("PGU-123", role="perf", caller_role="ops")["ticket"]["awaiting_role"] == "perf"
        assert client.clear_awaiting_role("PGU-123", caller_role="ops")["ticket"]["awaiting_role"] == ""
        audit_signed = client.audit_sign_off("PGU-102", text="Audit verified.", caller_role="audit", problems=0, review_effort="normal")
        assert audit_signed["ticket"]["state"] == "director_review"
        assert audit_signed["ticket"]["comments"][-1]["text"] == "Audit verified."
        dat_signed = client.director_dat_sign_off("PGU-102", text="DAT accepted.", caller_role="director")
        assert dat_signed["ticket"]["state"] == "user_review"
        assert dat_signed["ticket"]["comments"][-1]["text"] == "DAT accepted."
        dat_kicked = client.director_dat_kick_back(
            "PGU-102",
            reason="Artifact visible.",
            target_assignee="app",
            caller_role="director",
        )
        assert dat_kicked["ticket"]["state"] == "in_progress"
        assert dat_kicked["ticket"]["assignee"] == "app"
        assert dat_kicked["ticket"]["comments"][-1]["text"] == "Artifact visible."
        audit_kicked = client.audit_kick_back("PGU-103", reason="Needs another pass.", target_assignee="ops", caller_role="audit", problems=0, review_effort="normal")
        assert audit_kicked["ticket"]["state"] == "in_progress"
        assert audit_kicked["ticket"]["assignee"] == "ops"
        eric_signed = client.user_sign_off("PGU-104", text="User approves.", caller_role="user")
        assert eric_signed["ticket"]["state"] == "director_review"
        assert eric_signed["ticket"]["comments"][-1]["text"] == "User approves."
        assert client.user_reopen("PGU-105", reason="Needs design revision.", caller_role="user")["ticket"]["state"] == "analysis"
        assert client.release_draft("PGU-140", caller_role="user")["ticket"]["state"] == "analysis"
        assert client.mark_done("PGU-106", commit_hash=commit_hash)["ticket"]["state"] == "done"
        assert client.mark_done("PGU-114")["ticket"]["commit_hash"] == ""
        assert client.defer("PGU-107")["ticket"]["state"] == "backlog"
        assert client.cancel("PGU-108", reason="No longer needed.")["ticket"]["state"] == "cancelled"
        assert client.set_manually_controlled("PGU-109", True)["ticket"]["manually_controlled"] is True
        assert client.set_blockers("PGU-111", blocked_by=["PGU-110"], blocked_reason="Waiting.")["ticket"]["blocked_by"] == ["PGU-110"]
        assert client.add_comment("PGU-112", text="Director note.")["ticket"]["comments"][-1]["who"] == "director"
        assert client.add_comment("PGU-112", text="Urgent director note.", urgent=True)["ticket"]["comments"][-1]["urgent"] is True
        assert client.edit_fields("PGU-112", {"title": "Client edited title"}, caller_role="app")["ticket"]["title"] == "Client edited title"
        merged = client.merge("PGU-113", target_id="PGU-114")
        assert merged["source"]["id"] == "PGU-113", merged
        assert merged["target"]["id"] == "PGU-114", merged
        dismissed = client.dismiss_notification(ticket_id="PGU-772", target_role="perf", reason="pane detached")
        assert dismissed == {"notification_id": 772, "dismissed": True}, dismissed


def assert_submit_rejects_unpushed_commit(
    base_url: str,
    repo: Path,
    local_only_hash: str,
    requests: list[tuple[str, str | None, str | None, dict[str, object]]],
) -> None:
    with pushd(repo):
        client = TicketBoardWriteClient(base_url, "director")
        before = len(requests)
        try:
            client.submit_to_audit("PGU-122", commit_hash=local_only_hash, caller_role="ops")
        except write_client_module.TicketBoardWriteError as exc:
            message = str(exc)
        else:
            raise AssertionError("local-only commit unexpectedly submitted to audit")
        assert "is not pushed to origin" in message, message
        assert len(requests) == before, requests[before:]


def assert_empty_caller_role_rejects_before_request(
    base_url: str,
    requests: list[tuple[str, str | None, str | None, dict[str, object]]],
) -> None:
    client = TicketBoardWriteClient(base_url, "")
    before = len(requests)
    try:
        client.add_comment("PGU-125", text="Must not be sent.")
    except ValueError as exc:
        message = str(exc)
    else:
        raise AssertionError("empty caller role unexpectedly sent a write request")
    assert "caller_role must be non-empty" in message, message
    assert len(requests) == before, requests[before:]


def assert_test_guard_rejects_configured_live_target_before_request(
    requests: list[tuple[str, str | None, str | None, dict[str, object]]],
    *,
    live_socket_path: Path,
    live_url_port: int,
) -> None:
    before = len(requests)
    old_live_socket_paths = write_client_module.LIVE_BOARD_SOCKET_PATHS
    old_live_url_port = write_client_module.LIVE_BOARD_URL_PORT
    try:
        write_client_module.LIVE_BOARD_SOCKET_PATHS = frozenset({str(live_socket_path)})
        write_client_module.LIVE_BOARD_URL_PORT = live_url_port

        client = TicketBoardWriteClient("http://127.0.0.1:1", "director", socket_path=str(live_socket_path))
        try:
            client.create_ticket(title="Must not reach production", body="Guarded.")
        except write_client_module.TicketBoardWriteError as exc:
            message = str(exc)
        else:
            raise AssertionError("test write to configured live board socket unexpectedly proceeded")
        assert "refusing production ticket-board write while running under test" in message, message
        assert str(live_socket_path) in message, message
        assert len(requests) == before, requests[before:]

        url = f"http://localhost:{live_url_port}"
        url_client = TicketBoardWriteClient(url, "director")
        try:
            url_client.create_ticket(title="Must not reach production URL", body="Guarded.")
        except write_client_module.TicketBoardWriteError as exc:
            message = str(exc)
        else:
            raise AssertionError("test write to configured live board URL unexpectedly proceeded")
        assert "refusing production ticket-board write while running under test" in message, message
        assert url in message, message
        assert len(requests) == before, requests[before:]
    finally:
        write_client_module.LIVE_BOARD_SOCKET_PATHS = old_live_socket_paths
        write_client_module.LIVE_BOARD_URL_PORT = old_live_url_port


def assert_live_board_constants_are_classified_without_writes() -> None:
    assert write_client_module._is_live_board_socket("/run/pgu-ticket-board/ticket-board.sock")
    assert write_client_module._is_live_board_socket("/tmp/pgu-ticket-board.sock")
    assert write_client_module._is_live_board_url("http://127.0.0.1:8770")
    assert write_client_module._is_live_board_url("http://localhost:8770")


def assert_test_guard_allows_normal_pane_context_outside_tests() -> None:
    assert not write_client_module._running_under_test_process(
        {
            "TICKET_BOARD_PANE_TARGET": "pgu-ops:0.0",
            "TICKET_BOARD_CALLER_ROLE": "ops",
        },
        max_depth=0,
    )


def assert_test_process_detector_matches_program_not_shell_text() -> None:
    assert write_client_module._cmdline_looks_like_test_process(["python3", "tests/foo_test.py"])
    assert write_client_module._cmdline_looks_like_test_process(["python3", "-m", "pytest", "tests/foo_test.py"])
    assert write_client_module._cmdline_looks_like_test_process(["./tests/foo_test.sh"])
    assert write_client_module._cmdline_looks_like_test_process(["bash", "tests/foo_test.sh"])
    assert not write_client_module._cmdline_looks_like_test_process(
        ["zsh", "-c", "python3 tests/foo_test.py && scripts/ticket-board-write add-comment PGU-739 --text ok"]
    )
    assert not write_client_module._cmdline_looks_like_test_process(
        ["bash", "-lc", "python3 tests/foo_test.py && scripts/ticket-board-write add-comment PGU-739 --text ok"]
    )
    assert not write_client_module._cmdline_looks_like_test_process(
        ["bash", "-lc", "tests/foo_test.sh && scripts/ticket-board-write add-comment PGU-739 --text ok"]
    )
    assert not write_client_module._cmdline_looks_like_test_process(
        ["sh", "-ec", "tests/foo_test.sh && scripts/ticket-board-write add-comment PGU-739 --text ok"]
    )
    assert not write_client_module._cmdline_looks_like_test_process(["python3", "-c", "print('tests/foo_test.py')"])


def assert_running_under_test_ignores_shell_command_text() -> None:
    test_path = ROOT / "tests" / "foo_test.py"
    probe = (
        "import sys;"
        f"sys.path.insert(0, {str(ROOT)!r});"
        "from scripts.ticket_board.write_client import _running_under_test_process;"
        "print('true' if _running_under_test_process({}, max_depth=2) else 'false')"
    )
    command = f"printf '%s\\n' {str(test_path)!r} >/dev/null; {sys.executable} -c {probe!r}; :"
    proc = subprocess.run(
        ["bash", "-lc", command],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "false", proc.stdout


def assert_cli_test_guard_rejects_configured_live_target(repo: Path, live_socket_path: Path) -> None:
    env = os.environ.copy()
    for key in list(env):
        if key.startswith("TICKET_BOARD_") or key.startswith("PGU_TICKET_BOARD_"):
            env.pop(key)
    env["TICKET_BOARD_CALLER_ROLE"] = "director"
    wrapper = ROOT / "scripts" / "ticket-board-write"
    child = (
        "import runpy, sys;"
        f"sys.path.insert(0, {str(ROOT / 'scripts')!r});"
        "import ticket_board.write_client as write_client;"
        f"write_client.LIVE_BOARD_SOCKET_PATHS = frozenset({[str(live_socket_path)]!r});"
        f"sys.argv = {[str(wrapper), '--socket', str(live_socket_path), 'create-ticket', '--title', 'Must not reach production', '--body', 'Guarded.']!r};"
        f"runpy.run_path({str(wrapper)!r}, run_name='__main__')"
    )
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            child,
        ],
        cwd=repo,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 1, proc.stdout
    assert "refusing production ticket-board write while running under test" in proc.stderr, proc.stderr
    assert str(live_socket_path) in proc.stderr, proc.stderr


def assert_non_default_url_precedes_ambient_socket(
    base_url: str,
    requests: list[tuple[str, str | None, str | None, dict[str, object]]],
    ambient_socket: Path,
) -> None:
    old_socket = os.environ.get("TICKET_BOARD_SOCKET")
    old_legacy_socket = os.environ.get("PGU_TICKET_BOARD_SOCKET")
    try:
        os.environ["TICKET_BOARD_SOCKET"] = str(ambient_socket)
        os.environ.pop("PGU_TICKET_BOARD_SOCKET", None)
        client = TicketBoardWriteClient(base_url, "director")
        assert client.effective_socket_path is None

        before = len(requests)
        ticket = client.create_ticket(
            title="Explicit URL create",
            body="Must reach the explicit URL, not ambient socket.",
            assignee="director",
        )["ticket"]
        assert ticket["id"] == "PGU-NEW"
        assert len(requests) == before + 1, requests[before:]
        assert requests[-1][0] == "/api/tickets/actions/create_ticket"

        explicit_socket_client = TicketBoardWriteClient(base_url, "director", socket_path=str(ambient_socket))
        assert explicit_socket_client.effective_socket_path == str(ambient_socket)
    finally:
        if old_socket is None:
            os.environ.pop("TICKET_BOARD_SOCKET", None)
        else:
            os.environ["TICKET_BOARD_SOCKET"] = old_socket
        if old_legacy_socket is None:
            os.environ.pop("PGU_TICKET_BOARD_SOCKET", None)
        else:
            os.environ["PGU_TICKET_BOARD_SOCKET"] = old_legacy_socket


def assert_default_url_keeps_ambient_socket(ambient_socket: Path) -> None:
    old_socket = os.environ.get("TICKET_BOARD_SOCKET")
    old_legacy_socket = os.environ.get("PGU_TICKET_BOARD_SOCKET")
    try:
        os.environ["TICKET_BOARD_SOCKET"] = str(ambient_socket)
        os.environ.pop("PGU_TICKET_BOARD_SOCKET", None)
        assert write_client_module._default_socket_path(write_client_module.DEFAULT_BOARD_URL) == str(ambient_socket)
        assert TicketBoardWriteClient(write_client_module.DEFAULT_BOARD_URL, "director").effective_socket_path == str(ambient_socket)
    finally:
        if old_socket is None:
            os.environ.pop("TICKET_BOARD_SOCKET", None)
        else:
            os.environ["TICKET_BOARD_SOCKET"] = old_socket
        if old_legacy_socket is None:
            os.environ.pop("PGU_TICKET_BOARD_SOCKET", None)
        else:
            os.environ["PGU_TICKET_BOARD_SOCKET"] = old_legacy_socket


def assert_auto_socket_connect_failure_falls_back_to_tcp(base_url: str, socket_path: Path) -> None:
    socket_path.touch()
    socket_path.chmod(0)
    old_default_url = write_client_module.DEFAULT_BOARD_URL
    old_default_socket = write_client_module.DEFAULT_BOARD_SOCKET
    old_env_socket = os.environ.pop("PGU_TICKET_BOARD_SOCKET", None)
    old_generic_env_socket = os.environ.pop("TICKET_BOARD_SOCKET", None)
    try:
        write_client_module.DEFAULT_BOARD_URL = base_url
        write_client_module.DEFAULT_BOARD_SOCKET = str(socket_path)
        client = TicketBoardWriteClient(base_url, "ops")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            assert client.start_work("PGU-120")["ticket"]["state"] == "in_progress"
        warning = stderr.getvalue()
        assert "WARNING: ticket board Unix socket" in warning, warning
        assert str(socket_path) in warning, warning
        assert "falling back to TCP" in warning, warning
        explicit_client = TicketBoardWriteClient(base_url, "ops", socket_path=str(socket_path))
        try:
            explicit_client.start_work("PGU-120")
        except OSError:
            pass
        else:
            raise AssertionError("explicit socket connection failure should not fall back to TCP")
    finally:
        write_client_module.DEFAULT_BOARD_URL = old_default_url
        write_client_module.DEFAULT_BOARD_SOCKET = old_default_socket
        if old_env_socket is not None:
            os.environ["PGU_TICKET_BOARD_SOCKET"] = old_env_socket
        if old_generic_env_socket is not None:
            os.environ["TICKET_BOARD_SOCKET"] = old_generic_env_socket
        socket_path.unlink(missing_ok=True)


def assert_socket_discovery_prefers_runtime_then_legacy(root: Path) -> None:
    runtime_socket = root / "run" / "pgu-ticket-board" / "ticket-board.sock"
    legacy_socket = root / "pgu-ticket-board.sock"
    runtime_socket.parent.mkdir(parents=True)
    old_default_url = write_client_module.DEFAULT_BOARD_URL
    old_default_socket = write_client_module.DEFAULT_BOARD_SOCKET
    old_legacy_socket = write_client_module.LEGACY_BOARD_SOCKET
    old_env_socket = os.environ.pop("PGU_TICKET_BOARD_SOCKET", None)
    old_generic_env_socket = os.environ.pop("TICKET_BOARD_SOCKET", None)
    try:
        write_client_module.DEFAULT_BOARD_URL = "http://127.0.0.1:8770"
        write_client_module.DEFAULT_BOARD_SOCKET = str(runtime_socket)
        write_client_module.LEGACY_BOARD_SOCKET = str(legacy_socket)
        assert TicketBoardWriteClient("http://127.0.0.1:8770", "ops").effective_socket_path is None
        legacy_socket.touch()
        assert TicketBoardWriteClient("http://127.0.0.1:8770", "ops").effective_socket_path == str(legacy_socket)
        runtime_socket.touch()
        assert TicketBoardWriteClient("http://127.0.0.1:8770", "ops").effective_socket_path == str(runtime_socket)
    finally:
        write_client_module.DEFAULT_BOARD_URL = old_default_url
        write_client_module.DEFAULT_BOARD_SOCKET = old_default_socket
        write_client_module.LEGACY_BOARD_SOCKET = old_legacy_socket
        if old_env_socket is not None:
            os.environ["PGU_TICKET_BOARD_SOCKET"] = old_env_socket
        if old_generic_env_socket is not None:
            os.environ["TICKET_BOARD_SOCKET"] = old_generic_env_socket


def assert_generic_socket_env_precedes_legacy(root: Path) -> None:
    generic_socket = root / "generic.sock"
    legacy_socket = root / "legacy.sock"
    old_generic_env_socket = os.environ.get("TICKET_BOARD_SOCKET")
    old_env_socket = os.environ.get("PGU_TICKET_BOARD_SOCKET")
    try:
        os.environ["TICKET_BOARD_SOCKET"] = str(generic_socket)
        os.environ["PGU_TICKET_BOARD_SOCKET"] = str(legacy_socket)
        assert write_client_module._default_socket_path(write_client_module.DEFAULT_BOARD_URL) == str(generic_socket)
        assert write_client_module._has_explicit_socket_path(None)
    finally:
        if old_generic_env_socket is None:
            os.environ.pop("TICKET_BOARD_SOCKET", None)
        else:
            os.environ["TICKET_BOARD_SOCKET"] = old_generic_env_socket
        if old_env_socket is None:
            os.environ.pop("PGU_TICKET_BOARD_SOCKET", None)
        else:
            os.environ["PGU_TICKET_BOARD_SOCKET"] = old_env_socket


def assert_default_caller_role_ignores_tmux_session() -> None:
    original_run = write_client_module.subprocess.run

    def fake_run(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        raise AssertionError(f"default_caller_role unexpectedly invoked subprocess: {args}")

    try:
        write_client_module.subprocess.run = fake_run
        resolved = write_client_module.default_caller_role(
            {
                "TMUX_PANE": "%42",
                "TICKET_BOARD_PROJECT": "otto",
                "TICKET_BOARD_CALLER_ROLE_MAP": json.dumps(
                    {
                        "otto-director": "director",
                        "otto-implementer": "implementer",
                    }
                ),
            }
        )
    finally:
        write_client_module.subprocess.run = original_run

    assert resolved == ""


def assert_default_caller_role_has_no_implicit_director_fallback() -> None:
    assert write_client_module.default_caller_role({}) == ""


def assert_file_report_uses_configured_report_board_url(root: Path) -> None:
    own_board = RecordingServer()
    upstream_board = RecordingServer()
    own_thread = threading.Thread(target=own_board.serve_forever, daemon=True)
    upstream_thread = threading.Thread(target=upstream_board.serve_forever, daemon=True)
    own_thread.start()
    upstream_thread.start()
    try:
        client = TicketBoardWriteClient(
            f"http://127.0.0.1:{own_board.server_port}",
            "director",
            report_token="tenant-token",
            report_board_url=f"http://127.0.0.1:{upstream_board.server_port}",
        )
        report = client.file_report(
            title="Tenant report",
            body="Cross-tenant report.",
            origin_project="mefp",
            external_source_ref="MEFP-1",
        )["ticket"]
        assert report["origin_project"] == "mefp", report
        assert own_board.requests == []
        assert [path for path, _caller, _legacy, _payload in upstream_board.requests] == [
            "/api/tickets/actions/file_report"
        ]
        assert upstream_board.report_tokens == [("/api/tickets/actions/file_report", "tenant-token")]

        token_file = root / "tenant-report.env"
        token_file.write_text("TICKET_BOARD_TENANT_REPORT_TOKEN=env-tenant-token\n", encoding="utf-8")
        env = os.environ.copy()
        env.update(
            {
                "TICKET_BOARD_URL": f"http://127.0.0.1:{own_board.server_port}",
                "TICKET_BOARD_REPORT_URL": f"http://127.0.0.1:{upstream_board.server_port}",
                "TICKET_BOARD_TENANT_REPORT_TOKEN_FILE": str(token_file),
                "TICKET_BOARD_REPORT_ORIGIN_PROJECT": "mefp",
            }
        )
        report = [sys.executable, str(ROOT / "scripts" / "ticket-board-write"), "file-report", "--title", "Env report",
                  "--body", "Uses report URL env.", "--external-source-ref", "MEFP-2"]
        # SYRD-602: the command alone is a preview, which sends no report at all.
        preview = subprocess.run(report, cwd=root, env=env, text=True, capture_output=True, check=False)
        if preview.returncode != 0:
            raise AssertionError(preview.stderr or preview.stdout)
        assert len(upstream_board.report_tokens) == 1, upstream_board.report_tokens
        digest = next(line.split()[-1] for line in preview.stdout.splitlines() if line.strip().startswith("digest:"))
        proc = subprocess.run([*report, "--submit-upstream", "--expect", digest], cwd=root, env=env, text=True,
                              capture_output=True, check=False)
        if proc.returncode != 0:
            raise AssertionError(proc.stderr or proc.stdout)
        assert upstream_board.requests[-1][3].get("confirmation") == digest, upstream_board.requests[-1]
        assert len(own_board.requests) == 0
        assert upstream_board.report_tokens[-1] == ("/api/tickets/actions/file_report", "env-tenant-token")
    finally:
        own_board.shutdown()
        upstream_board.shutdown()
        own_board.server_close()
        upstream_board.server_close()
        own_thread.join(timeout=2)
        upstream_thread.join(timeout=2)


def main() -> int:
    assert_write_client_surface_matches_server_actions()
    with tempfile.TemporaryDirectory(prefix="ticket-board-write-client.") as tmpdir:
        root = Path(tmpdir)
        repo, pushed_hash, local_only_hash = setup_git_repo(root)
        server = RecordingServer()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with isolated_board_endpoint_env():
                base_url = f"http://127.0.0.1:{server.server_port}"
                exercise_client(base_url, repo, pushed_hash)
                assert_submit_rejects_unpushed_commit(base_url, repo, local_only_hash, server.requests)
                assert_empty_caller_role_rejects_before_request(base_url, server.requests)
                assert_test_guard_rejects_configured_live_target_before_request(
                    server.requests,
                    live_socket_path=root / "configured-live-board.sock",
                    live_url_port=server.server_port,
                )
                assert_live_board_constants_are_classified_without_writes()
                assert_test_guard_allows_normal_pane_context_outside_tests()
                assert_test_process_detector_matches_program_not_shell_text()
                assert_running_under_test_ignores_shell_command_text()
                assert_cli_test_guard_rejects_configured_live_target(
                    repo,
                    live_socket_path=root / "configured-live-cli.sock",
                )
                assert_non_default_url_precedes_ambient_socket(base_url, server.requests, root / "ambient.sock")
                assert_default_url_keeps_ambient_socket(root / "default-ambient.sock")
                assert_socket_discovery_prefers_runtime_then_legacy(root)
                assert_generic_socket_env_precedes_legacy(root)
                assert_default_caller_role_ignores_tmux_session()
                assert_default_caller_role_has_no_implicit_director_fallback()
                assert_file_report_uses_configured_report_board_url(root)
                assert_auto_socket_connect_failure_falls_back_to_tcp(base_url, root / "blocked.sock")
                assert_action_requests(server.requests)
                assert ("/api/tickets/actions/file_report", "tenant-token") in server.report_tokens
                assert ("/api/tickets/actions/create_ticket", "write-token") in server.write_tokens
                assert ("/api/tickets/PGU-120/actions/start_work", "ops") in request_pairs(server.requests)
                assert all(path != "/api/tickets/PGU-122/actions/submit_to_audit" for path, _, _, _ in server.requests)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
    print("ticket_board_write_client_test: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
