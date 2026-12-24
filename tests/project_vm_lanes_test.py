#!/usr/bin/env python3
"""SYRD-907: a project VM's board from the host, as whoever reached it there.

- **Lanes:** the supervisor serves the board's port on the host's loopback and sends each connection down the lane
  its host owner picks: root -> the guest's root (Tailscale Serve stays root to the guest's board), a recorded board UI
  user -> the same-named guest account (the desktop's confirmations), anyone else -> the admin account. A lane that is
  not up hands its connections to the admin lane, which carries less, and says so in the record.
- **The guest's side:** each lane's key opens only the board's port; the accounts, keys and sshd drop-in are put in
  place at every start, and sshd's own check guards the drop-in.
- **Who the User is:** `create --board-ui-user` / `board-ui-user` record plain accounts with their uids, never root
  or the guest's admin, and a renamed or renumbered account loses its lane.
- **syrd finds the board:** `board_identity.unit_board_address` falls back to the VM's status record only when the
  host has no unit for the project, and believes the record only from root's /var/lib down, written by the account
  root gave the status directory to; the prefix is the board's own, from its diagnostics.

The supervisor cases use project_vm_test's rig: stand-in ssh, qemu and passt; the stand-in board answers /api/whoami
with the login of the lane that carried the request.
"""

from __future__ import annotations

import http.server
import importlib.util
import json
import os
import pwd
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.dont_write_bytecode = True
sys.path[:0] = [str(SCRIPTS), str(ROOT)]
_spec = importlib.util.spec_from_file_location("project_vm_rig", Path(__file__).with_name("project_vm_test.py"))
rig_module = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rig_module)
import project_vm  # noqa: E402
import project_vm_lanes as lanes  # noqa: E402
import project_vm_supervisor as supervisor  # noqa: E402
from ticket_board import board_diagnostics, board_identity  # noqa: E402

CHECKS = 0
ME = pwd.getpwuid(os.getuid()).pw_name
KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFakeKeyForTheLanesOnly vmp"


def check(condition: object, detail: object) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


def whoami(port: int) -> str:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/whoami", timeout=10) as response:
        return json.loads(response.read())["login"]


# --- who is the User, and which lane --------------------------------------------------------------------------


OTHER = "nobody"  # an account that exists and is not the one running the suite (the VM account, here)


def test_only_plain_existing_accounts_are_recorded() -> None:
    check(lanes.board_ui_users([OTHER, OTHER]) == [{"account": OTHER, "uid": pwd.getpwnam(OTHER).pw_uid}],
          "an account is recorded once, with its uid now")
    for bad in ("root", "switchyard-vm", "Eric", "a b", "../x", "x" * 40, "no-such-account-907", ME):
        try:
            lanes.board_ui_users([bad])
            check(False, f"{bad!r} is refused")
        except lanes.LaneRefusal as refusal:
            check(bad in str(refusal), f"{bad!r} is refused, by name: {refusal}")


def test_each_connection_takes_its_owners_lane() -> None:
    info = {"board_port": 21527, "board_ui_users": [{"account": ME, "uid": os.getuid()},
                                                     {"account": "root", "uid": 0},
                                                     {"account": "switchyard-vm", "uid": 977}]}
    check(lanes.choose(0, info) == "root", "root's connection (tailscaled's) takes the root lane")
    check(lanes.choose(os.getuid(), info) == f"user-{ME}", "a recorded board UI user's takes its own lane")
    check(lanes.choose(os.getuid() + 1, info) == "admin" and lanes.choose(None, info) == "admin",
          "anyone else's, or one the kernel did not name, takes the admin lane")
    check(lanes.lanes(info, "switchyard-vm") == {"admin": "switchyard-vm", "root": "root", f"user-{ME}": ME},
          "a recorded root or guest admin is never a user lane")
    moved = {"board_port": 21527, "board_ui_users": [{"account": ME, "uid": os.getuid() + 1}]}
    check(lanes.choose(os.getuid(), moved) == "admin" and lanes.choose(os.getuid() + 1, moved) == "admin",
          "an account whose uid is no longer the one recorded has no lane, whoever holds either uid")


def test_a_lane_that_is_not_up_hands_over_to_the_admin_lane() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        directory = Path(tmp)
        info = {"board_port": 21527, "board_ui_users": [{"account": ME, "uid": os.getuid()}]}
        servers = {}
        for lane in ("admin", "root"):
            server = socket.socket(socket.AF_UNIX)
            server.bind(str(lanes.socket_path(directory, lane)))
            server.listen(4)
            servers[lane] = server
        for uid, wanted, taken in ((0, "root", "root"), (os.getuid(), f"user-{ME}", "admin"), (12345, "admin", "admin")):
            listener = lanes.Listener(directory, info, peer_uid=lambda _c, uid=uid: uid)
            lane, guest = listener.route(None)
            check(lane == taken and guest is not None, f"uid {uid}: wants {wanted}, takes {taken} ({lane})")
            check(listener.fallbacks == (wanted != taken), f"a hand-over is counted: {listener.fallbacks}")
            guest.close()
        servers.pop("admin").close()
        lanes.socket_path(directory, "admin").unlink()
        listener = lanes.Listener(directory, info, peer_uid=lambda _c: 12345)
        check(listener.route(None) == ("admin", None), "with no lane up the connection is closed, never sent elsewhere")
        listener = lanes.Listener(directory, info, peer_uid=lambda _c: 0)
        lane, guest = listener.route(None)
        check(lane == "root" and guest is not None, "root's lane is its own, never the admin lane's")
        guest.close()
        for server in servers.values():
            server.close()


# --- the guest's side --------------------------------------------------------------------------------------------


def test_the_guest_setup_opens_the_boards_port_and_nothing_else() -> None:
    info = {"board_port": 21527, "board_ui_users": [{"account": ME, "uid": os.getuid()}]}
    script = lanes.guest_setup_script(info, KEY + "\n")
    key_line = ('restrict,port-forwarding,permitopen="127.0.0.1:21527",command="/usr/bin/false" '
                + " ".join(KEY.split()[:2]))
    check(script.count(key_line) == 2, f"root's and the user's lane keys open the board's port only: {script}")
    check(f"Match User root,{ME}\n    AuthorizedKeysFile /etc/switchyard/vm-lanes/%u .ssh/authorized_keys" in script,
          "for root and the user, the lane's restricted key is read first (sshd takes the first line for a key)")
    check(script.rstrip().endswith("systemctl reload sshd") and "Match all\nSWITCHYARD_LANES" in script,
          "the drop-in's Match ends inside it, and sshd reloads")
    check("if ! sshd -t; then rm -f /etc/ssh/sshd_config.d/40-switchyard-vm-lanes.conf" in script,
          "a drop-in sshd refuses is removed before sshd could read it")
    check(f"useradd --system --no-create-home --shell /usr/bin/nologin" in script, "the user's account logs in nowhere")
    for bad in ("ssh-rsa AAAAB3Nza x", "ssh-ed25519 AAAA;rm x", ""):
        try:
            lanes.guest_setup_script(info, bad)
            check(False, f"{bad!r} refused")
        except lanes.LaneRefusal:
            check(True, "")


def test_the_guest_setup_runs_and_keeps_only_the_recorded_lanes() -> None:
    """The script itself, with its paths in a case directory and stand-ins for the commands that change a system."""
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        base, bin_dir = Path(tmp), Path(tmp) / "bin"
        bin_dir.mkdir()
        (base / "etc" / "ssh" / "sshd_config.d").mkdir(parents=True)
        log = base / "log"
        for name, body in (("id", 'echo "id $*" >>"$LOG"; [ "$2" = present ]'), ("useradd", 'echo "useradd $*" >>"$LOG"'),
                           ("install", 'echo "install $*" >>"$LOG"; mkdir -p "${@: -1}"'),
                           ("sshd", 'echo "sshd $*" >>"$LOG"; exit "${SSHD_EXIT:-0}"'),
                           ("systemctl", 'echo "systemctl $*" >>"$LOG"')):
            (bin_dir / name).write_text(f"#!/bin/bash\n{body}\n")
            (bin_dir / name).chmod(0o755)

        def run(accounts: list[str], **env: str) -> subprocess.CompletedProcess:
            info = {"board_port": 21527, "board_ui_users": [{"account": a, "uid": i} for i, a in enumerate(accounts)]}
            saved = lanes.account_uid
            lanes.account_uid = lambda name: accounts.index(name)
            try:
                script = lanes.guest_setup_script(info, KEY).replace("/etc/", f"{base}/etc/")
            finally:
                lanes.account_uid = saved
            return subprocess.run(["/bin/bash", "-c", script], capture_output=True, text=True,
                                  env={"PATH": f"{bin_dir}:/usr/bin:/bin", "LOG": str(log), **env})

        done = run(["present", "eric"])
        keys = base / "etc" / "switchyard" / "vm-lanes"
        check(done.returncode == 0 and sorted(p.name for p in keys.iterdir()) == ["eric", "present", "root"],
              f"each lane's key file, nothing staged left: {done.stderr} {sorted(keys.iterdir())}")
        said = log.read_text()
        check("useradd --system --no-create-home --shell /usr/bin/nologin --comment" in said and said.count("useradd") == 1
              and said.rstrip().endswith("systemctl reload sshd"),
              f"only the missing account is made, then sshd reloads: {said}")
        check(oct((keys / "eric").stat().st_mode & 0o777) == "0o644" and (keys / "eric").read_text().startswith(
            'restrict,port-forwarding,permitopen="127.0.0.1:21527",command="/usr/bin/false" ssh-ed25519 '),
            "a lane key, readable by sshd, that opens the board's port and runs nothing")
        drop_in = base / "etc" / "ssh" / "sshd_config.d" / "40-switchyard-vm-lanes.conf"
        check("Match User root,eric,present" in drop_in.read_text(), drop_in.read_text())
        done = run(["eric"])
        check(done.returncode == 0 and sorted(p.name for p in keys.iterdir()) == ["eric", "root"]
              and "Match User root,eric\n" in drop_in.read_text(), "an account no longer recorded loses its lane key")
        log.write_text("")
        refused = run(["eric"], SSHD_EXIT="1")
        check(refused.returncode == 1 and not drop_in.exists() and "sshd refuses the lanes drop-in" in refused.stderr
              and "systemctl" not in log.read_text(), "a drop-in sshd refuses is removed and sshd is not reloaded")


# --- the running supervisor --------------------------------------------------------------------------------------


def test_the_users_browser_reaches_the_guest_board_as_the_user() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        rig = rig_module.Rig(Path(tmp), board_ui_users=[{"account": ME, "uid": os.getuid()}])
        process = rig.supervise()
        record = rig.wait_for(lambda r: r.get("forward", {}).get("lanes", {}).get(f"user-{ME}") == "up"
                              and r.get("board", {}).get("answers"), "every lane up and the board answering")
        check(record["lanes_setup"]["ok"] is True and record["forward"]["lanes"] == {
            "admin": "up", "root": "up", f"user-{ME}": "up"}, f"the guest took the lanes: {record['forward']}")
        setup = json.loads(rig.lines("guest-setup ")[0][len("guest-setup "):])
        check(f"Match User root,{ME}" in setup and f"permitopen=\"127.0.0.1:{rig.info['board_port']}\"" in setup,
              "the guest's side was set up through the admin account, for root and this VM's User")
        logins = [json.loads(line[4:])[-1] for line in rig.lines("ssh ")]
        check({f"root@127.0.0.1", f"{ME}@127.0.0.1", "switchyard-vm@127.0.0.1"} <= set(logins),
              f"one ssh per lane, each logged in as its own account: {logins}")
        before = rig.wait_for(lambda r: r.get("forward", {}).get("carried") is not None, "the count")["forward"]["carried"]
        check(whoami(rig.info["board_port"]) == f"{ME}@127.0.0.1",
              "a connection the host's kernel says the User owns reaches the guest's board down the User's lane")
        check(record["board"].get("ticket_prefix") == "VMP", f"the board's prefix is recorded: {record['board']}")
        carried = rig.wait_for(lambda r: r["forward"]["carried"].get(f"user-{ME}", 0) > before.get(f"user-{ME}", 0),
                               "the record counting what each lane carried")["forward"]["carried"]
        check(carried["fallbacks"] == before["fallbacks"], f"nothing handed over: {before} -> {carried}")
        sockets = sorted(p.name for p in rig.directory.iterdir() if p.name.startswith("lane-"))
        check(sockets == sorted(["lane-admin.sock", "lane-root.sock", f"lane-user-{ME}.sock"]),
              f"one socket per lane, in the VM's own directory (ssh makes each 0600: StreamLocalBindMask): {sockets}")
        argv = supervisor.lane_argv(rig.directory, rig.info, "root", "root")
        check("StreamLocalBindMask=0177" in argv and "StreamLocalBindUnlink=yes" in argv and argv[-1] == "root@127.0.0.1"
              and argv[argv.index("-L") + 1] == f"{rig.directory / 'lane-root.sock'}:127.0.0.1:{rig.info['board_port']}",
              f"a lane's ssh: its socket only the VM account's, into the guest board's port: {argv}")
        process.send_signal(signal.SIGTERM)
        rig_module.finish(process)
        check(not [p for p in rig.directory.iterdir() if p.name.startswith("lane-")], "the lanes' sockets go with it")


def test_anyone_else_and_a_lane_that_is_down_take_the_admin_lane() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        rig = rig_module.Rig(Path(tmp))
        process = rig.supervise()
        rig.wait_for(lambda r: r.get("forward", {}).get("lanes", {}).get("root") == "up", "the root lane up")
        check(whoami(rig.info["board_port"]) == "switchyard-vm@127.0.0.1",
              "an account the VM does not record reaches the board as the guest's admin, as before")
        process.send_signal(signal.SIGTERM)
        rig_module.finish(process)
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        rig = rig_module.Rig(Path(tmp), board_ui_users=[{"account": ME, "uid": os.getuid()}])
        process = rig.supervise(FAKE_LANE_FAILS=ME)
        record = rig.wait_for(lambda r: r.get("forward", {}).get("lanes", {}).get(f"user-{ME}") == "retrying"
                              and r.get("forward", {}).get("state") == "up", "the User's lane failing, the admin up")
        check(whoami(rig.info["board_port"]) == "switchyard-vm@127.0.0.1",
              "while the User's lane is down, the User's connection still reaches the page, as the admin")
        record = rig.wait_for(lambda r: r.get("forward", {}).get("carried", {}).get("fallbacks"), "a hand-over counted")
        check(record["forward"]["carried"]["fallbacks"] >= 1, f"and the record says so: {record['forward']}")
        process.send_signal(signal.SIGTERM)
        rig_module.finish(process)
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        rig = rig_module.Rig(Path(tmp), board_ui_users=[{"account": ME, "uid": os.getuid()}])
        process = rig.supervise(FAKE_SETUP_EXIT="1")
        record = rig.wait_for(lambda r: r.get("lanes_setup", {}).get("ok") is False, "the guest setup failing")
        check(set(record["forward"].get("lanes", {})) == {"admin"} and whoami(rig.info["board_port"])
              == "switchyard-vm@127.0.0.1", "no other lane starts until the guest has taken them")
        process.send_signal(signal.SIGTERM)
        rig_module.finish(process)


def test_the_board_ui_user_verb_and_create_record_the_user() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        rig = rig_module.Rig(Path(tmp), slug="vmp")
        done = rig_module.runner(rig, "board-ui-user", "vmp", OTHER)
        info = json.loads((rig.directory / "vm.json").read_text())
        check(done.returncode == 0 and info["board_ui_users"] == [{"account": OTHER, "uid": pwd.getpwnam(OTHER).pw_uid}]
              and f"--board-ui-user ACCOUNT=TAILNET_LOGIN" in done.stdout, f"recorded, and told what the VM's board "
                                                                           f"needs too: {done.stdout}{done.stderr}")
        cleared = rig_module.runner(rig, "board-ui-user", "vmp")
        check(cleared.returncode == 0 and json.loads((rig.directory / "vm.json").read_text())["board_ui_users"] == [],
              "none clears it")
        bad = rig_module.runner(rig, "board-ui-user", "vmp", "root")
        check(bad.returncode != 0 and "never root" in bad.stderr, f"root is refused: {bad.stderr}")
        image = rig_module.tiny_image(Path(tmp))
        made = rig_module.runner(rig, "create", "vmq", "--image", str(image), "--board-ui-user", OTHER)
        check(made.returncode == 0 and json.loads((rig.state / "vms" / "vmq" / "vm.json").read_text())[
            "board_ui_users"] == [{"account": OTHER, "uid": pwd.getpwnam(OTHER).pw_uid}], f"create records it: {made.stderr}")
        itself = rig_module.runner(rig, "board-ui-user", "vmp", ME)
        check(itself.returncode != 0 and "this VM account itself" in itself.stderr, f"never the VM account: {itself.stderr}")
        refused = rig_module.runner(rig, "create", "vmr", "--image", str(image), "--board-ui-user", "switchyard-vm")
        check(refused.returncode != 0 and not (rig.state / "vms" / "vmr").exists(),
              f"create refuses the guest's admin before it makes anything: {refused.stderr}")


def test_the_board_prefix_comes_from_its_diagnostics() -> None:
    answers = {"/api/diagnostics": {"ticket_prefix": "VMP"}}

    class Board(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps(answers.get(self.path, {})).encode()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Board)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        port = server.server_address[1]
        check(supervisor.board_prefix(port) == "VMP", "the prefix the board's diagnostics name")
        for bad in ("../x", "vmp", "", 7, "A" * 17):
            answers["/api/diagnostics"] = {"ticket_prefix": bad}
            check(supervisor.board_prefix(port) == "", f"never one that is not a prefix: {bad!r}")
    finally:
        server.shutdown()

    class Conn:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def execute(self, sql):
            row = {"present": True} if "to_regprocedure" in sql else {"diagnostics": {"schema": 1, "roles": []}}
            return type("R", (), {"fetchone": lambda _s: row, "fetchall": lambda _s: []})()

    app = type("App", (), {"project": "vmp", "ticket_prefix": "VMP", "_pg_connect": lambda _s: Conn()})()
    answer = board_diagnostics.serve(app)
    check(answer.get("ticket_prefix") == "VMP" and answer.get("project") == "vmp", f"diagnostics names it: {answer}")


# --- syrd finds the board ---------------------------------------------------------------------------------------


def vm_tree(tmp: Path, record: dict | None = None) -> Path:
    status_dir = tmp / "var" / "lib" / "switchyard-vm-status"
    status_dir.mkdir(parents=True)
    for path in (tmp, tmp / "var", tmp / "var" / "lib", status_dir):
        path.chmod(0o755)
    (tmp / "etc" / "systemd" / "system").mkdir(parents=True)
    for path in (tmp / "etc", tmp / "etc" / "systemd", tmp / "etc" / "systemd" / "system"):
        path.chmod(0o755)
    document = {"schema": "switchyard.project-vm-status.v1", "slug": "vmp", "board_port": 21527,
                "board": {"answers": True, "ticket_prefix": "VMP"}} if record is None else record
    target = status_dir / "vmp.json"
    target.write_text(json.dumps(document))
    target.chmod(0o644)
    return status_dir


def address(tmp: Path, **kw):
    return board_identity.unit_board_address("vmp", unit_dir=tmp / "etc" / "systemd" / "system",
                                             owner_uid=os.getuid(), anchor=tmp, **kw)


def refused(call) -> str:
    try:
        call()
    except board_identity.BoardIdentityError as error:
        return str(error)
    return ""


def test_syrd_finds_a_vm_board_by_its_record_only_where_the_host_has_no_unit() -> None:
    saved = board_identity.VM_STATUS_DIR
    try:
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp_name:
            tmp = Path(tmp_name)
            board_identity.VM_STATUS_DIR = vm_tree(tmp)
            check(address(tmp) == (21527, "VMP"), "with no unit on the host, the VM's record names the board")
            unit = tmp / "etc" / "systemd" / "system" / "vmp-ticket-board.service"
            unit.write_text("[Service]\nEnvironment=TICKET_BOARD_TICKET_PREFIX=HST\n"
                            "ExecStart=/x/board --host 127.0.0.1 --port 18999\n")
            unit.chmod(0o644)
            check(address(tmp) == (18999, "HST"), "a unit root wrote wins: the project is on this host")
            unit.chmod(0o664)
            why = refused(lambda: address(tmp))
            check("writable only by it" in why and "VM" not in why,
                  f"a unit that is there but untrusted is refused, never passed over for the record: {why}")
            unit.unlink()
            unit.symlink_to(tmp / "elsewhere")
            check(refused(lambda: address(tmp)), "a link where the unit would be is refused too")
    finally:
        board_identity.VM_STATUS_DIR = saved


def test_the_record_is_believed_only_from_roots_var_lib_down() -> None:
    saved, saved_fstat = board_identity.VM_STATUS_DIR, board_identity.os.fstat
    try:
        def case(change, record: dict | None = None) -> str:
            with tempfile.TemporaryDirectory(dir="/tmp") as tmp_name:
                tmp = Path(tmp_name)
                status_dir = board_identity.VM_STATUS_DIR = vm_tree(tmp, record)
                change(tmp, status_dir)
                return refused(lambda: board_identity.vm_board_address("vmp", owner_uid=os.getuid(), anchor=tmp))

        check(case(lambda t, s: None) == "", "the record as the runner writes it")
        check("writable only by it" in case(lambda t, s: (t / "var" / "lib").chmod(0o775)),
              "a /var/lib another account may write could hold anyone's status directory")
        check("writable only by it" in case(lambda t, s: s.chmod(0o775)), "a status directory others may write")
        check("writable only by it" in case(lambda t, s: (s / "vmp.json").chmod(0o664)), "a record others may write")

        def relink(t: Path, s: Path) -> None:
            real = t / "real"
            s.rename(real)
            s.symlink_to(real)
        check("link" in case(relink), "a link for the status directory")

        def link_record(t: Path, s: Path) -> None:
            (s / "vmp.json").rename(s / "real.json")
            (s / "vmp.json").symlink_to(s / "real.json")
        check("link" in case(link_record), "a link for the record")

        def foreign(t: Path, s: Path) -> None:
            def lying(fd):
                values = list(saved_fstat(fd))
                if (values[0] & 0o170000) == 0o100000:  # a regular file: the record
                    values[4] = os.getuid() + 1
                return os.stat_result(values)
            board_identity.os.fstat = lying
        check("writable only by it" in case(foreign), "a record not owned by the status directory's holder")
        board_identity.os.fstat = saved_fstat
        base = {"schema": "switchyard.project-vm-status.v1", "slug": "vmp", "board_port": 21527,
                "board": {"ticket_prefix": "VMP"}}
        for record, said in (({**base, "slug": "other"}, "not vmp's"), ({**base, "schema": "x"}, "not vmp's"),
                             ({**base, "board_port": "21527"}, "no board port"), ({**base, "board_port": 0}, "no board port"),
                             ({**base, "board": {}}, "no ticket prefix yet"),
                             ({**base, "board": {"ticket_prefix": "../X"}}, "no ticket prefix yet")):
            check(said in case(lambda t, s: None, record), f"{record} is refused: {said}")
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp_name:
            tmp = Path(tmp_name)
            board_identity.VM_STATUS_DIR = vm_tree(tmp)
            (board_identity.VM_STATUS_DIR / "vmp.json").unlink()
            why = refused(lambda: address(tmp))
            check("does not exist, and no project VM's record names vmp's board" in why,
                  f"with neither, both are named: {why}")
    finally:
        board_identity.VM_STATUS_DIR, board_identity.os.fstat = saved, saved_fstat


def main() -> int:
    try:
        for name, case in sorted(globals().items()):
            if name.startswith("test_") and callable(case):
                case()
    finally:
        left = rig_module.leftovers()
    check(not left, f"no supervisor session of this suite is left: {left}")
    print(f"project_vm_lanes_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
