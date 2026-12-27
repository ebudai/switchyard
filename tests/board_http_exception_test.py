#!/usr/bin/env python3
"""Every board HTTP read in scripts/ turns http.client.HTTPException (e.g. IncompleteRead) into its silent/error path."""

from __future__ import annotations

import http.client
import importlib.machinery
import importlib.util
import sys
import types
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

CHECKS = 0


def check(condition: bool, message: str) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(message)
    CHECKS += 1


def _load_script(name: str, rel_path: str) -> types.ModuleType:
    path = ROOT / rel_path
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    loader.exec_module(module)
    return module


class _IncompleteResponse:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, *_args):
        raise http.client.IncompleteRead(b'{"partial": ', 200)


def _incomplete_urlopen(*_args, **_kwargs):
    return _IncompleteResponse()


def _bad_status_urlopen(*_args, **_kwargs):
    raise http.client.BadStatusLine("raw-status-line")


def test_board_applied_models() -> None:
    from scripts import board_applied_models

    cfg = types.SimpleNamespace(project="pgu", board_url="http://127.0.0.1:1")
    state = board_applied_models.fetch_board_model_state(cfg, opener=_incomplete_urlopen)
    check(not state.reachable and "IncompleteRead" in state.reason, f"incomplete: {state}")
    state2 = board_applied_models.fetch_board_model_state(cfg, opener=_bad_status_urlopen)
    check(not state2.reachable and "BadStatusLine" in state2.reason and "raw-status-line" not in state2.reason,
          f"bad status: {state2}")


def test_board_tab() -> None:
    from scripts import board_tab

    ticks = iter([0.0, 1.0])
    ok = board_tab.wait_for_board(
        "http://127.0.0.1:1/", timeout=0.5, opener=_incomplete_urlopen,
        clock=lambda: next(ticks), sleep=lambda _s: None,
    )
    check(ok is False, f"wait_for_board returns False on IncompleteRead: {ok}")


def test_onboarding_readiness() -> None:
    from scripts import onboarding_readiness

    with mock.patch.object(onboarding_readiness.urllib.request, "urlopen", _incomplete_urlopen):
        doc, err = onboarding_readiness._board_workflow("http://127.0.0.1:1", timeout=1.0)
    check(doc is None and "IncompleteRead" in err, f"onboarding_readiness: {doc} {err!r}")


def test_publication_authority_and_publish_scripts() -> None:
    from scripts import switchyard_publication_authority as spa

    with mock.patch.object(spa.urllib.request, "urlopen", _incomplete_urlopen):
        try:
            spa.board_get("http://127.0.0.1:1", "/api/workflow")
            raise AssertionError("spa.board_get did not fail")
        except SystemExit as exc:
            check("cannot read /api/workflow" in str(exc), f"spa: {exc}")

    sp = _load_script("syrd1219_switchyard_publish", "scripts/switchyard-publish")
    with mock.patch.object(sp.urllib.request, "urlopen", _incomplete_urlopen):
        try:
            sp.board_get("http://127.0.0.1:1", "/api/publications?state=requested")
            raise AssertionError("switchyard-publish board_get did not fail")
        except SystemExit as exc:
            check("cannot read /api/publications" in str(exc), f"switchyard-publish: {exc}")

    spc = _load_script("syrd1219_switchyard_publish_candidate", "scripts/switchyard-publish-candidate")
    with mock.patch.object(spc.urllib.request, "urlopen", _incomplete_urlopen):
        repos, note = spc.board_commit_repositories("http://127.0.0.1:1")
    check(repos == [] and "could not be asked" in note, f"switchyard-publish-candidate: {repos} {note!r}")


def test_publisher_and_clients() -> None:
    from scripts.ticket_board import publisher, read_client, report_ancestry, report_closure, report_follow_up, write_client

    with mock.patch.object(publisher.urllib.request, "urlopen", _incomplete_urlopen):
        try:
            publisher.board_commit_repositories({"TICKET_BOARD_URL": "http://127.0.0.1:1"})
            raise AssertionError("publisher did not raise")
        except publisher.Handoff as exc:
            check(exc.outcome == "escalated" and exc.kind == "transient" and "could not be asked" in exc.text,
                  f"publisher: {exc}")

    rc = read_client.TicketBoardReadClient(board_url="http://127.0.0.1:1")
    with mock.patch.object(read_client.request, "urlopen", _incomplete_urlopen):
        try:
            rc.get_board()
            raise AssertionError("read_client did not raise")
        except read_client.TicketBoardReadError as exc:
            check("board unavailable" in str(exc), f"read_client: {exc}")

    def _incomplete_http_500(*_args, **_kwargs):
        err = read_client.urllib_error.HTTPError("http://127.0.0.1:1", 500, "Internal Server Error", {}, None)
        err.read = lambda *_a: (_ for _ in ()).throw(http.client.IncompleteRead(b'{"err": ', 200))
        raise err

    with mock.patch.object(read_client.request, "urlopen", _incomplete_http_500):
        try:
            rc.get_board()
            raise AssertionError("read_client HTTP 500 cut short did not raise")
        except read_client.TicketBoardReadError as exc:
            check(str(exc) == "HTTP 500", f"read_client HTTP 500 cut short: {exc!r}")

    with mock.patch.object(report_ancestry.urllib.request, "urlopen", _incomplete_urlopen):
        answer, err = report_ancestry.ask_identity("http://127.0.0.1:1")
    check(answer == {} and "did not answer" in err, f"report_ancestry: {answer} {err!r}")

    with mock.patch("urllib.request.urlopen", _incomplete_urlopen):
        try:
            report_closure.fetch_status("http://127.0.0.1:1", "tok", "r1")
            raise AssertionError("report_closure did not raise")
        except OSError as exc:
            check("incomplete" in str(exc).lower(), f"report_closure: {exc}")

    with mock.patch("urllib.request.urlopen", _incomplete_http_500):
        try:
            report_closure.fetch_status("http://127.0.0.1:1", "tok", "r1")
            raise AssertionError("report_closure HTTP 500 cut short did not raise")
        except OSError as exc:
            check(str(exc) == "HTTP 500", f"report_closure HTTP 500 cut short: {exc!r}")

    with mock.patch("urllib.request.urlopen", _incomplete_urlopen):
        try:
            report_follow_up.read_report("http://127.0.0.1:1/api/tickets", "SYRD-1", timeout=1.0)
            raise AssertionError("report_follow_up did not raise")
        except LookupError as exc:
            check("cannot read the upstream board" in str(exc), f"report_follow_up: {exc}")

    wc = write_client.TicketBoardWriteClient(
        board_url="http://127.0.0.1:1", socket_path="", report_board_url="http://127.0.0.1:1",
    )
    with mock.patch.object(write_client.request, "urlopen", _incomplete_urlopen):
        try:
            wc.report_destination()
            raise AssertionError("write_client.report_destination did not raise")
        except write_client.TicketBoardWriteError as exc:
            check("cannot read the upstream board" in str(exc), f"report_destination: {exc}")
        try:
            wc.read_workflow()
            raise AssertionError("write_client.read_workflow (http) did not raise")
        except write_client.TicketBoardWriteError as exc:
            check("could not read http://127.0.0.1:1/api/workflow" in str(exc), f"read_workflow http: {exc}")

    wc_sock = write_client.TicketBoardWriteClient(board_url="http://127.0.0.1:1", socket_path="/nonexistent.sock")

    class _FakeConn:
        def __init__(self, *_a, **_k):
            pass

        def request(self, *_a, **_k):
            pass

        def getresponse(self):
            return _IncompleteResponse()

        def close(self):
            pass

    with mock.patch.object(write_client, "UnixHTTPConnection", _FakeConn):
        try:
            wc_sock.read_workflow()
            raise AssertionError("write_client.read_workflow (socket) did not raise")
        except write_client.TicketBoardWriteError as exc:
            check("could not read the workflow from /nonexistent.sock" in str(exc), f"read_workflow sock: {exc}")
        try:
            wc_sock.verify_caller()
            raise AssertionError("write_client.verify_caller did not raise")
        except write_client.TicketBoardWriteError as exc:
            check("cannot reach /nonexistent.sock" in str(exc), f"verify_caller: {exc}")


def test_upstream_report_and_standalone_scripts() -> None:
    from scripts import upstream_report

    with mock.patch("urllib.request.urlopen", _incomplete_urlopen):
        check(upstream_report._board_takes_bound_credentials("http://127.0.0.1:1") is False, "upstream_report")

    hook = _load_script("syrd1219_idle_hook", "scripts/ticket-board-pane-idle-hook")
    with mock.patch.object(hook.request, "urlopen", _incomplete_urlopen):
        check(hook._active_in_progress_ticket_for_role("main", board_url="http://127.0.0.1:1") is None, "idle hook")

    vr = _load_script("syrd1219_verify_resume", "scripts/ticket-board-verify-resume")
    with mock.patch.object(vr.urllib.request, "urlopen", _incomplete_urlopen):
        res = vr._read_board("http://127.0.0.1:1", 1.0)
    check(res["ok"] is False and "incomplete" in res["error"].lower(), f"verify_resume: {res}")


def main() -> int:
    for name, case in sorted(globals().items()):
        if name.startswith("test_") and callable(case):
            case()
    print(f"board_http_exception_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
