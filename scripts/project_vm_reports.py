"""Reports from a project VM's tenant to its report parent's board on the host, and close notices back (SYRD-909).

A tenant reports to its parent over plain HTTP, and the parent believes the report token alone: a credential bound to
the reporting project (`ticket_board.report_follow_up.bound_token`, SYRD-677). From a VM there is no way there, on
purpose: the guest's network (passt) has no host loopback (SYRD-905, decision 6). And a plain forward of the parent's
port would give the guest more than reports: a loopback request to a board is the User's, and its
`/api/client-config` hands out the board's write token (`ui_delegation.page_write_token`).

So the VM's supervisor carries reports and nothing else:

- **The relay** (`Relay`): a unix socket in the VM's directory, the VM account's alone. The guest reaches it through one
  ssh, `-R 127.0.0.1:<parent port>:<the socket>`, so inside the VM the parent's board is at the same URL as on the
  host. Each connection carries one request -- at most MAX_CONNECTIONS at once, one more refused at once, and each
  request's head and body within REQUEST_DEADLINE together (SYRD-922) -- and only these pass (`checked_request`):
    GET  /api/client-config                       the board's public identity (a preview names its destination)
    POST /api/tickets/actions/file_report         a report, as JSON
    POST /api/tickets/actions/report_follow_up    a follow-up on one of this project's reports
    GET  /api/report-status[?release=&installed=&noticed=]   this project's closed reports (the listener's poll)
    GET  /api/tickets/<PREFIX>-<N>                one of this project's own reports, which a follow-up's preview reads:
                                                  answered only when the ticket's origin_project is this VM's project
  Anything else is refused by the relay, and the board never sees it. What goes on is built here, not copied: the
  method, the path, a query rebuilt from checked values, the report token, the body's type and length, and a Host
  that names no loopback (`<slug>.vm-report-relay.invalid`), so the board takes the request as proxied and gives no
  write token. What comes back is the status, its type and its body; a `write_token` in a client-config answer is
  dropped as well, and no other header (a session cookie included) is passed. A ticket read comes back only for a
  report this VM's project filed: the board serves any ticket to anyone, and the relay does not.
- **The credential** is minted on the host by root, the User's one step (`project_vm_report_credential.py`, through
  the host setup's `--report-credential SLUG:PARENT`), into `/etc/switchyard/vm-report-credentials/SLUG/PARENT.env`,
  readable by the VM account. Root never reads anything of the guest's, and the guest never reads the host.
- **The guest's side** (`scripts/vm_report_link.py`, run there as root through the admin account once per start):
  the tenant's link and credential, and its report parent declared on the host (`report_ancestry.HOST_PLACEMENT`).
"""

from __future__ import annotations

import http.client
import json
import os
import re
import socket
import threading
import time
import urllib.parse
from pathlib import Path

CREDENTIAL_ROOT = Path("/etc/switchyard/vm-report-credentials")
TOKEN_KEY = "TICKET_BOARD_TENANT_REPORT_TOKEN"
REPORT_TOKEN_HEADER = "X-Ticket-Board-Report-Token"
SOCKET_NAME = "reports.sock"
#: The guest's half, in its own release: run there as root through the admin account.
LINK_SCRIPT = "/opt/switchyard/current/scripts/vm_report_link.py"
HEAD_LIMIT = 16 << 10
BODY_LIMIT = 64 << 10
RESPONSE_LIMIT = 4 << 20
#: A request's head and body arrive within this, together: not per recv, so a sender dribbling a byte at a time
#: cannot hold a connection (SYRD-922). The answer goes back within it too.
REQUEST_DEADLINE = 30.0
#: Connections carried at once. Reports are rare; one more is refused at once (503), never queued, so neither a
#: thread nor a socket is held for it, and the supervisor that also carries the board's lanes is not starved.
MAX_CONNECTIONS = 4
#: How long a connection beyond them is read before it is turned away.
BUSY_WAIT = 0.5
UPSTREAM_TIMEOUT = 60.0
POSTS = frozenset({"/api/tickets/actions/file_report", "/api/tickets/actions/report_follow_up"})
STATUS_PATH = "/api/report-status"
CONFIG_PATH = "/api/client-config"
TICKET_PATH = re.compile(r"/api/tickets/[A-Z][A-Z0-9]{0,15}-[1-9][0-9]{0,9}")
STATUS_QUERY = ("release", "installed", "noticed")
COMMIT = re.compile(r"[0-9a-f]{40}")
#: A bound credential is `syrdr1.<project>.<hex>`; a board's shared token is url-safe base64. Nothing else is a token.
TOKEN = re.compile(r"[A-Za-z0-9._~+/=-]{16,256}")
PROJECT = re.compile(r"[a-z0-9][a-z0-9_]{0,39}")
TICKET_PREFIX = re.compile(r"[A-Z][A-Z0-9]{0,15}")


class RelayRefusal(Exception):
    """Why a request does not cross to the host's board."""


def credential_file(slug: str, parent: str, root: Path | None = None) -> Path:
    return (root or CREDENTIAL_ROOT) / slug / f"{parent}.env"


def read_credential(path: Path) -> str:
    """The report token in a credential file root minted for this VM, or RelayRefusal saying why there is none."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise RelayRefusal(f"no credential at {path}: the User mints it once, on the host (the host setup's "
                           "--report-credential SLUG:PARENT)") from None
    except OSError as error:
        raise RelayRefusal(f"{path} cannot be read: {error.strerror or error}") from None
    for line in text.splitlines():
        name, separator, value = line.strip().partition("=")
        if separator and name.strip() == TOKEN_KEY and TOKEN.fullmatch(value.strip()):
            return value.strip()
    raise RelayRefusal(f"{path} holds no report token")


def parent_of(info: dict) -> dict:
    """The VM's report parent as `report-parent` recorded it, checked; {} for none."""
    held = info.get("report_parent")
    if not isinstance(held, dict) or not held:
        return {}
    project, port, prefix = held.get("project"), held.get("port"), held.get("ticket_prefix")
    if not (isinstance(project, str) and PROJECT.fullmatch(project) and type(port) is int and 0 < port < 65536
            and isinstance(prefix, str) and TICKET_PREFIX.fullmatch(prefix) and project != info.get("slug")
            and port not in (info.get("board_port"), info.get("ssh_port"))):
        return {}
    name = held.get("name")
    return {"project": project, "port": port, "ticket_prefix": prefix,
            "name": name if isinstance(name, str) and name.isprintable() and 0 < len(name) <= 80 else project}


def relay_host(slug: str) -> str:
    """The Host every relayed request carries: not a loopback name, so the board treats it as proxied."""
    return f"{slug}.vm-report-relay.invalid"


def _status_query(query: str) -> str:
    if not query:
        return ""
    try:
        pairs = urllib.parse.parse_qsl(query, keep_blank_values=False, strict_parsing=True)
    except ValueError:
        raise RelayRefusal("report-status takes only release, installed and noticed") from None
    names = [name for name, _value in pairs]
    if len(set(names)) != len(names) or not set(names) <= set(STATUS_QUERY) \
            or not all(COMMIT.fullmatch(value) for _name, value in pairs):
        raise RelayRefusal("report-status takes only release, installed and noticed, each a full commit hash, once")
    return "?" + urllib.parse.urlencode(sorted(pairs, key=lambda pair: STATUS_QUERY.index(pair[0])))


def checked_request(head: bytes) -> dict:
    """The one request this relay carries, rebuilt from what it checked, or RelayRefusal."""
    try:
        text = head.decode("ascii")
    except UnicodeDecodeError:
        raise RelayRefusal("a request head is ASCII") from None
    request_line, *lines = text.split("\r\n")
    parts = request_line.split(" ")
    if len(parts) != 3 or parts[2] not in ("HTTP/1.0", "HTTP/1.1"):
        raise RelayRefusal("not an HTTP/1 request line")
    method, target, _version = parts
    headers: dict[str, str] = {}
    for line in lines:
        if not line:
            continue
        name, separator, value = line.partition(":")
        name = name.strip().lower()
        if not separator or not name or name in headers:
            raise RelayRefusal("a header is malformed or repeated")
        headers[name] = value.strip()
    if "transfer-encoding" in headers:
        raise RelayRefusal("a body is sent with its Content-Length")
    try:
        length = int(headers.get("content-length", "0"))
    except ValueError:
        raise RelayRefusal("Content-Length is not a number") from None
    if not target.startswith("/") or target.startswith("//"):
        raise RelayRefusal("the target is a path")
    path, _, query = target.partition("?")
    if "#" in target or "%" in path:
        raise RelayRefusal("the target is a plain path")
    token = headers.get(REPORT_TOKEN_HEADER.lower(), "")
    if token and not TOKEN.fullmatch(token):
        raise RelayRefusal("the report token is not one")
    if method == "GET" and path == CONFIG_PATH and not query:
        rebuilt = CONFIG_PATH
    elif method == "GET" and path == STATUS_PATH:
        rebuilt = STATUS_PATH + _status_query(query)
    elif method == "GET" and TICKET_PATH.fullmatch(path) and not query:
        rebuilt = path
    elif method == "POST" and path in POSTS and not query:
        if not headers.get("content-type", "").split(";")[0].strip().lower() == "application/json":
            raise RelayRefusal(f"{path} takes JSON")
        if not 0 < length <= BODY_LIMIT:
            raise RelayRefusal(f"a report is 1 to {BODY_LIMIT} bytes")
        return {"method": method, "target": path, "token": token, "length": length}
    else:
        raise RelayRefusal(f"{method} {path} is not a report: only a report, its follow-up, one of this project's "
                           "reports, the board's public identity and this project's closed reports cross to the host")
    if length:
        raise RelayRefusal(f"GET {path} takes no body")
    return {"method": method, "target": rebuilt, "token": token, "length": 0}


def outbound(request: dict, body: bytes, slug: str) -> bytes:
    """The request the host's board sees: built from the checked one, nothing copied."""
    lines = [f"{request['method']} {request['target']} HTTP/1.1", f"Host: {relay_host(slug)}", "Connection: close",
             "Accept: application/json"]
    if request["token"]:
        lines.append(f"{REPORT_TOKEN_HEADER}: {request['token']}")
    if request["method"] == "POST":
        lines += ["Content-Type: application/json", f"Content-Length: {len(body)}"]
    return ("\r\n".join(lines) + "\r\n\r\n").encode("ascii") + body


def answer(status: int, reason: str, content_type: str, body: bytes, target: str, slug: str) -> bytes:
    """What goes back to the guest: the status, its type and its body. A client-config answer loses any token; a
    ticket comes back only when it is a report `slug` filed."""
    if TICKET_PATH.fullmatch(target) and status == 200:
        try:
            document = json.loads(body)
        except ValueError:
            document = None
        if not isinstance(document, dict) or document.get("origin_project") != slug:
            return refusal(403, f"switchyard-project-vm: {target.rsplit('/', 1)[1]} is not one of {slug}'s reports")
    if target == CONFIG_PATH and status == 200:
        try:
            document = json.loads(body)
        except ValueError:
            document = None
        if isinstance(document, dict):
            body = json.dumps({k: v for k, v in document.items() if "token" not in k.lower()}).encode()
        else:
            status, reason, content_type, body = 502, "Bad Gateway", "text/plain", b"the board's identity is not JSON"
    content_type = content_type if re.fullmatch(r"[A-Za-z0-9!#$&^_.+/;= -]{1,100}", content_type or "") \
        else "application/octet-stream"
    reason = reason if re.fullmatch(r"[A-Za-z ]{0,40}", reason or "") else ""
    head = (f"HTTP/1.1 {status} {reason}\r\nContent-Type: {content_type}\r\nContent-Length: {len(body)}\r\n"
            "Connection: close\r\n\r\n")
    return head.encode("ascii") + body


def refusal(status: int, text: str) -> bytes:
    body = (text + "\n").encode("utf-8", "replace")
    reason = {403: "Forbidden", 502: "Bad Gateway", 400: "Bad Request", 503: "Service Unavailable"}.get(status, "")
    return (f"HTTP/1.1 {status} {reason}\r\nContent-Type: text/plain; charset=utf-8\r\nContent-Length: {len(body)}\r\n"
            "Connection: close\r\n\r\n").encode("ascii") + body


def _recv(connection: socket.socket, size: int, deadline: float) -> bytes:
    """One recv, given only the time left before the request's deadline."""
    left = deadline - time.monotonic()
    if left <= 0:
        raise RelayRefusal(f"the request took longer than {REQUEST_DEADLINE:.0f} s")
    connection.settimeout(left)
    try:
        return connection.recv(size)
    except TimeoutError:
        raise RelayRefusal(f"the request took longer than {REQUEST_DEADLINE:.0f} s") from None


def _read_head(connection: socket.socket, deadline: float) -> tuple[bytes, bytes]:
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = _recv(connection, 4096, deadline)
        if not chunk:
            raise RelayRefusal("the request ended before its head did")
        data += chunk
        if len(data) > HEAD_LIMIT:
            raise RelayRefusal(f"a request head is at most {HEAD_LIMIT} bytes")
    head, _, rest = data.partition(b"\r\n\r\n")
    return head, rest


def _read_body(connection: socket.socket, rest: bytes, length: int, deadline: float) -> bytes:
    body = rest
    while len(body) < length:
        chunk = _recv(connection, min(65536, length - len(body)), deadline)
        if not chunk:
            raise RelayRefusal("the body ended before its Content-Length")
        body += chunk
    return body[:length]


def forward(port: int, request: dict, body: bytes, slug: str) -> bytes:
    """Send the checked request to the parent's board on the host's 127.0.0.1, and build the answer."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=UPSTREAM_TIMEOUT)
    try:
        conn.connect()
        conn.sock.sendall(outbound(request, body, slug))
        response = http.client.HTTPResponse(conn.sock, method=request["method"])
        response.begin()
        payload = response.read(RESPONSE_LIMIT + 1)
        if len(payload) > RESPONSE_LIMIT:
            return refusal(502, f"the host's board answered more than {RESPONSE_LIMIT} bytes")
        return answer(response.status, response.reason, response.getheader("Content-Type", ""), payload,
                      request["target"].partition("?")[0], slug)
    except (OSError, http.client.HTTPException) as error:
        return refusal(502, f"the host's board did not answer: {error}")
    finally:
        conn.close()


class Relay:
    """The VM's reports to its parent's board on the host: one checked request per connection."""

    def __init__(self, directory: Path, info: dict, parent: dict) -> None:
        self.directory, self.slug, self.port = directory, info["slug"], parent["port"]
        self.server: socket.socket | None = None
        self.counts = {"passed": 0, "refused": 0, "busy": 0}
        self.slots = threading.BoundedSemaphore(MAX_CONNECTIONS)

    @property
    def path(self) -> Path:
        return self.directory / SOCKET_NAME

    def bind(self) -> str:
        """Listen, the VM account's alone. Returns why it cannot, or ''."""
        self.path.unlink(missing_ok=True)
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old = os.umask(0o177)
        try:
            server.bind(str(self.path))
            server.listen(16)
        except OSError as error:
            server.close()
            return f"cannot listen on {self.path}: {error.strerror or error}"
        finally:
            os.umask(old)
        self.server = server
        threading.Thread(target=self._accept, daemon=True).start()
        return ""

    def close(self) -> None:
        if self.server is not None:
            try:
                self.server.close()
            except OSError:
                pass
            self.server = None
        self.path.unlink(missing_ok=True)

    def _accept(self) -> None:
        while self.server is not None:
            try:
                connection, _ = self.server.accept()
            except OSError:
                return
            if not self.slots.acquire(blocking=False):
                self.counts["busy"] += 1
                _turn_away(connection)
                continue
            threading.Thread(target=self.carry, args=(connection,), daemon=True).start()

    def carry(self, connection: socket.socket) -> None:
        try:
            with connection:
                deadline = time.monotonic() + REQUEST_DEADLINE
                try:
                    head, rest = _read_head(connection, deadline)
                    request = checked_request(head)
                    body = _read_body(connection, rest, request["length"], deadline)
                except RelayRefusal as why:
                    self.counts["refused"] += 1
                    connection.settimeout(REQUEST_DEADLINE)
                    _send(connection, refusal(403, f"switchyard-project-vm: {why}"))
                    return
                except OSError:
                    return
                self.counts["passed"] += 1
                answer = forward(self.port, request, body, self.slug)
                connection.settimeout(REQUEST_DEADLINE)
                _send(connection, answer)
        finally:
            self.slots.release()


def _turn_away(connection: socket.socket) -> None:
    """One connection more than the relay carries: its head read for at most BUSY_WAIT (closing a unix socket with
    unread bytes resets it, and the guest would lose the answer), then 503. Never a thread of its own."""
    with connection:
        try:
            _read_head(connection, time.monotonic() + BUSY_WAIT)
        except (RelayRefusal, OSError):
            pass
        connection.settimeout(BUSY_WAIT)
        _send(connection, refusal(503, f"switchyard-project-vm: the relay is busy ({MAX_CONNECTIONS} requests at "
                                       "once); try again shortly"))


def _send(connection: socket.socket, data: bytes) -> None:
    try:
        connection.sendall(data)
    except OSError:
        pass
