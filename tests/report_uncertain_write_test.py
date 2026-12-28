#!/usr/bin/env python3
"""SYRD-1224: a report whose answer is cut short is reported as uncertain and stays safe to retry;
workflow_manage.py show, pane_state.load_runtime_assignments and privileged_helper._board_get
report unreachable or truncated boards in one sentence without a traceback."""

from __future__ import annotations

import contextlib
import io
import json
import socket
import subprocess
import sys
import tempfile
import threading
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.ticket_board import pane_state, privileged_helper, report_ancestry as ra, report_fanout, write_client

CHECKS = 0


def check(condition: bool, message: str) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(message)
    CHECKS += 1


def _unused_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _FakeReportBoard:
    """Minimal real HTTP board that records reports/follow-ups idempotently by confirmation
    and can cut its answer short on the first write."""

    def __init__(self, *, project: str, name: str, prefix: str, token: str, cut_first_write: bool = False,
                 fault_mode: str = "cut200") -> None:
        self.project = project
        self.name = name
        self.prefix = prefix
        self.token = token
        self.cut_first_write = cut_first_write
        self.fault_mode = fault_mode
        self.tickets: list[dict] = []
        self.by_confirmation: dict[str, dict] = {}
        self.follow_ups: list[dict] = []
        self.follow_up_confirmations: set[str] = set()
        self._cut_done = False

        board = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args) -> None:
                pass

            def _send_json(self, code: int, payload: dict) -> None:
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _send_fault(self) -> None:
                mode = board.fault_mode
                if mode == "cut200":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", "500")
                    self.end_headers()
                    self.wfile.write(b'{"ticket":')
                    self.wfile.flush()
                elif mode == "cut500":
                    self.send_response(500)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", "500")
                    self.end_headers()
                    self.wfile.write(b'{"error":')
                    self.wfile.flush()
                elif mode == "short_json":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"ticket":')
                    self.wfile.flush()
                elif mode == "rst_mid":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", "500")
                    self.end_headers()
                    self.wfile.write(b'{"ticket":')
                    self.wfile.flush()
                    import struct
                    self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                elif mode == "rst500":
                    self.send_response(500)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", "500")
                    self.end_headers()
                    self.wfile.write(b'{"error":')
                    self.wfile.flush()
                    import struct
                    self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                elif mode == "raw_status":
                    self.connection.sendall(b"RAW-GARBAGE\r\nEXTRA-LINE\r\n")
                elif mode == "timeout":
                    import time
                    time.sleep(0.5)
                elif mode == "http500":
                    self._send_json(500, {"error": "board failed"})
                    return
                self.close_connection = True

            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/api/client-config":
                    self._send_json(200, {
                        "project": board.project,
                        "project_name": board.name,
                        "ticket_prefix": board.prefix,
                        "report_groups": True,
                    })
                    return
                if self.path.startswith("/api/tickets/"):
                    tid = self.path.rsplit("/", 1)[-1]
                    for t in board.tickets:
                        if t["id"] == tid:
                            self._send_json(200, t)
                            return
                    self._send_json(404, {"error": "not found"})
                    return
                self._send_json(404, {"error": "not found"})

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or "0")
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                if self.path == "/api/tickets/actions/file_report":
                    conf = str(payload.get("confirmation") or "")
                    if conf in board.by_confirmation:
                        self._send_json(200, {"ticket": board.by_confirmation[conf], "replayed": True})
                        return
                    ticket = {
                        "id": f"{board.prefix}-{len(board.tickets) + 1}",
                        "title": payload.get("title", ""),
                        "state": "triage",
                        "origin_project": payload.get("origin_project", ""),
                        "external_source_ref": payload.get("external_source_ref", ""),
                    }
                    board.tickets.append(ticket)
                    board.by_confirmation[conf] = ticket
                    if board.cut_first_write and not board._cut_done:
                        board._cut_done = True
                        self._send_fault()
                        return
                    self._send_json(200, {"ticket": ticket, "replayed": False})
                    return
                if self.path == "/api/tickets/actions/report_follow_up":
                    conf = str(payload.get("confirmation") or "")
                    if conf in board.follow_up_confirmations:
                        self._send_json(200, {"replayed": True})
                        return
                    board.follow_ups.append(payload)
                    board.follow_up_confirmations.add(conf)
                    if board.cut_first_write and not board._cut_done:
                        board._cut_done = True
                        self._send_fault()
                        return
                    self._send_json(200, {"replayed": False})
                    return
                self._send_json(404, {"error": "not found"})

        class _ResettableServer(ThreadingHTTPServer):
            def shutdown_request(self, request) -> None:
                # Close directly without SHUT_WR so SO_LINGER(1, 0) actually sends a TCP RST.
                self.close_request(request)

        self._server = _ResettableServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


class _TruncatingServer:
    """Minimal HTTP server that cuts off every GET response mid-body, or returns non-JSON."""

    def __init__(self, *, non_json: bool = False) -> None:
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args) -> None:
                pass

            def do_GET(self) -> None:  # noqa: N802
                if non_json:
                    raw = b"not json at all"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", "500")
                self.end_headers()
                self.wfile.write(b'{"partial":')
                self.wfile.flush()
                self.close_connection = True

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def _write_registry(reg: Path, project: str, *, report_parent: dict | None = None, name: str = "") -> None:
    doc: dict = {"schema": ra.REGISTRY_SCHEMA, "slug": project, "name": name or project.upper()}
    if report_parent:
        doc["report_parent"] = report_parent
    (reg / f"{project}.json").write_text(json.dumps(doc), encoding="utf-8")


def test_fanout_cut_answer_and_idempotent_retry() -> None:
    parent = _FakeReportBoard(project="parent", name="Parent", prefix="PAR", token="tok-parent", cut_first_write=True)
    grand = _FakeReportBoard(project="grand", name="Grand", prefix="GRD", token="tok-grand", cut_first_write=False)
    try:
        with tempfile.TemporaryDirectory(prefix="syrd1224-fanout-") as tmp:
            root = Path(tmp)
            reg = root / "registry"
            reg.mkdir()
            receipts = root / "receipts"
            tok_parent = root / "parent.token"
            tok_grand = root / "grand.token"
            tok_parent.write_text("tok-parent\n", encoding="utf-8")
            tok_grand.write_text("tok-grand\n", encoding="utf-8")
            _write_registry(reg, "child", name="Child", report_parent={
                "project": "parent", "url": parent.url, "ticket_prefix": "PAR",
            })
            _write_registry(reg, "parent", name="Parent", report_parent={
                "project": "grand", "url": grand.url, "ticket_prefix": "GRD",
            })
            _write_registry(reg, "grand", name="Grand")

            environ = {
                ra.REGISTRY_DIR_ENV: str(reg),
                report_fanout.RECEIPTS_ENV: str(receipts),
                "TICKET_BOARD_REPORT_ORIGIN_PROJECT": "child",
            }
            orig_cred_path = ra.credential_path
            orig_cred_state = ra.credential_state
            ra.credential_path = lambda link, **_kw: tok_parent if link.project == "parent" else tok_grand
            ra.credential_state = lambda _p, _proj: (True, "bound to child")
            try:
                client = write_client.TicketBoardWriteClient(board_url="http://127.0.0.1:1", caller_role="main")
                preview_args = types.SimpleNamespace(
                    origin_project="child", to="all", report_token_file="", defer=False,
                    title="Cut answer test", body="Body text", external_source_ref="CHD-1",
                    submit_upstream=False, expect="", caller_role="main",
                )
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    res = report_fanout.file_report_to(preview_args, client, environ)
                check(res is None, "preview returns None")
                digest = ""
                for line in out.getvalue().splitlines():
                    if "--submit-upstream --expect " in line:
                        digest = line.split("--expect ", 1)[1].strip()
                check(bool(digest), f"preview printed digest: {out.getvalue()}")

                # First submit: parent takes report and cuts its answer; grand takes report cleanly.
                submit_args = types.SimpleNamespace(**{**vars(preview_args), "submit_upstream": True, "expect": digest})
                err1 = io.StringIO()
                raised = None
                try:
                    with contextlib.redirect_stderr(err1):
                        report_fanout.file_report_to(submit_args, client, environ)
                except write_client.TicketBoardWriteError as exc:
                    raised = exc
                check(raised is not None, "first submit raises TicketBoardWriteError because parent answer was cut")
                summary1 = err1.getvalue()
                check("may have been filed" in summary1, f"summary says parent may have been filed: {summary1}")
                check("FAILED" not in summary1, f"cut answer is not labeled FAILED: {summary1}")
                check("created GRD-1" in summary1, f"second board got its report: {summary1}")
                check(len(parent.tickets) == 1, f"parent has 1 ticket: {parent.tickets}")
                check(len(grand.tickets) == 1, f"grand has 1 ticket: {grand.tickets}")

                # Retry with the exact same command: parent replays PAR-1, grand skipped via receipt -> 1 ticket each.
                err2 = io.StringIO()
                with contextlib.redirect_stderr(err2):
                    res2 = report_fanout.file_report_to(submit_args, client, environ)
                check(res2 is not None, "retry succeeds")
                check(len(parent.tickets) == 1, f"retry left 1 ticket on parent: {parent.tickets}")
                check(len(grand.tickets) == 1, f"retry left 1 ticket on grand: {grand.tickets}")
                outcomes = {d["project"]: (d["outcome"], d["ticket_id"]) for d in res2["destinations"]}
                check(outcomes == {"parent": ("already", "PAR-1"), "grand": ("already", "GRD-1")},
                      f"retry outcomes: {outcomes}")

                # Follow-up with cut answer on parent, then idempotent retry.
                parent._cut_done = False
                fu_preview = types.SimpleNamespace(
                    group=res2["report_group"], ticket="", to="all", report_token_file="",
                    kind="comment", text="Follow-up note", submit_upstream=False, expect="",
                )
                fu_out = io.StringIO()
                with contextlib.redirect_stdout(fu_out):
                    report_fanout.report_follow_up_to(fu_preview, client, environ)
                fu_digest = ""
                for line in fu_out.getvalue().splitlines():
                    if "--submit-upstream --expect " in line:
                        fu_digest = line.split("--expect ", 1)[1].strip()
                check(bool(fu_digest), f"follow-up preview printed digest: {fu_out.getvalue()}")

                fu_submit = types.SimpleNamespace(**{**vars(fu_preview), "submit_upstream": True, "expect": fu_digest})
                fu_err1 = io.StringIO()
                fu_raised = None
                try:
                    with contextlib.redirect_stderr(fu_err1):
                        report_fanout.report_follow_up_to(fu_submit, client, environ)
                except write_client.TicketBoardWriteError as exc:
                    fu_raised = exc
                check(fu_raised is not None, "follow-up raises on cut answer")
                check("may have been filed" in fu_err1.getvalue(), f"follow-up summary: {fu_err1.getvalue()}")
                check("FAILED" not in fu_err1.getvalue(), f"follow-up cut answer is not labeled FAILED: {fu_err1.getvalue()}")
                check(len(parent.follow_ups) == 1 and len(grand.follow_ups) == 1,
                      f"both boards got 1 follow-up: {parent.follow_ups} {grand.follow_ups}")

                fu_err2 = io.StringIO()
                with contextlib.redirect_stderr(fu_err2):
                    fu_res2 = report_fanout.report_follow_up_to(fu_submit, client, environ)
                check(fu_res2 is not None, "follow-up retry succeeds")
                check(len(parent.follow_ups) == 1 and len(grand.follow_ups) == 1,
                      f"follow-up retry left 1 on each: {parent.follow_ups} {grand.follow_ups}")
            finally:
                ra.credential_path = orig_cred_path
                ra.credential_state = orig_cred_state
    finally:
        parent.close()
        grand.close()


def test_three_reads_one_sentence_no_traceback() -> None:
    stopped_url = f"http://127.0.0.1:{_unused_port()}"
    trunc = _TruncatingServer()
    non_json = _TruncatingServer(non_json=True)
    try:
        # 1. workflow_manage.py show
        for label, url in (("stopped", stopped_url), ("truncated", trunc.url), ("non_json", non_json.url)):
            proc = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "workflow_manage.py"), "--board-url", url, "show"],
                capture_output=True, text=True, check=False,
            )
            check(proc.returncode != 0, f"workflow_manage show ({label}) exited {proc.returncode}")
            check("Traceback" not in proc.stderr and "Traceback" not in proc.stdout,
                  f"workflow_manage show ({label}) printed traceback: {proc.stderr!r}")
            lines = [line for line in proc.stderr.splitlines() if line.strip()]
            check(len(lines) == 1 and url in lines[0],
                  f"workflow_manage show ({label}) expected 1 sentence naming {url}: {proc.stderr!r}")

        # 2. pane_state.load_runtime_assignments
        for label, url in (("stopped", stopped_url), ("truncated", trunc.url)):
            try:
                pane_state.load_runtime_assignments(board_url=url, assignments_json="")
                raise AssertionError(f"load_runtime_assignments ({label}) did not fail")
            except SystemExit as exc:
                msg = str(exc)
                check(url in msg and "\n" not in msg,
                      f"load_runtime_assignments ({label}) expected 1 sentence naming {url}: {msg!r}")

        # 3. privileged_helper._board_get
        for label, url in (("stopped", stopped_url), ("truncated", trunc.url)):
            try:
                privileged_helper._board_get(url, "/api/workflow")
                raise AssertionError(f"_board_get ({label}) did not fail")
            except privileged_helper.Refused as exc:
                msg = str(exc)
                check(url in msg and "\n" not in msg,
                      f"_board_get ({label}) expected 1 sentence naming {url}: {msg!r}")
    finally:
        trunc.close()
        non_json.close()


def test_single_board_and_mixed_fanout() -> None:
    # Single-board _post_report without --to: cut200, cut500, short_json, rst_mid, timeout -> UncertainReportWriteError;
    # complete HTTP 500 -> TicketBoardWriteError (not uncertain); refused connection -> URLError (not uncertain).
    import urllib.error

    for mode in ("cut200", "cut500", "short_json", "rst_mid", "rst500", "raw_status", "timeout"):
        board = _FakeReportBoard(project="p", name="P", prefix="PAR", token="tok", cut_first_write=True, fault_mode=mode)
        try:
            client = write_client.TicketBoardWriteClient(
                board_url="http://127.0.0.1:1", report_board_url=board.url, report_token="tok",
                caller_role="main", timeout=0.15,
            )
            try:
                client._post_report({"title": "t", "body": "b", "origin_project": "c", "confirmation": f"c-{mode}"})
                raise AssertionError(f"_post_report ({mode}) did not raise")
            except write_client.UncertainReportWriteError as exc:
                msg = str(exc)
                check("may have been filed" in msg and "safely" in msg, f"_post_report ({mode}) msg: {msg!r}")
                if mode in ("rst_mid", "rst500"):
                    check(isinstance(exc.__cause__, ConnectionResetError),
                          f"_post_report ({mode}) expected ConnectionResetError cause, got {exc.__cause__!r}")
                if mode == "raw_status":
                    check("RAW-GARBAGE" not in msg and "\n" not in msg,
                          f"_post_report (raw_status) leaked raw status line: {msg!r}")
        finally:
            board.close()

    # Complete HTTP 500 is a definite failure, not uncertain.
    board500 = _FakeReportBoard(project="p", name="P", prefix="PAR", token="tok", cut_first_write=True, fault_mode="http500")
    try:
        client = write_client.TicketBoardWriteClient(
            board_url="http://127.0.0.1:1", report_board_url=board500.url, report_token="tok", caller_role="main",
        )
        try:
            client._post_report({"title": "t", "body": "b", "origin_project": "c", "confirmation": "c-500"})
            raise AssertionError("_post_report (http500) did not raise")
        except write_client.UncertainReportWriteError:
            raise AssertionError("complete HTTP 500 must not be uncertain")
        except write_client.TicketBoardWriteError:
            check(True, "complete HTTP 500 raises TicketBoardWriteError")
    finally:
        board500.close()

    # Refused connection is URLError, not uncertain.
    refused = write_client.TicketBoardWriteClient(
        board_url="http://127.0.0.1:1", report_board_url=f"http://127.0.0.1:{_unused_port()}",
        report_token="tok", caller_role="main",
    )
    try:
        refused._post_report({"title": "t", "body": "b", "origin_project": "c", "confirmation": "c-refused"})
        raise AssertionError("refused connection did not raise")
    except write_client.UncertainReportWriteError:
        raise AssertionError("refused connection must not be uncertain")
    except urllib.error.URLError:
        check(True, "refused connection raises URLError")

    # Mixed fanout: 1 uncertain (rst_mid) + 1 failed (http500) -> total 2 of 2 did not take, 1 uncertain + 1 failed.
    parent = _FakeReportBoard(project="parent", name="Parent", prefix="PAR", token="tok-p", cut_first_write=True, fault_mode="rst_mid")
    grand = _FakeReportBoard(project="grand", name="Grand", prefix="GRD", token="tok-g", cut_first_write=True, fault_mode="http500")
    try:
        with tempfile.TemporaryDirectory(prefix="syrd1224-mixed-") as tmp:
            root = Path(tmp)
            reg = root / "registry"
            reg.mkdir()
            receipts = root / "receipts"
            tok_p = root / "p.token"
            tok_g = root / "g.token"
            tok_p.write_text("tok-p\n", encoding="utf-8")
            tok_g.write_text("tok-g\n", encoding="utf-8")
            _write_registry(reg, "child", name="Child", report_parent={"project": "parent", "url": parent.url, "ticket_prefix": "PAR"})
            _write_registry(reg, "parent", name="Parent", report_parent={"project": "grand", "url": grand.url, "ticket_prefix": "GRD"})
            _write_registry(reg, "grand", name="Grand")
            environ = {ra.REGISTRY_DIR_ENV: str(reg), report_fanout.RECEIPTS_ENV: str(receipts), "TICKET_BOARD_REPORT_ORIGIN_PROJECT": "child"}
            orig_cp, orig_cs = ra.credential_path, ra.credential_state
            ra.credential_path = lambda link, **_kw: tok_p if link.project == "parent" else tok_g
            ra.credential_state = lambda _p, _proj: (True, "bound to child")
            try:
                client = write_client.TicketBoardWriteClient(board_url="http://127.0.0.1:1", caller_role="main", timeout=0.5)
                pargs = types.SimpleNamespace(
                    origin_project="child", to="all", report_token_file="", defer=False,
                    title="Mixed test", body="Body", external_source_ref="CHD-2",
                    submit_upstream=False, expect="", caller_role="main",
                )
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    report_fanout.file_report_to(pargs, client, environ)
                digest = next(line.split("--expect ", 1)[1].strip() for line in out.getvalue().splitlines() if "--submit-upstream --expect " in line)
                sargs = types.SimpleNamespace(**{**vars(pargs), "submit_upstream": True, "expect": digest})
                err = io.StringIO()
                raised_msg = ""
                try:
                    with contextlib.redirect_stderr(err):
                        report_fanout.file_report_to(sargs, client, environ)
                except write_client.TicketBoardWriteError as exc:
                    raised_msg = str(exc)
                summary = err.getvalue()
                check("0 of 2 destination(s) confirmed; 1 may have been filed (answer cut short); 1 FAILED" in summary,
                      f"mixed summary: {summary!r}")
                check("2 of 2 destination(s) did not take report group" in raised_msg
                      and "(1 may have been filed; 1 failed)" in raised_msg,
                      f"mixed error: {raised_msg!r}")

                # Retry so both boards have tickets, then test mixed follow-up (1 uncertain + 1 failed).
                res_ok = report_fanout.file_report_to(sargs, client, environ)
                check(res_ok is not None, "mixed retry succeeds")
                parent._cut_done = False
                grand._cut_done = False
                fu_pargs = types.SimpleNamespace(
                    group=res_ok["report_group"], ticket="", to="all", report_token_file="",
                    kind="comment", text="Mixed follow-up", submit_upstream=False, expect="",
                )
                fu_out = io.StringIO()
                with contextlib.redirect_stdout(fu_out):
                    report_fanout.report_follow_up_to(fu_pargs, client, environ)
                fu_digest = next(line.split("--expect ", 1)[1].strip() for line in fu_out.getvalue().splitlines() if "--submit-upstream --expect " in line)
                fu_sargs = types.SimpleNamespace(**{**vars(fu_pargs), "submit_upstream": True, "expect": fu_digest})
                fu_err = io.StringIO()
                fu_raised_msg = ""
                try:
                    with contextlib.redirect_stderr(fu_err):
                        report_fanout.report_follow_up_to(fu_sargs, client, environ)
                except write_client.TicketBoardWriteError as exc:
                    fu_raised_msg = str(exc)
                check("0 of 2 destination(s) confirmed; 1 may have been filed (answer cut short); 1 FAILED" in fu_err.getvalue(),
                      f"mixed follow-up summary: {fu_err.getvalue()!r}")
                check("2 of 2 destination(s) did not take it" in fu_raised_msg
                      and "(1 may have been added; 1 failed)" in fu_raised_msg,
                      f"mixed follow-up error: {fu_raised_msg!r}")
            finally:
                ra.credential_path, ra.credential_state = orig_cp, orig_cs
    finally:
        parent.close()
        grand.close()


def main() -> int:
    test_fanout_cut_answer_and_idempotent_retry()
    test_single_board_and_mixed_fanout()
    test_three_reads_one_sentence_no_traceback()
    print(f"report_uncertain_write_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
