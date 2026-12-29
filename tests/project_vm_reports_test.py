#!/usr/bin/env python3
"""SYRD-909: a project VM's tenant files reports to its parent's board on the host, and hears of closes.

- **The relay** (`project_vm_reports`): only a report, a follow-up, the board's public identity and the project's
  closed reports cross; what reaches the host's board is built from what was checked (a non-loopback Host, the report
  token, the body), and what comes back carries no write token and no cookie. Against a fixture board, and against the
  board's own rule that a proxied request gets no write token.
- **The supervisor**: the relay, the guest's link once per run with the credential on stdin, the `-R` ssh; nothing
  before the guest is ready, a missing credential said.
- **The runner's `report-parent`**: the parent's port and prefix from root's unit, refusals, `--none`.
- **Root's mint**: refused for a host tenant's slug, a slug with no VM, another account's VM, an undeclared board or one
  with no binding key; written root's, 0640 to the VM account's group, bound to the slug.
- **The guest's link**: only in the slug's own VM, as root, with a credential bound to the slug; the tenant's link, its
  credential 0600, `report_parent` declared on the host with its history; the same again changes nothing.
- **report_ancestry, upstream_report, report_parent**: a host-placed parent is a whole chain of one, and nothing in the
  guest tries to mint or refresh its credential.
- **The host setup's --report-credential.**
"""

from __future__ import annotations

import http.server
import io
import json
import os
import pwd
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.dont_write_bytecode = True
sys.path[:0] = [str(SCRIPTS), str(ROOT)]
import project_vm  # noqa: E402
import project_vm_lanes as lanes  # noqa: E402
import project_vm_reports as reports  # noqa: E402
import project_vm_supervisor as supervisor  # noqa: E402
from scripts import project_vm_report_credential as mint  # noqa: E402
from scripts import report_parent, team_launcher, upstream_report, upstream_report_sinks  # noqa: E402
from scripts import tenant_placement, vm_report_link  # noqa: E402
from scripts.ticket_board import board_identity, report_ancestry as ra, ui_delegation  # noqa: E402
from scripts.ticket_board.report_follow_up import bound_token, credential_project  # noqa: E402
# The runner's own imports, from the scripts directory: the same files, other module objects (SYRD-908's lesson).
from ticket_board import board_identity as runner_identity, report_ancestry as runner_ancestry  # noqa: E402
import fixture_processes  # noqa: E402

CHECKS = 0
ME = pwd.getpwuid(os.getuid()).pw_name
PARENT = {"project": "par", "port": 23326, "ticket_prefix": "PAR", "name": "Parent board"}
INFO = {"slug": "vmp", "ssh_port": 40022, "board_port": 21527, "report_parent": PARENT}
TOKEN = bound_token("k" * 43, "vmp")


def check(condition: object, detail: object) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


class Patched:
    def __init__(self, target, **values):
        self.target, self.values, self.saved = target, values, {}

    def __enter__(self):
        for name, value in self.values.items():
            self.saved[name] = getattr(self.target, name)
            setattr(self.target, name, value)
        return self

    def __exit__(self, *_):
        for name, value in self.saved.items():
            setattr(self.target, name, value)


def refused(head: bytes, said: str) -> None:
    try:
        reports.checked_request(head)
    except reports.RelayRefusal as why:
        check(said in str(why), f"{head[:60]!r}: refused, saying {said!r}: {why}")
        return
    check(False, f"{head[:60]!r} is not a report and must not cross")


# --- the relay ---------------------------------------------------------------------------------------------------


def test_only_reports_cross() -> None:
    config = reports.checked_request(b"GET /api/client-config HTTP/1.1\r\nHost: x\r\nCookie: tb_ui_session=1")
    check(config == {"method": "GET", "target": "/api/client-config", "token": "", "length": 0}, config)
    status = reports.checked_request(
        f"GET /api/report-status?installed={'b' * 40}&release={'a' * 40} HTTP/1.1\r\n"
        f"X-Ticket-Board-Report-Token: {TOKEN}".encode())
    check(status["target"] == f"/api/report-status?release={'a' * 40}&installed={'b' * 40}"
          and status["token"] == TOKEN, f"the status query rebuilt from checked values, in order: {status}")
    for path in sorted(reports.POSTS):
        posted = reports.checked_request(f"POST {path} HTTP/1.1\r\nContent-Type: application/json\r\n"
                                         f"Content-Length: 12\r\nX-Ticket-Board-Report-Token: {TOKEN}".encode())
        check(posted == {"method": "POST", "target": path, "token": TOKEN, "length": 12}, posted)
    refused(b"POST /api/tickets/actions/create_ticket HTTP/1.1\r\nContent-Type: application/json\r\n"
            b"Content-Length: 2", "is not a report")
    refused(b"POST /api/tickets/PAR-1/actions/set_blockers HTTP/1.1\r\nContent-Length: 2", "is not a report")
    own = reports.checked_request(b"GET /api/tickets/PAR-1 HTTP/1.1\r\nHost: x")
    check(own == {"method": "GET", "target": "/api/tickets/PAR-1", "token": "", "length": 0},
          f"one ticket, which a follow-up's preview reads (its answer is checked on the way back): {own}")
    for path in (b"/api/tickets", b"/api/tickets/PAR-1?x=1", b"/api/tickets/par-1", b"/api/tickets/PAR-0",
                 b"/api/tickets/PAR-1/comments", b"/api/tickets/PAR-1/screenshot"):
        refused(b"GET " + path + b" HTTP/1.1", "is not a report")
    refused(b"GET / HTTP/1.1", "is not a report")
    refused(b"POST /api/client-config HTTP/1.1\r\nContent-Length: 0", "is not a report")
    refused(b"GET /api/client-config?x=1 HTTP/1.1", "is not a report")
    refused(b"POST /api/ui/delegations HTTP/1.1\r\nContent-Type: application/json\r\nContent-Length: 2",
            "is not a report")
    refused(b"GET /api/report-status?release=main HTTP/1.1", "full commit hash")
    refused(f"GET /api/report-status?release={'a' * 40}&release={'b' * 40} HTTP/1.1".encode(), "once")
    refused(f"GET /api/report-status?ticket={'a' * 40} HTTP/1.1".encode(), "only release")
    refused(b"GET /api/%63lient-config HTTP/1.1", "plain path")
    refused(b"GET http://127.0.0.1:23326/api/client-config HTTP/1.1", "is a path")
    refused(b"GET //evil/api/client-config HTTP/1.1", "is a path")
    refused(b"POST /api/tickets/actions/file_report HTTP/1.1\r\nContent-Type: text/plain\r\nContent-Length: 2",
            "takes JSON")
    refused(b"POST /api/tickets/actions/file_report HTTP/1.1\r\nContent-Type: application/json\r\n"
            b"Transfer-Encoding: chunked", "Content-Length")
    refused(f"POST /api/tickets/actions/file_report HTTP/1.1\r\nContent-Type: application/json\r\n"
            f"Content-Length: {reports.BODY_LIMIT + 1}".encode(), "1 to")
    refused(b"POST /api/tickets/actions/file_report HTTP/1.1\r\nContent-Type: application/json\r\n"
            b"Content-Length: 0", "1 to")
    refused(b"GET /api/client-config HTTP/1.1\r\nContent-Length: 3", "takes no body")
    refused(b"GET /api/client-config HTTP/1.1\r\nHost: a\r\nHost: b", "repeated")
    refused(b"GET /api/client-config HTTP/1.1\r\nX-Ticket-Board-Report-Token: a b", "not one")
    refused(b"GET /api/client-config HTTP/2", "request line")
    refused("GET /api/client-config HTTP/1.1\r\nX: é".encode(), "ASCII")


def test_what_reaches_the_board_is_built_here() -> None:
    request = reports.checked_request(f"POST /api/tickets/actions/file_report HTTP/1.1\r\nContent-Type: "
                                      f"application/json\r\nContent-Length: 2\r\nX-Ticket-Board-Report-Token: "
                                      f"{TOKEN}\r\nX-Ticket-Board-Write-Token: stolen\r\nCookie: s=1\r\n"
                                      "X-Forwarded-For: 127.0.0.1\r\nTailscale-User-Login: eric".encode())
    sent = reports.outbound(request, b"{}", "vmp").decode()
    head, _, body = sent.partition("\r\n\r\n")
    lines = head.split("\r\n")
    check(lines[0] == "POST /api/tickets/actions/file_report HTTP/1.1" and body == "{}", sent)
    check(sorted(line.split(":")[0] for line in lines[1:]) == sorted(
        ["Host", "Connection", "Accept", "X-Ticket-Board-Report-Token", "Content-Type", "Content-Length"]),
        f"only the headers built here: {lines}")
    check("Host: vmp.vm-report-relay.invalid" in lines and f"X-Ticket-Board-Report-Token: {TOKEN}" in lines,
          f"a Host that names no loopback, and the report token: {lines}")


def test_the_board_itself_withholds_its_write_token_from_the_relay() -> None:
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    client = socket.create_connection(listener.getsockname())
    accepted, _ = listener.accept()
    try:
        relayed = SimpleNamespace(role_authority=None, headers={"Host": reports.relay_host("vmp")}, connection=accepted,
                                  write_token="the-write-token")
        direct = SimpleNamespace(role_authority=None, headers={"Host": "127.0.0.1:23326"}, connection=accepted,
                                 write_token="the-write-token")
        check(ui_delegation.page_write_token(relayed) == "", "the relay's Host makes the board's page token none")
        check(ui_delegation.page_write_token(direct) == "the-write-token",
              "where a loopback Host would have had it (why a plain forward is not enough)")
    finally:
        for s in (client, accepted, listener):
            s.close()


class Board(http.server.BaseHTTPRequestHandler):
    seen: list = []

    def log_message(self, *_):
        pass

    def _send(self, status: int, document: dict) -> None:
        body = json.dumps(document).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Set-Cookie", "tb_ui_session=abc")
        self.send_header("X-Secret", "1")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        Board.seen.append(("GET", self.path, dict(self.headers), b""))
        if self.path == "/api/client-config":
            # SYRD-922: every token the board's identity could ever carry, whatever its case, stays on the host.
            return self._send(200, {"project": "par", "ticket_prefix": "PAR", "write_token": "SECRET",
                                    "report_token": "SECRET2", "Session_Token": "SECRET3", "report_groups": True})
        if self.path.startswith("/api/tickets/PAR-"):
            return self._send(200, {"id": self.path.rsplit("/", 1)[1],
                                    "origin_project": "vmp" if self.path.endswith("-1") else "other"})
        return self._send(200, {"reports": [], "path": self.path})

    def do_POST(self):  # noqa: N802
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        Board.seen.append(("POST", self.path, dict(self.headers), body))
        return self._send(403 if b"forbidden" in body else 201, {"ticket": {"id": "PAR-1"}})


def ask(path: Path, raw: bytes) -> bytes:
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(10)
        conn.connect(str(path))
        conn.sendall(raw)
        data = b""
        while chunk := conn.recv(65536):
            data += chunk
    return data


def test_the_relay_carries_reports_to_the_board_and_nothing_else() -> None:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Board)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    Board.seen = []
    try:
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            relay = reports.Relay(Path(tmp), INFO, {**PARENT, "port": server.server_address[1]})
            check(relay.bind() == "", "the relay listens")
            check(stat.S_IMODE(os.stat(relay.path).st_mode) == 0o600, "on a socket the VM account's alone")
            config = ask(relay.path, b"GET /api/client-config HTTP/1.1\r\nHost: 127.0.0.1:23326\r\n"
                                     b"Cookie: tb_ui_session=x\r\n\r\n")
            head, _, body = config.partition(b"\r\n\r\n")
            check(head.startswith(b"HTTP/1.1 200") and json.loads(body) == {"project": "par", "ticket_prefix": "PAR",
                                                                          "report_groups": True},
                  f"the board's identity, without its write token, report token or session token: {config!r}")
            check(b"SECRET" not in config, f"no token's value either: {config!r}")
            check(b"Set-Cookie" not in head and b"X-Secret" not in head, f"no header of the board's but its type: {head}")
            report = json.dumps({"origin_project": "vmp", "title": "t"}).encode()
            filed = ask(relay.path, b"POST /api/tickets/actions/file_report HTTP/1.1\r\nContent-Type: application/json"
                                    + f"\r\nContent-Length: {len(report)}\r\nX-Ticket-Board-Report-Token: {TOKEN}\r\n"
                                      "X-Ticket-Board-Write-Token: stolen\r\n\r\n".encode() + report)
            check(filed.startswith(b"HTTP/1.1 201") and b"PAR-1" in filed, f"the report filed: {filed!r}")
            denied = ask(relay.path, b"POST /api/tickets/actions/report_follow_up HTTP/1.1\r\nContent-Type: "
                                     b"application/json\r\nContent-Length: 13\r\n\r\n\"forbidden!!\"")
            check(denied.startswith(b"HTTP/1.1 403"), f"the board's own refusal comes back as it is: {denied!r}")
            before = len(Board.seen)
            for raw in (b"POST /api/tickets/actions/create_ticket HTTP/1.1\r\nContent-Type: application/json\r\n"
                        b"Content-Length: 2\r\n\r\n{}", b"GET / HTTP/1.1\r\n\r\n", b"GET /api/tickets HTTP/1.1\r\n\r\n",
                        b"x" * (reports.HEAD_LIMIT + 10)):
                said = ask(relay.path, raw)
                check(said.startswith(b"HTTP/1.1 403"), f"{raw[:40]!r}: refused by the relay: {said[:120]!r}")
            check(len(Board.seen) == before, f"and the board never saw them: {Board.seen[before:]}")
            mine = ask(relay.path, b"GET /api/tickets/PAR-1 HTTP/1.1\r\n\r\n")
            check(mine.startswith(b"HTTP/1.1 200") and b'"origin_project": "vmp"' in mine,
                  f"one of this VM's own reports, for a follow-up's preview: {mine!r}")
            theirs = ask(relay.path, b"GET /api/tickets/PAR-2 HTTP/1.1\r\n\r\n")
            check(theirs.startswith(b"HTTP/1.1 403") and b"PAR-2 is not one of vmp's reports" in theirs
                  and b"other" not in theirs, f"anyone else's ticket is not read through the relay: {theirs!r}")
            status = ask(relay.path, f"GET /api/report-status?release={'a' * 40} HTTP/1.1\r\n"
                                     f"X-Ticket-Board-Report-Token: {TOKEN}\r\n\r\n".encode())
            check(status.startswith(b"HTTP/1.1 200"), f"the listener's poll: {status!r}")
            for method, path, headers, _body in Board.seen:
                names = {name.lower() for name in headers}
                check(headers.get("Host") == "vmp.vm-report-relay.invalid"
                      and names <= {"host", "connection", "accept", "x-ticket-board-report-token", "content-type",
                                    "content-length", "accept-encoding"},
                      f"{method} {path}: the board saw only what the relay built: {headers}")
            check(relay.counts == {"passed": 6, "refused": 4, "busy": 0}, relay.counts)
            with Patched(reports, RESPONSE_LIMIT=10):
                big = ask(relay.path, b"GET /api/client-config HTTP/1.1\r\n\r\n")
            check(big.startswith(b"HTTP/1.1 502") and b"more than 10 bytes" in big, f"answers are bounded: {big!r}")
            relay.close()
            check(not relay.path.exists(), "its socket goes with it")
    finally:
        server.shutdown()
        server.server_close()
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        dead = socket.socket()
        dead.bind(("127.0.0.1", 0))
        port = dead.getsockname()[1]
        dead.close()
        relay = reports.Relay(Path(tmp), INFO, {**PARENT, "port": port})
        relay.bind()
        down = ask(relay.path, b"GET /api/client-config HTTP/1.1\r\n\r\n")
        relay.close()
        check(down.startswith(b"HTTP/1.1 502") and b"did not answer" in down, f"a board that is down: {down!r}")


def test_a_parent_is_checked_and_a_credential_read() -> None:
    check(reports.parent_of(INFO) == PARENT, "a recorded parent")
    for bad in ({**PARENT, "project": "vmp"}, {**PARENT, "port": 21527}, {**PARENT, "port": 40022},
                {**PARENT, "port": "23326"}, {**PARENT, "ticket_prefix": "par"}, {**PARENT, "project": "Bad"}):
        check(reports.parent_of({**INFO, "report_parent": bad}) == {}, f"refused: {bad}")
    check(reports.parent_of({**INFO, "report_parent": {**PARENT, "name": "a\x1b]2;x"}})["name"] == "par",
          "a name that is not plain text is the slug")
    check(reports.parent_of({k: v for k, v in INFO.items() if k != "report_parent"}) == {}, "no parent")
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        path = reports.credential_file("vmp", "par", Path(tmp))
        check(path == Path(tmp) / "vmp" / "par.env", path)
        try:
            reports.read_credential(path)
            check(False, "a missing credential")
        except reports.RelayRefusal as why:
            check("--report-credential SLUG:PARENT" in str(why), f"names the User's step: {why}")
        path.parent.mkdir()
        path.write_text(f"# x\nTICKET_BOARD_TENANT_REPORT_TOKEN={TOKEN}\n")
        check(reports.read_credential(path) == TOKEN, "the token")
        path.write_text("TICKET_BOARD_TENANT_REPORT_TOKEN=a b\n")
        try:
            reports.read_credential(path)
            check(False, "not a token")
        except reports.RelayRefusal as why:
            check("holds no report token" in str(why), why)


# --- the supervisor ----------------------------------------------------------------------------------------------


class FakeProcess:
    made: list = []

    def __init__(self, argv, **kw):
        self.argv, self.kw, self.code, self.pid = argv, kw, None, 4242
        self.written = io.BytesIO()
        self.stdin = SimpleNamespace(write=self.written.write, close=lambda: None)
        self.stderr = io.BytesIO(b"")
        self.returncode = None
        FakeProcess.made.append(self)

    def poll(self):
        self.returncode = self.code
        return self.code

    def terminate(self):
        self.code = -15

    def wait(self, timeout=None):
        return self.code

    kill = terminate


def test_the_supervisor_carries_reports_once_the_guest_is_ready() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        directory, status_dir, creds = Path(tmp) / "vmp", Path(tmp) / "status", Path(tmp) / "creds"
        directory.mkdir()
        status_dir.mkdir()
        (directory / "vm.json").write_text(json.dumps({**INFO, "cpus": 2, "mem_mib": 2048}))
        FakeProcess.made = []
        registry = Path(tmp) / "registry"
        registry.mkdir()
        with Patched(supervisor.subprocess, Popen=FakeProcess), Patched(reports, CREDENTIAL_ROOT=creds), \
                Patched(team_launcher, switchyard_registry_dir=lambda: registry), \
                Patched(supervisor.os, killpg=lambda pid, sig: None):
            sup = supervisor.Supervisor(directory, status_dir)
            check(sup.parent == PARENT and sup.relay is not None, "a VM with a parent has a relay")
            sup.tend_reports(100.0)
            check(sup.relay.server is not None and FakeProcess.made == [],
                  f"the relay listens at once; nothing goes to the guest before it is ready: {FakeProcess.made}")
            sup.guest_ready = True
            sup.tend_reports(101.0)
            check("--report-credential" in sup.record["reports"]["link"]["error"],
                  f"no credential yet: said, and the User's step named: {sup.record['reports']}")
            tunnels = [p for p in FakeProcess.made if "-R" in p.argv]
            check(len(tunnels) == 1 and tunnels[0].argv == supervisor.reports_argv(directory, INFO, PARENT),
                  f"the -R ssh carries the relay all the same: {[p.argv for p in FakeProcess.made]}")
            path = creds / "vmp" / "par.env"
            path.parent.mkdir(parents=True)
            path.write_text(f"TICKET_BOARD_TENANT_REPORT_TOKEN={TOKEN}\n")
            sup.tend_reports(130.0)
            check(not [p for p in FakeProcess.made if "sudo" in p.argv[-1]], "the next try waits its minute")
            sup.tend_reports(162.0)
            links = [p for p in FakeProcess.made if "sudo" in p.argv[-1]]
            check(len(links) == 1 and links[0].argv == supervisor.report_link_argv(directory, INFO, PARENT)
                  and links[0].written.getvalue() == TOKEN.encode() + b"\n",
                  f"the guest's link, with the credential on stdin and nowhere in its argv: {links}")
            check(TOKEN not in " ".join(links[0].argv), "the token is never an argument")
            links[0].code = 1
            sup.tend_reports(163.0)
            sup.tend_reports(200.0)
            check(not sup.linked and len([p for p in FakeProcess.made if "sudo" in p.argv[-1]]) == 1
                  and sup.record["reports"]["link"] == {"ok": False, "exit": 1, "error": ""},
                  f"a link that failed is said, and tried again only after its minute: {sup.record['reports']}")
            sup.tend_reports(224.0)
            links = [p for p in FakeProcess.made if "sudo" in p.argv[-1]]
            check(len(links) == 2, f"then once more: {len(links)}")
            links[1].code = 0
            sup.tend_reports(225.0)
            sup.tend_reports(400.0)
            check(sup.linked and len([p for p in FakeProcess.made if "sudo" in p.argv[-1]]) == 2
                  and sup.record["reports"]["link"]["ok"], f"once per run: {sup.record['reports']}")
            sup.stop_forward()
            check(not (directory / reports.SOCKET_NAME).exists() and not sup.linked,
                  "stopping ends the relay, and the next run links again")
    argv = supervisor.reports_argv(Path("/v/vms/vmp"), INFO, PARENT)
    check(argv[argv.index("-R") + 1] == "127.0.0.1:23326:/v/vms/vmp/reports.sock" and "-N" in argv
          and "ExitOnForwardFailure=yes" in argv and argv[-1] == "switchyard-vm@127.0.0.1"
          and "BatchMode=yes" in argv, f"the guest's own loopback, at the parent's port, to the relay: {argv}")
    link = supervisor.report_link_argv(Path("/v/vms/vmp"), INFO, PARENT)
    check(link[-1] == "sudo -n python3 -I -B /opt/switchyard/current/scripts/vm_report_link.py vmp par "
                      "http://127.0.0.1:23326 PAR 'Parent board'", f"one quoted command, in the guest's release: {link}")



# --- SYRD-922: the link's deadline, the relay's bounds, a host tenant of the slug --------------------------------

HANG = r"""
import os, sys, time
with open(sys.argv[1], "a") as out:
    out.write("started\n")
child = os.fork()
if child == 0:  # in the link's own group: it must end with it
    time.sleep(3600)
    os._exit(0)
with open(sys.argv[2], "w") as out:
    out.write(str(child))
sys.stderr.write("linking...\n")
sys.stderr.flush()
time.sleep(3600)
"""
FLOOD = r"""
import sys
with open(sys.argv[1], "a") as out:
    out.write("started\n")
for _ in range(1024):
    sys.stderr.write("x" * 1023 + "\n")
sys.stderr.write("the last word\n")
sys.stderr.flush()
sys.exit(1)
"""


def gone(pid: int) -> bool:
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except OSError:
        return True
    return state == "Z"  # killed, awaiting its reaper


def linked_vm(tmp: Path) -> tuple:
    directory, status_dir, creds, registry = (Path(tmp) / name for name in ("vmp", "status", "creds", "registry"))
    for path in (directory, status_dir, registry, creds / "vmp"):
        path.mkdir(parents=True)
    (directory / "vm.json").write_text(json.dumps({**INFO, "cpus": 2, "mem_mib": 2048}))
    (creds / "vmp" / "par.env").write_text(f"TICKET_BOARD_TENANT_REPORT_TOKEN={TOKEN}\n")
    return directory, status_dir, creds, registry


def run_link(sup, tmp: Path, guard: float) -> tuple[float, list[str]]:
    """Tend until the guest's link (a real stand-in process) has ended; (seconds it took, starts seen)."""
    started_log = Path(tmp) / "starts"
    started = time.time()
    sup.tend_reports(started)
    while sup.link is not None and time.time() - started < guard:
        time.sleep(0.05)
        sup.tend_reports(time.time())
    return time.time() - started, started_log.read_text().splitlines() if started_log.exists() else []


def test_the_guests_link_ends_at_its_deadline_and_its_stderr_is_drained() -> None:
    sleeper = [sys.executable, "-c", "import time; time.sleep(3600)"]
    for name, script, deadline in (("hang", HANG, 1.0), ("flood", FLOOD, supervisor.LINK_DEADLINE)):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            directory, status_dir, creds, registry = linked_vm(Path(tmp))
            pidfile = Path(tmp) / "child"
            argv = [sys.executable, "-c", script, str(Path(tmp) / "starts"), str(pidfile)]
            with Patched(reports, CREDENTIAL_ROOT=creds), Patched(team_launcher, switchyard_registry_dir=lambda: registry), \
                    Patched(supervisor, LINK_DEADLINE=deadline, report_link_argv=lambda *a: argv,
                            reports_argv=lambda *a: sleeper):
                sup = supervisor.Supervisor(directory, status_dir)
                sup.guest_ready = True
                try:
                    took, _starts = run_link(sup, Path(tmp), guard=30.0)
                    link = sup.record["reports"].get("link", {})
                    if name == "hang":
                        check(sup.link is None and took < deadline + 5
                              and link == {"ok": False, "error": "the guest's link did not finish in 1 s; ended, and "
                                                                 "tried again in a minute"},
                              f"a link that never ends is ended at its deadline and said so: {took:.1f}s, {link}")
                        child = int(pidfile.read_text())
                        for _ in range(100):
                            if gone(child):
                                break
                            time.sleep(0.05)
                        check(gone(child), f"its whole group with it: the child it forked ({child}) is gone too")
                    else:
                        check(sup.link is None and took < 30 and link == {"ok": False, "exit": 1, "error": "the last word"},
                              f"a link that writes a MiB to stderr is drained while it runs, ends by itself, and its "
                              f"last line is said: {took:.1f}s, {link}")
                    now = time.time()
                    sup.tend_reports(now + 30)
                    check(len(Path(tmp, "starts").read_text().splitlines()) == 1, f"{name}: the next try waits its minute")
                    sup.tend_reports(now + 61)
                    for _ in range(200):  # the new process writes its line once it runs
                        if len(Path(tmp, "starts").read_text().splitlines()) == 2:
                            break
                        time.sleep(0.05)
                    check(len(Path(tmp, "starts").read_text().splitlines()) == 2 and sup.link is not None,
                          f"{name}: then it is tried again, as after a failure")
                finally:
                    sup.stop_forward()
                check(sup.link is None, f"{name}: stopping ends the link")
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        bounded = supervisor.BoundedChild([sys.executable, "-c", FLOOD, str(Path(tmp) / "starts")], stdin_data=b"",
                                          deadline=time.time() + 60)
        while bounded.poll(time.time()) is None:
            time.sleep(0.05)
        bounded.drain.join(5)
        check(len(bounded.tail) <= supervisor.BoundedChild.TAIL_BYTES and bounded.last_line() == "the last word",
              f"only the tail of a flood is kept: {len(bounded.tail)} bytes")


def test_the_guests_setup_ends_at_its_deadline_and_its_stderr_is_drained() -> None:
    """SYRD-948: the lanes' guest setup has the link's shape now: its own group, its stderr drained, a deadline."""
    for name, script, deadline in (("hang", HANG, 1.0), ("flood", FLOOD, supervisor.SETUP_DEADLINE)):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            directory, status_dir, creds, registry = linked_vm(Path(tmp))
            (directory / "key.pub").write_text("ssh-ed25519 AAAA probe\n")
            pidfile, starts = Path(tmp) / "child", Path(tmp) / "starts"
            argv = [sys.executable, "-c", script, str(starts), str(pidfile)]
            with Patched(reports, CREDENTIAL_ROOT=creds), Patched(team_launcher, switchyard_registry_dir=lambda: registry), \
                    Patched(supervisor, SETUP_DEADLINE=deadline, guest_setup_argv=lambda *a: argv), \
                    Patched(lanes, guest_setup_script=lambda *a: "the guest's setup\n"):
                sup = supervisor.Supervisor(directory, status_dir)
                sup.tunnels[lanes.ADMIN] = {"state": {"state": "up"}, "process": None}
                try:
                    begun = time.time()
                    sup.tend_setup(begun)
                    while sup.setup is not None and time.time() - begun < 30:
                        time.sleep(0.05)
                        sup.tend_setup(time.time())
                    took, said = time.time() - begun, sup.record.get("lanes_setup", {})
                    if name == "hang":
                        # SYRD-959: no sooner than its deadline either, which runs from the setup's start.
                        check(sup.setup is None and deadline - 0.05 <= took < deadline + 5 and not sup.guest_ready
                              and said == {"ok": False, "error": "the guest's setup did not finish in 1 s; ended, and "
                                                                 "tried again in 30 s"},
                              f"a setup that never ends is ended at its deadline and said so: {took:.1f}s, {said}")
                        child = int(pidfile.read_text())
                        for _ in range(100):
                            if gone(child):
                                break
                            time.sleep(0.05)
                        check(gone(child), f"its whole group with it: the child it forked ({child}) is gone too")
                    else:
                        check(sup.setup is None and took < 30 and not sup.guest_ready
                              and said == {"ok": False, "exit": 1, "error": "the last word"},
                              f"a setup that writes a MiB to stderr is drained while it runs, ends by itself, and its "
                              f"last line is said: {took:.1f}s, {said}")
                    now = time.time()
                    sup.tend_setup(now + 29)
                    check(len(starts.read_text().splitlines()) == 1 and sup.setup is None,
                          f"{name}: the next try waits its 30 s")
                    sup.tend_setup(now + 31)
                    for _ in range(200):
                        if len(starts.read_text().splitlines()) == 2:
                            break
                        time.sleep(0.05)
                    check(len(starts.read_text().splitlines()) == 2 and sup.setup is not None,
                          f"{name}: then it is tried again, as after a failure")
                    running = sup.setup.process.pid
                finally:
                    sup.stop_forward()
                check(sup.setup is None and gone(running), f"{name}: stopping ends the setup, its group with it")


SLOW_SETUP = r"""
import sys, time
with open(sys.argv[1], "a") as out:
    out.write("started\n")
taken = sys.stdin.read()
time.sleep(1.5)
with open(sys.argv[2], "w") as out:
    out.write(taken)
"""


def test_a_guest_setup_that_succeeds_within_its_deadline_makes_the_guest_ready() -> None:
    """SYRD-959: a setup that takes several polls and exits 0, under the real SETUP_DEADLINE, polled with the wall clock
    as the loop polls it: the guest is ready, the lanes' setup ok, no timeout said -- its deadline runs from its start."""
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        directory, status_dir, creds, registry = linked_vm(Path(tmp))
        (directory / "key.pub").write_text("ssh-ed25519 AAAA probe\n")
        starts, given = Path(tmp) / "starts", Path(tmp) / "given"
        argv = [sys.executable, "-c", SLOW_SETUP, str(starts), str(given)]
        with Patched(reports, CREDENTIAL_ROOT=creds), Patched(team_launcher, switchyard_registry_dir=lambda: registry), \
                Patched(supervisor, guest_setup_argv=lambda *a: argv), \
                Patched(lanes, guest_setup_script=lambda *a: "the guest's setup\n"):
            sup = supervisor.Supervisor(directory, status_dir)
            sup.tunnels[lanes.ADMIN] = {"state": {"state": "up"}, "process": None}
            try:
                begun = time.time()
                sup.tend_setup(begun)
                polls = 0
                while sup.setup is not None and time.time() - begun < 30:
                    time.sleep(0.25)
                    polls += 1
                    sup.tend_setup(time.time())
                took, said = time.time() - begun, sup.record.get("lanes_setup", {})
                check(supervisor.SETUP_DEADLINE == 300.0 and sup.setup is None and sup.guest_ready is True
                      and said.get("ok") is True and set(said) == {"ok", "at"} and begun + 1.5 <= said["at"] <= begun + 30
                      and 1.5 <= took < 30 and polls >= 4,
                      f"a setup that takes {took:.2f}s over {polls} polls and exits 0: the guest ready, the lanes' setup "
                      f"ok, no timeout said: {sup.guest_ready} {said}")
                check(given.read_text() == "the guest's setup\n", "it was handed the guest's setup script on stdin")
                sup.tend_setup(time.time() + 3600)
                check(sup.setup is None and len(starts.read_text().splitlines()) == 1,
                      "a ready guest's setup is not run again")
            finally:
                sup.stop_forward()


class Echo:
    """A stand-in for a lane's socket: echoes what it is sent."""

    def __init__(self, path: Path) -> None:
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(str(path))
        self.server.listen(64)
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                end, _ = self.server.accept()
            except OSError:
                return
            threading.Thread(target=self._echo, args=(end,), daemon=True).start()

    @staticmethod
    def _echo(end: socket.socket) -> None:
        with end:
            while data := end.recv(4096):
                end.sendall(data)


def test_the_relays_connections_are_bounded_and_the_lanes_keep_carrying() -> None:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Board)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    deadline = 3.0
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp, Patched(reports, REQUEST_DEADLINE=deadline):
        relay = reports.Relay(Path(tmp), INFO, {**PARENT, "port": server.server_address[1]})
        check(relay.bind() == "", "the relay listens")
        echo = Echo(lanes.socket_path(Path(tmp), lanes.ADMIN))
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()
        listener = lanes.Listener(Path(tmp), {"board_port": port}, peer_uid=lambda connection: None)
        check(listener.bind() == "", "the board's listener, in the same process")
        slow: list[dict] = []

        def dribble(n: int) -> None:
            seen = {"n": n, "answer": b"", "ended": None}
            slow.append(seen)
            with socket.socket(socket.AF_UNIX) as conn:
                conn.connect(str(relay.path))
                conn.settimeout(0.2)
                begun = time.monotonic()
                pieces = [bytes([byte]) for byte in b"GET /api/client-config HTTP/1.1\r\n" + b"X-Slow: " + b"a" * 4000]
                if n == 0:  # a report's head in ten pieces (2 s), then its body a byte at a time: one deadline for both
                    pieces = [b"POST /api/tickets/actions/file_report HTTP/1.1\r\nContent-Type: application/json\r\n"]
                    pieces += [f"X-Pad-{i}: a\r\n".encode() for i in range(8)]
                    pieces += [b"Content-Length: 60000\r\n\r\n"] + [b"x"] * 60000
                for piece in pieces:
                    try:
                        conn.sendall(piece)
                        seen["answer"] += conn.recv(4096)
                    except TimeoutError:
                        continue  # nothing to read yet: send the next byte
                    except OSError:
                        break
                    if seen["answer"] or time.monotonic() - begun > 60:
                        break
                seen["ended"] = time.monotonic() - begun

        threads = [threading.Thread(target=dribble, args=(n,), daemon=True) for n in range(reports.MAX_CONNECTIONS)]
        for thread in threads:
            thread.start()
        time.sleep(0.5)
        begun = time.monotonic()
        try:
            extra = ask(relay.path, b"GET /api/client-config HTTP/1.1\r\n\r\n")
        except ConnectionResetError:
            extra = b"reset: the relay closed without reading it, and its answer was lost"
        check(extra.startswith(b"HTTP/1.1 503") and b"the relay is busy" in extra and time.monotonic() - begun < 1,
              f"with {reports.MAX_CONNECTIONS} slow senders holding every slot, one more is refused at once: {extra!r}")
        carried = []
        for n in range(20):
            with socket.create_connection(("127.0.0.1", port), timeout=5) as conn:
                conn.sendall(f"ping {n}".encode())
                carried.append(conn.recv(100))
        check(carried == [f"ping {n}".encode() for n in range(20)] and listener.counts.get(lanes.ADMIN) == 20,
              f"and meanwhile the board's lanes carry every connection: {carried[:3]}, {listener.counts}")
        for thread in threads:
            thread.join(deadline + 10)
        check(len(slow) == reports.MAX_CONNECTIONS
              and all(s["ended"] is not None and s["ended"] < deadline + 1.5 and s["answer"].startswith(b"HTTP/1.1 403")
                      and f"the request took longer than {deadline:.0f} s".encode() in s["answer"] for s in slow),
              f"each slow sender, the head's and the body's alike, is ended at the request's overall deadline, "
              f"not per recv nor per part: "
              f"{[(s['ended'], s['answer'][:80]) for s in slow]}")
        after = ask(relay.path, b"GET /api/client-config HTTP/1.1\r\n\r\n")
        check(after.startswith(b"HTTP/1.1 200"), f"then every slot is free again: {after[:60]!r}")
        for raw in [b"GET / HTTP/1.1\r\n\r\n"] * (reports.MAX_CONNECTIONS + 2):
            check(ask(relay.path, raw).startswith(b"HTTP/1.1 403"), "a refusal frees its slot")
        check(ask(relay.path, b"GET /api/client-config HTTP/1.1\r\n\r\n").startswith(b"HTTP/1.1 200")
              and relay.counts["busy"] == 1, f"so more refusals than slots leave none held: {relay.counts}")

        # SYRD-948: one more than the slots that dribbles its head is turned away within BUSY_WAIT, not the request's
        # deadline -- the accept thread turns it away itself, so every report behind it would wait that long.
        holders = []
        for _ in range(reports.MAX_CONNECTIONS):
            holder = socket.socket(socket.AF_UNIX)
            holder.connect(str(relay.path))
            holder.sendall(b"GET /api/client-config HTTP/1.1\r\n")  # a head never finished: the slot stays held
            holders.append(holder)
        wait_until = time.monotonic() + 5
        while relay.slots._value > 0 and time.monotonic() < wait_until:
            time.sleep(0.01)
        turned: dict = {}

        def head_dribbler() -> None:
            with socket.socket(socket.AF_UNIX) as conn:
                conn.connect(str(relay.path))
                conn.settimeout(0.1)
                begun = time.monotonic()
                answer = b""
                for byte in b"GET /api/client-config HTTP/1.1\r\nX-Slow: " + b"a" * 400:
                    try:
                        conn.sendall(bytes([byte]))
                        answer += conn.recv(4096)
                    except TimeoutError:
                        continue
                    except OSError:
                        break
                    if answer or time.monotonic() - begun > deadline + 5:
                        break
                turned.update(answer=answer, took=time.monotonic() - begun)

        busy_before = relay.counts["busy"]
        dribbler = threading.Thread(target=head_dribbler, daemon=True)
        dribbler.start()
        wait_until = time.monotonic() + 5
        while relay.counts["busy"] == busy_before and time.monotonic() < wait_until:
            time.sleep(0.01)
        holders.pop().close()  # a slot frees while the dribbler is being turned away
        begun = time.monotonic()
        prompt = ask(relay.path, b"GET /api/client-config HTTP/1.1\r\n\r\n")
        prompt_took = time.monotonic() - begun
        dribbler.join(deadline + 10)
        check(turned.get("answer", b"").startswith(b"HTTP/1.1 503") and turned["took"] < reports.BUSY_WAIT + 0.7,
              f"a fifth that dribbles its head is told 503 within BUSY_WAIT ({reports.BUSY_WAIT} s), not the "
              f"request's {deadline:.0f} s: {turned.get('took')} {turned.get('answer', b'')[:40]!r}")
        check(prompt.startswith(b"HTTP/1.1 200") and prompt_took < reports.BUSY_WAIT + 0.7,
              f"and a prompt request, once a slot frees, is taken without waiting out the dribbler: "
              f"{prompt_took:.2f}s {prompt[:40]!r}")
        for holder in holders:
            holder.close()
        listener.close()
        relay.close()
        echo.server.close()
    server.shutdown()
    server.server_close()


def test_a_host_tenant_of_the_slug_stands_the_vms_reports_down() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        directory, status_dir, creds, registry = linked_vm(Path(tmp))
        FakeProcess.made = []
        killed: list = []  # a fake's pid is no process: its group is never signalled for real
        with Patched(supervisor.subprocess, Popen=FakeProcess), Patched(reports, CREDENTIAL_ROOT=creds), \
                Patched(team_launcher, switchyard_registry_dir=lambda: registry), \
                Patched(supervisor.os, killpg=lambda pid, sig: killed.append((pid, sig))):
            sup = supervisor.Supervisor(directory, status_dir)
            sup.guest_ready = True
            sup.tend_reports(100.0)
            links = [p for p in FakeProcess.made if "sudo" in p.argv[-1]]
            tunnels = [p for p in FakeProcess.made if "-R" in p.argv]
            check(sup.relay.server is not None and len(links) == 1 and len(tunnels) == 1,
                  "a VM with its parent and credential: the relay, its link and its -R ssh")
            links[0].code = 1  # the first link failed, and said so; the second is still running when the tenant appears
            sup.tend_reports(101.0)
            sup.tend_reports(162.0)
            links = [p for p in FakeProcess.made if "sudo" in p.argv[-1]]
            check(len(links) == 2 and sup.record["reports"]["link"]["ok"] is False and sup.link is not None,
                  f"a failed link said, and a second one running: {sup.record['reports']}")
            record = {"schema": tenant_placement.REGISTRY_SCHEMA, "project": "vmp"}
            (registry / "vmp.json").write_text(json.dumps(record))  # a host tenant of the slug, created later
            sup.tend_reports(165.0)
            check(sup.relay.server is not None, "asked again only every few seconds")
            sup.tend_reports(168.0)
            relay_state = sup.record["reports"]["relay"]
            check(sup.relay.server is None and not (directory / reports.SOCKET_NAME).exists()
                  and killed == [(links[1].pid, supervisor.signal.SIGKILL)] and sup.link is None,
                  f"the relay closed and the link ended, its whole group: {killed}")
            check(tunnels[0].code == -15 and "reports" not in sup.tunnels and "tunnel" not in sup.record["reports"],
                  f"its -R ssh ended: {tunnels[0].code}, {sup.record['reports']}")
            check(relay_state["state"] == "yielded" and "vmp is a tenant on this host" in relay_state["error"]
                  and "it is the same credential that tenant holds" in relay_state["error"]
                  and "No step revokes this VM's copy alone" in relay_state["error"]
                  and "rotating par's binding key revokes every child's credential" in relay_state["error"]
                  and "rm " not in relay_state["error"] and "Revoke it" not in relay_state["error"]
                  and "link" not in sup.record["reports"],
                  f"said as it is: the same credential, kept from crossing by this stand-down, and no file "
                  f"removal offered as a revoke; the last link's state dropped beside it: {relay_state}")
            made = len(FakeProcess.made)
            for now in (240.0, 300.0, 400.0):
                sup.tend_reports(now)
            check(len(FakeProcess.made) == made and sup.relay.server is None,
                  f"nothing crosses while it runs here: no link, no ssh: {[p.argv[-1] for p in FakeProcess.made[made:]]}")
            (registry / "vmp.json").write_text(json.dumps(
                {**record, tenant_placement.PLACEMENT_KEY: {"state": tenant_placement.ARCHIVED, "moved_to": "vm"}}))
            sup.tend_reports(406.0)
            check(sup.relay.server is not None and sup.record["reports"]["relay"] == {"state": "up"}
                  and len([p for p in FakeProcess.made if "sudo" in p.argv[-1]]) == 3
                  and len([p for p in FakeProcess.made if "-R" in p.argv]) == 2,
                  f"once the host's copy is archived (moved into the VM), the reports resume: {sup.record['reports']}")
            sup.stop_forward()

# --- the runner --------------------------------------------------------------------------------------------------


def test_the_runner_records_a_parent_from_roots_unit() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        root = Path(tmp)
        directory = root / "vms" / "vmp"
        directory.mkdir(parents=True)
        info = {k: v for k, v in INFO.items() if k != "report_parent"}
        (directory / "vm.json").write_text(json.dumps(info))
        registry = root / "registry"
        registry.mkdir()
        (registry / "par.json").write_text(json.dumps({"schema": ra.REGISTRY_SCHEMA, "slug": "par",
                                                       "name": "Parent board"}))
        out = io.StringIO()
        with Patched(runner_identity, unit_board_address=lambda project: (23326, "PAR")), \
                Patched(runner_ancestry, DEFAULT_REGISTRY_DIR=registry), redirect_stdout(out):
            os.environ.pop(ra.REGISTRY_DIR_ENV, None)
            project_vm.set_report_parent(root, "vmp", "par")
        held = json.loads((directory / "vm.json").read_text())["report_parent"]
        check(held == PARENT, f"port and prefix from root's unit, the name from root's record: {held}")
        check("from its next start" in out.getvalue() and "--report-credential" in out.getvalue(),
              f"says when, and that the User's credential is still to come: {out.getvalue()}")
        for parent, address, said in (("vmp", (1, "X"), "another project's slug"),
                                      ("par", (21527, "PAR"), "already uses"),
                                      ("par", (23326, "par"), "usable ticket prefix")):
            with Patched(runner_identity, unit_board_address=lambda project, a=address: a), \
                    redirect_stdout(io.StringIO()):
                try:
                    project_vm.set_report_parent(root, "vmp", parent)
                    check(False, f"{parent} {address} must be refused")
                except SystemExit as why:
                    check(said in str(why), f"{parent} {address}: {why}")

        def nowhere(project):
            raise runner_identity.BoardIdentityError("no unit")

        with Patched(runner_identity, unit_board_address=nowhere):
            try:
                project_vm.set_report_parent(root, "vmp", "gone")
                check(False, "a parent with no board here")
            except SystemExit as why:
                check("has no board on this host" in str(why), why)
        with redirect_stdout(io.StringIO()):
            project_vm.set_report_parent(root, "vmp", None)
        check("report_parent" not in json.loads((directory / "vm.json").read_text()), "--none removes it")
        try:
            project_vm.main(["--state-dir", tmp, "report-parent", "vmp"])
            check(False, "neither a parent nor --none")
        except SystemExit as why:
            check("report-parent SLUG PARENT, or report-parent SLUG --none" in str(why), why)


# --- root's mint -------------------------------------------------------------------------------------------------


def believed_vm_record(tmp: Path, slug: str) -> tuple:
    status_dir = tmp / "var" / "lib" / "switchyard-vm-status"
    status_dir.mkdir(parents=True)
    for path in (tmp, tmp / "var", tmp / "var" / "lib", status_dir):
        path.chmod(0o755)
    record = status_dir / f"{slug}.json"
    record.write_text(json.dumps({"schema": board_identity.VM_STATUS_SCHEMA, "slug": slug}))
    record.chmod(0o644)
    return Patched(board_identity, VM_STATUS_DIR=status_dir, TRUSTED_OWNER_UID=os.getuid(), ANCHOR=tmp)


def test_root_mints_a_credential_bound_to_the_vms_slug_alone() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp_name:
        tmp = Path(tmp_name)
        registry, creds = tmp / "registry", tmp / "creds"
        registry.mkdir()
        creds.mkdir()
        me = pwd.getpwuid(os.getuid())
        with believed_vm_record(tmp, "vmp"), Patched(mint, ROOT_UID=os.getuid(), ROOT_GID=os.getgid(),
                                                     parent_secrets=lambda parent, directory: ("secret", "k" * 43)):
            out = io.StringIO()
            with redirect_stdout(out):
                path = mint.mint("vmp", "par", ME, root=creds, registry_dir=registry, euid=os.getuid)
            check(path == creds / "vmp" / "par.env" and "readable by" in out.getvalue(), out.getvalue())
            token = path.read_text().strip().partition("=")[2]
            check(credential_project("secret", "k" * 43, token) == "vmp", "bound to vmp, by the parent's binding key")
            info, parent = os.stat(path), os.stat(path.parent)
            check(stat.S_IMODE(info.st_mode) == 0o640 and info.st_gid == me.pw_gid
                  and stat.S_IMODE(parent.st_mode) == 0o750, "root's, readable by the VM account's group alone")
            check(not [p for p in path.parent.iterdir() if p.name.startswith(".")], "no partial file left")
            for args, said in ((("vmp", "par", ME), "run it as root"),):
                try:
                    mint.mint(*args, root=creds, registry_dir=registry, euid=lambda: 12345)
                    check(False, said)
                except mint.MintRefusal as why:
                    check(said in str(why), why)
            (registry / "vmp.json").write_text("{}")
            for slug, parent, account, said in (("vmp", "par", ME, "is a tenant on this host"),
                                                ("other", "par", ME, "has no project VM"),
                                                ("vmp", "vmp", ME, "its own report parent"),
                                                ("Bad", "par", ME, "project slug"),
                                                ("vmp", "par", "no-such-account-x", "does not exist")):
                try:
                    mint.mint(slug, parent, account, root=creds, registry_dir=registry, euid=os.getuid)
                    check(False, f"{slug} {parent} {account}: {said}")
                except mint.MintRefusal as why:
                    check(said in str(why), f"{slug} {parent}: {why}")
            (registry / "vmp.json").unlink()
            try:
                mint.mint("vmp", "par", "root", root=creds, registry_dir=registry, euid=os.getuid)
                check(False, "another account's VM")
            except Exception as why:  # noqa: BLE001 - anything but the refusal is the check failing
                check(isinstance(why, mint.MintRefusal) and "is not root's" in str(why), f"another account's VM: {why!r}")


def test_the_parent_must_be_a_declared_board_with_its_own_binding_key() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp_name:
        tmp = Path(tmp_name)
        env = tmp / "ticket-board.env"
        entry = SimpleNamespace(slug="par", config_path=tmp / "par.json")
        cases = [({"entries": []}, "not a project registered"),
                 ({"declared": False}, "not declared a report receiver"),
                 ({"owner": (None, "no record")}, "whose project par is"),
                 ({"env": "TICKET_BOARD_TENANT_REPORT_TOKEN=secret\n"}, "no binding key of its own"),
                 ({"env": "TICKET_BOARD_TENANT_REPORT_TOKEN=secret\nTICKET_BOARD_REPORT_BINDING_KEY=secret\n"},
                  "no binding key of its own"),
                 ({"board": ("other", env, ME, "")}, "is other")]
        from scripts import owner_writes

        for change, said in [*cases, ({}, "")]:
            setup = {"entries": [entry], "declared": True, "owner": (ME, ""), "board": ("par", env, ME, ""),
                     "env": "TICKET_BOARD_TENANT_REPORT_TOKEN=secret\nTICKET_BOARD_REPORT_BINDING_KEY=" + "k" * 43
                            + "\n", **change}
            env.write_text(setup["env"])
            with Patched(team_launcher, _registry_project_entries=lambda directory: setup["entries"],
                         root_recorded_owner=lambda slug, path, strict=False: setup["owner"]), \
                    Patched(upstream_report_sinks, is_declared=lambda record: setup["declared"],
                            _registry_record=lambda slug, directory: {}), \
                    Patched(owner_writes, read_owner_json=lambda owner, path: {"board_url": "http://127.0.0.1:1"}), \
                    Patched(upstream_report, upstream_report_board_owner=lambda url, registry_dir=None: setup["board"]):
                try:
                    got = mint.parent_secrets("par", tmp)
                    check(not said and got == ("secret", "k" * 43), f"the secret and key: {got}")
                except mint.MintRefusal as why:
                    check(said and said in str(why), f"{change}: {why}")


# --- the guest's link --------------------------------------------------------------------------------------------


def test_the_guest_link_connects_the_tenant_in_its_own_vm_only() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp_name:
        tmp = Path(tmp_name)
        registry, home = tmp / "registry", tmp / "home"
        registry.mkdir()
        home.mkdir()
        record = registry / "vmp.json"
        earlier = {"from": "", "to": "", "at": "2026-11-01T00:00:00Z", "by": "root", "reason": "made"}
        record.write_text(json.dumps({"schema": ra.REGISTRY_SCHEMA, "slug": "vmp", "name": "VMP",
                                      "report_parent_history": [earlier]}))
        config = SimpleNamespace(project="vmp", run_as_user=ME, upstream_report_url="", upstream_report_token_file="")
        recorded = []

        def record_link(cfg, *, config_path, upstream_report_url, home_for_user, print_func):
            recorded.append(upstream_report_url)
            if cfg.upstream_report_url == upstream_report_url:
                return cfg, []
            return SimpleNamespace(**{**vars(cfg), "upstream_report_url": upstream_report_url}), []

        args = ["vmp", "par", "http://127.0.0.1:23326", "PAR", "Parent board"]
        seams = dict(registry_dir=registry, placed=lambda slug: slug == "vmp", euid=lambda: 0,
                     home_for_user=lambda user: home, print_func=lambda _s: None)
        with Patched(team_launcher, _registry_project_entries=lambda d: [SimpleNamespace(slug="vmp",
                                                                                         config_path=tmp / "c.json")],
                     root_recorded_owner=lambda slug, path: (ME, ""), load_project_config=lambda slug, path: config,
                     record_upstream_report_link=record_link):
            changed = vm_report_link.link(args, io.StringIO(TOKEN + "\n"), **seams)
            check(changed == ["link", "credential", "parent"] and recorded == ["http://127.0.0.1:23326"], changed)
            credential = home / ".config" / "vmp" / "upstream-report.env"
            check(credential.read_text() == f"TICKET_BOARD_TENANT_REPORT_TOKEN={TOKEN}\n"
                  and stat.S_IMODE(credential.stat().st_mode) == 0o600, "the credential, 0600, the owner's")
            held = json.loads(record.read_text())
            check({k: held["report_parent"].get(k) for k in ("project", "url", "ticket_prefix", "name", "placement")}
                  == {"project": "par", "url": "http://127.0.0.1:23326", "ticket_prefix": "PAR",
                      "name": "Parent board", "placement": "host"}
                  and held["report_parent_history"][0] == earlier and len(held["report_parent_history"]) == 2
                  and held["report_parent_history"][1]["to"] == "par"
                  and held["report_credentials"]["par"]["via"] == "vm-host"
                  and held["name"] == "VMP", f"declared on the host, with its history, the record's other keys kept: "
                                             f"{held}")
            links, problem = ra.chain("vmp", registry)
            check(problem == "" and [(link.project, link.source, link.url) for link in links]
                  == [("par", "host", "http://127.0.0.1:23326")], f"the chain the listener walks: {links} {problem}")
            config.upstream_report_url = "http://127.0.0.1:23326"
            again = vm_report_link.link(args, io.StringIO(TOKEN), **seams)
            check(again == [] and len(json.loads(record.read_text())["report_parent_history"]) == 2,
                  f"the same again changes nothing: {again}")
            for argv, token, change, said in (
                    (args, TOKEN, {"placed": lambda slug: False}, "not vmp's own VM"),
                    (args, TOKEN, {"euid": lambda: 1000}, "as root"),
                    (args, bound_token("k" * 43, "other"), {}, "not bound to vmp"),
                    (args, "shared-secret-token", {}, "not bound to vmp"),
                    (["vmp", "par", "http://10.0.2.2:23326", "PAR", "x"], TOKEN, {}, "http://127.0.0.1:<port>"),
                    (["vmp", "vmp", "http://127.0.0.1:1", "PAR", "x"], TOKEN, {}, "two project slugs"),
                    (["vmp", "par", "http://127.0.0.1:1", "par", "x"], TOKEN, {}, "not a ticket prefix"),
                    (["vmp", "par", "http://127.0.0.1:1", "PAR", "a\x1bb"], TOKEN, {}, "printable"),
                    (args[:4], TOKEN, {}, "usage")):
                try:
                    vm_report_link.link(argv, io.StringIO(token), **{**seams, **change})
                    check(False, said)
                except vm_report_link.LinkRefusal as why:
                    check(said in str(why), f"{said}: {why}")


# --- the guest's own upgrade, and the chain ----------------------------------------------------------------------


def test_a_host_placed_parent_is_a_whole_chain_and_nobody_in_the_vm_mints_for_it() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp_name:
        registry = Path(tmp_name)
        url = "http://127.0.0.1:23326"

        def record(parent):
            (registry / "vmp.json").write_text(json.dumps({"schema": ra.REGISTRY_SCHEMA, "slug": "vmp",
                                                           "report_parent": parent}))

        record({"project": "par", "url": url, "ticket_prefix": "PAR", "placement": "host", "name": "Parent"})
        links, problem = ra.chain("vmp", registry)
        check(problem == "" and links == [ra.Link("par", "Parent", url, "PAR", ra.HOST_PLACEMENT)],
              f"one link, and the chain ends there: {links} {problem}")
        record({"project": "par", "url": url, "ticket_prefix": "PAR"})
        check("not registered on this host" in ra.chain("vmp", registry)[1], "without the placement, as before")
        record({"project": "par", "url": "", "placement": "host"})
        check("names no board URL" in ra.chain("vmp", registry)[1], "a host parent with no URL")
        record({"project": "par", "url": url, "ticket_prefix": "PAR", "placement": "host", "name": "Parent"})
        config = SimpleNamespace(project="vmp", run_as_user=ME, upstream_report_url=url,
                                 upstream_report_token_file=str(registry / "upstream-report.env"))
        said = []

        def never(*a, **k):
            raise AssertionError("FAILED CHECK: nothing in the VM looks up a host parent's board to mint for it")

        with Patched(upstream_report, upstream_report_board_owner=never):
            problems = upstream_report.refresh_upstream_report_credential(config, registry_dir=registry,
                                                                          print_func=said.append)
            check(problems == [] and "across its VM" in said[-1], f"a guest upgrade's refresh leaves it: {said}")
            problems = report_parent.issue_credentials(config, ra.chain("vmp", registry)[0], registry_dir=registry,
                                                       print_func=said.append)
            check(problems == [] and "runner's to deliver" in said[-1] and not (registry / "report-credentials").exists(),
                  f"and its ancestor credentials too: {said}")
        moved = SimpleNamespace(**{**vars(config), "upstream_report_url": "http://127.0.0.1:9"})
        check(not upstream_report._host_placed_parent(moved, registry), "only for the URL root declared")


def test_a_close_from_across_the_vm_is_told_at_once() -> None:
    from datetime import datetime, timezone

    from scripts.ticket_board import report_closure

    calls = []

    class Conn:
        def execute(self, sql, params):
            calls.append(params)
            return SimpleNamespace(fetchone=lambda: {"outcome": "told" if params[-1] else "recorded"})

    now = datetime.now(timezone.utc)
    report = {"id": "PAR-7", "title": "t", "state": "done", "commit_hash": "c" * 40, "reopens": 0,
              "closed_at": now.isoformat(), "updated": now.isoformat(), "release_contains": False,
              "installed_contains": False}
    told = {}
    for across in (False, True):
        calls.clear()
        counts = report_closure.record(Conn(), reporter="vmp", upstream="par", url="http://127.0.0.1:23326",
                                       answer={"reports": [report]}, build="b" * 40, now=now, across_vm=across)
        told[across] = (calls[-1][-1], counts["told"], counts["recorded"])
    check(told == {False: (False, 0, 1), True: (True, 1, 0)},
          f"on the host a release notice will name it; across a VM none can, so it is told now: {told}")
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp_name:
        tmp = Path(tmp_name)
        (tmp / "vmp.json").write_text(json.dumps({"schema": ra.REGISTRY_SCHEMA, "slug": "vmp", "report_parent": {
            "project": "par", "url": "http://127.0.0.1:23326", "ticket_prefix": "PAR", "placement": "host"}}))
        (tmp / "cred.env").write_text(f"TICKET_BOARD_TENANT_REPORT_TOKEN={TOKEN}\n")
        seen = []
        listener = SimpleNamespace(report_closures=True, project="vmp", logger=SimpleNamespace(
            info=lambda *a: None, warning=lambda *a: None, exception=lambda *a: None))
        listener._report_closure_build, listener._report_closure_installed = "b" * 40, "a" * 40
        with Patched(report_closure, record=lambda conn, **kw: seen.append(kw) or {"told": 0, "recorded": 0}):
            report_closure.run(listener, None, environ={ra.REGISTRY_DIR_ENV: str(tmp),
                                                       "TICKET_BOARD_TENANT_REPORT_TOKEN_FILE": str(tmp / "cred.env")},
                               fetch=lambda url, token, build, installed: {"reports": []})
        check([(kw["upstream"], kw["url"], kw["across_vm"]) for kw in seen] == [("par", "http://127.0.0.1:23326", True)],
              f"the listener's pass asks the host parent through its chain, and knows it is across the VM: {seen}")


# --- the host setup ----------------------------------------------------------------------------------------------


def test_the_host_setups_report_credentials() -> None:
    script = SCRIPTS / "switchyard-project-vm-host-setup"
    for words, said in ((["--report-credential", "vmp"], "SLUG:PARENT, two project slugs"),
                        (["--report-credential", "Vmp:par"], "SLUG:PARENT, two project slugs"),
                        (["--report-credential", "vmp:par:x"], "SLUG:PARENT, two project slugs"),
                        (["--report-credential"], "needs SLUG:PARENT")):
        done = subprocess.run(["/bin/bash", str(script), *words], capture_output=True, text=True,
                              env={"PATH": "/usr/bin:/bin"})
        check(done.returncode == 1 and said in done.stderr, f"{words}: {done.stderr}")
    text = script.read_text()
    check('python3 -I -B "$MINT" "${pair%%:*}" "${pair#*:}" "$ACCOUNT"' in text
          and "MINT=/opt/switchyard/current/scripts/project_vm_report_credential.py" in text
          and "CREDENTIAL_DIR=/etc/switchyard/vm-report-credentials" in text
          and 'then rm -rv -- "$CREDENTIAL_DIR"; fi' in text,
          "each credential minted by root's own script, as the VM account's; --undo removes them")
    check(str(mint.CREDENTIAL_ROOT) == str(reports.CREDENTIAL_ROOT) == "/etc/switchyard/vm-report-credentials",
          "the mint writes where the supervisor reads")


def main() -> int:
    for name, case in sorted(globals().items()):
        if name.startswith("test_") and callable(case):
            case()
    print(f"project_vm_reports_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(fixture_processes.owned_main(main))  # SYRD-1270: nothing it starts outlives it
