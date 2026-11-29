"""A project VM's board, from the host, as whoever reached it there (SYRD-907).

A board decides who is on the other end of a connection by the kernel's account of it, in its own network namespace
(`ticket_board.ui_user_identity.tcp_peer_uid`): the User's own desktop account may confirm a Director operation, and a
connection root owns may carry the tailnet User's login from Tailscale Serve. Forwarded into a VM through one ssh, every
connection reaches the guest's board owned by the same guest account, and who connected on the host is lost: the
host's browser cannot confirm, and the host's Tailscale Serve is not root to the guest.

So the supervisor listens on the host's `127.0.0.1:<board port>` itself, reads who owns each connection there, as the
board would, and sends it down one of three **lanes**, each its own ssh logged into the guest as a different account:
- a connection root owns (tailscaled's) -> the **root** lane, logged in as the guest's root;
- one owned by an account this VM records as its board UI user (`create --board-ui-user`, `board-ui-user`) ->
  that account's lane, logged in as the guest account of the same name;
- anyone else's -> the **admin** lane, as the guest's admin account, as before.

sshd opens the guest end of a lane's connection as the account it logged in, so the guest's board, unchanged, sees root
for tailscaled, the User for the User's browser, and the admin for everyone else. Inside the VM every role may be root
(decision 6), so these accounts give nobody anything against the guest; what the lanes keep is which host account
reached the port, which no other host account can borrow.

A lane that is not up is never waited for: its connections take the admin lane, which carries less. The page still
loads; a confirmation or a tailnet write is refused until the lane is back. Each lane is restricted in the guest to
opening the board's own port (`restrict,port-forwarding,permitopen=`, and `command=` so no command runs): no shell,
no other forward.
"""

from __future__ import annotations

import os
import pwd
import re
import select
import shlex
import socket
import threading
from pathlib import Path
from typing import Callable

from ticket_board import ui_user_identity

ADMIN, ROOT = "admin", "root"
#: An account a VM may record as its board UI user: a plain login name, never root or the guest's admin.
ACCOUNT = re.compile(r"[a-z_][a-z0-9_-]{0,30}")
RESERVED = frozenset({"root", "switchyard-vm"})
LANE_KEYS_DIR = "/etc/switchyard/vm-lanes"
SSHD_DROP_IN = "/etc/ssh/sshd_config.d/40-switchyard-vm-lanes.conf"
#: An account's uid by name; a module attribute so a test can name accounts its namespace has.
account_uid: Callable[[str], int] = lambda name: pwd.getpwnam(name).pw_uid


class LaneRefusal(ValueError):
    """Why an account cannot be this VM's board UI user."""


def board_ui_users(accounts: list[str]) -> list[dict]:
    """What `create --board-ui-user` and `board-ui-user` record: each account with its uid now."""
    found = []
    for account in dict.fromkeys(accounts):
        if not ACCOUNT.fullmatch(account) or account in RESERVED:
            raise LaneRefusal(f"{account!r} is not an account a VM's board can take as its User (a plain login name, "
                              "never root or switchyard-vm)")
        try:
            uid = account_uid(account)
        except KeyError:
            raise LaneRefusal(f"there is no account {account!r} on this host") from None
        if uid == os.geteuid():
            raise LaneRefusal(f"{account!r} is this VM account itself, whose own reads of the board are nobody's "
                              "confirmation")
        found.append({"account": account, "uid": uid})
    return found


def user_lanes(info: dict) -> dict[int, str]:
    """{host uid: guest account} for each recorded board UI user whose account still has the uid recorded."""
    lanes = {}
    for entry in info.get("board_ui_users", []) or []:
        account, uid = entry.get("account"), entry.get("uid")
        if not isinstance(account, str) or type(uid) is not int or not ACCOUNT.fullmatch(account) or account in RESERVED:
            continue
        try:
            if account_uid(account) != uid:
                continue
        except KeyError:
            continue
        lanes[uid] = account
    return lanes


def lanes(info: dict, guest_admin: str) -> dict[str, str]:
    """{lane: the guest account it logs in as}."""
    return {ADMIN: guest_admin, ROOT: "root", **{f"user-{account}": account for account in user_lanes(info).values()}}


def choose(uid: int | None, info: dict) -> str:
    """The lane for a connection the host's kernel says `uid` owns."""
    if uid == 0:
        return ROOT
    account = user_lanes(info).get(uid) if uid is not None else None
    return f"user-{account}" if account else ADMIN


def socket_path(directory: Path, lane: str) -> Path:
    return directory / f"lane-{lane}.sock"


def lane_tunnel(directory: Path, info: dict, lane: str) -> list[str]:
    """The ssh -L words for one lane: its unix socket, only the VM account's, to the guest board's port."""
    return ["-o", "StreamLocalBindUnlink=yes", "-o", "StreamLocalBindMask=0177",
            "-L", f"{socket_path(directory, lane)}:127.0.0.1:{int(info['board_port'])}"]


def guest_setup_script(info: dict, public_key: str) -> str:
    """Run in the guest as root, at every start: the board UI users' accounts, each lane's key restricted to the
    board's port, and sshd taking them. Idempotent; accounts no longer recorded lose their lane's key."""
    port = int(info["board_port"])
    accounts = sorted(set(user_lanes(info).values()))
    key = " ".join(public_key.split()[:2])
    if not re.fullmatch(r"ssh-ed25519 [A-Za-z0-9+/=]+", key):
        raise LaneRefusal("the VM's public key is not one ssh-ed25519 key")
    # restrict: no pty, agent, X11 or forwarding; port-forwarding and permitopen give back only the board's port;
    # command= runs nothing in place of any command asked for (a lane asks for none: ssh -N).
    options = f'restrict,port-forwarding,permitopen="127.0.0.1:{port}",command="/usr/bin/false"'
    match = ",".join(["root", *accounts])
    lines = ["set -euo pipefail", "umask 022", f"install -d -m 0755 -o root -g root {LANE_KEYS_DIR}"]
    for account in accounts:
        quoted = shlex.quote(account)
        lines.append(f"id -u {quoted} >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/bin/nologin "
                     f"--comment 'the host User, for the board (SYRD-907)' {quoted}")
    for account in ["root", *accounts]:
        lines.append(f"printf '%s\\n' {shlex.quote(f'{options} {key}')} > {LANE_KEYS_DIR}/.{account}.new")
        lines.append(f"chmod 0644 {LANE_KEYS_DIR}/.{account}.new && mv -f {LANE_KEYS_DIR}/.{account}.new "
                     f"{LANE_KEYS_DIR}/{account}")
    keep = " ".join(shlex.quote(a) for a in ["root", *accounts])
    lines += [f"for f in {LANE_KEYS_DIR}/*; do [ -e \"$f\" ] || continue; case \" {keep} \" in "
              f"*\" ${{f##*/}} \"*) ;; *) rm -f \"$f\";; esac; done",
              f"cat > {SSHD_DROP_IN}.new <<'SWITCHYARD_LANES'",
              "# The host's board lanes into this project VM (SYRD-907): root and the host User's account log in only",
              "# with the VM's key, and only to open the board's port (the key's own options say which).",
              f"Match User {match}",
              # The lane's restricted key first: sshd takes the first line naming a key, and a seed may have put the
              # same key in root's own file with options of its own.
              f"    AuthorizedKeysFile {LANE_KEYS_DIR}/%u .ssh/authorized_keys",
              "    PermitRootLogin prohibit-password",
              "    PermitTTY no",
              "    X11Forwarding no",
              "Match all",
              "SWITCHYARD_LANES",
              f"chmod 0644 {SSHD_DROP_IN}.new && mv -f {SSHD_DROP_IN}.new {SSHD_DROP_IN}",
              f"if ! sshd -t; then rm -f {SSHD_DROP_IN}; echo 'sshd refuses the lanes drop-in' >&2; exit 1; fi",
              "systemctl reload sshd"]
    return "\n".join(lines) + "\n"


def splice(left: socket.socket, right: socket.socket) -> None:
    """Copy both ways until either side ends, then close both."""
    pair = {left: right, right: left}
    try:
        while True:
            ready, _, _ = select.select(list(pair), [], [], 300)
            if not ready:
                return
            for source in ready:
                data = source.recv(65536)
                if not data:
                    return
                pair[source].sendall(data)
    except OSError:
        return
    finally:
        for end in (left, right):
            try:
                end.close()
            except OSError:
                pass


class Listener:
    """The host's `127.0.0.1:<board port>`, each connection sent down the lane its owner's account picks."""

    def __init__(self, directory: Path, info: dict, *, peer_uid: Callable = ui_user_identity.tcp_peer_uid) -> None:
        self.directory, self.info, self.peer_uid = directory, info, peer_uid
        self.server: socket.socket | None = None
        self.counts: dict[str, int] = {}
        self.fallbacks = 0

    def bind(self) -> str:
        """Listen. Returns why it cannot, or ''."""
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            server.bind(("127.0.0.1", int(self.info["board_port"])))
            server.listen(64)
        except OSError as error:
            server.close()
            return f"cannot listen on 127.0.0.1:{self.info['board_port']}: {error.strerror or error}"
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

    def _accept(self) -> None:
        while self.server is not None:
            try:
                connection, _ = self.server.accept()
            except OSError:
                return
            threading.Thread(target=self._carry, args=(connection,), daemon=True).start()

    def route(self, connection: socket.socket) -> tuple[str, socket.socket | None]:
        """The lane this connection takes and its open end in the guest; the admin lane when its own is not up."""
        wanted = choose(self.peer_uid(connection), self.info)
        for lane in dict.fromkeys([wanted, ADMIN]):
            guest = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                guest.connect(str(socket_path(self.directory, lane)))
            except OSError:
                guest.close()
                continue
            if lane != wanted:
                self.fallbacks += 1
            self.counts[lane] = self.counts.get(lane, 0) + 1
            return lane, guest
        return wanted, None

    def _carry(self, connection: socket.socket) -> None:
        _lane, guest = self.route(connection)
        if guest is None:
            connection.close()
            return
        splice(connection, guest)
