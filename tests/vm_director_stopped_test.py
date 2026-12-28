#!/usr/bin/env python3
"""SYRD-1114: the User's phone is told when the Director of a project in its own VM is stopped.

Before, the host's bridge returned for such a project without looking (SYRD-1018): its Director's records and process
are in the VM. Now the VM's supervisor asks the guest, over its admin ssh, and records the answer in the VM's status
record, which the bridge reads. Three halves, and the chain through them:

- the guest's check (`vm_director_check`), by the bridge's own rule for a project on the host: a self-restart that
  ended stopped, no live Director registered; nothing while a restart runs, and nothing for a tenant `switchyard stop`
  stopped, whose record is written by the real writer;
- the supervisor (`Supervisor.tend_director`), with a stand-in for ssh: once a minute once the guest is ready, a
  failed, hung or unintelligible check says nothing, and nothing but a restart's transaction id is kept;
- the bridge: one high-priority message per restart, naming `switchyard recover-display <slug>`, for a VM made as one
  and for a tenant moved into one; nothing for a VM that is stopped, gone or silent, and never the host's own
  restart record or process table for it.
"""

from __future__ import annotations

import json
import os
import pwd
import subprocess
import fixture_processes  # SYRD-1252: the stand-ins are started through it
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.dont_write_bytecode = True
sys.path[:0] = [str(SCRIPTS), str(ROOT)]
import project_vm_supervisor as supervisor  # noqa: E402
from scripts import team_launcher, tenant_placement, tenant_suspension_record  # noqa: E402
from scripts import user_notify as bridge_mod  # noqa: E402
from scripts import user_notify_pushover as pushover  # noqa: E402
from scripts import user_notify_setup as setup  # noqa: E402
from scripts import user_notify_store as store  # noqa: E402

ME = pwd.getpwuid(os.getuid()).pw_name
SLUG = "vmd"
TXN, TXN2 = "a" * 32, "b" * 32
CHECKS = 0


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


# -- the guest's check ------------------------------------------------------------------------------------------------
def test_the_guest_answers_by_the_hosts_own_rule(tmp: Path) -> None:
    from scripts import vm_director_check

    paths = setup.Paths(registry_dir=tmp / "projects", owner_uid=os.getuid())
    paths.registry_dir.mkdir(parents=True)
    (paths.registry_dir / f"{SLUG}.json").write_text(json.dumps({
        "schema": team_launcher.SWITCHYARD_REGISTRY_SCHEMA, "slug": SLUG, "config_path": str(tmp / "config.json"),
        "board_ui": {"tenant_user": ME}}))
    state = tmp / "state"
    config = type("Config", (), {"run_as_user": ME, "project": SLUG, "repository": None})()
    stopped = {"transaction": TXN, "role": "director", "state": "stopped"}
    records = {SLUG: stopped}
    assignment: dict = {}
    live: set = set()

    def ask() -> str:
        return vm_director_check.check(
            SLUG, paths=paths, record=records.get,
            reader=lambda _p, path: ({"assignment": assignment[SLUG]} if SLUG in assignment else None),
            live=lambda pid, start: (pid, start) in live)

    with Patched(team_launcher, load_project_config=lambda project, path: config,
                 default_layout_output_path=lambda c, config_path: state / f"{SLUG}-team-layout.json"):
        check(ask() == TXN, "a restart that ended stopped, no Director registered: its transaction")
        assignment[SLUG] = {"process_pid": 7, "process_start_time": 70}
        check(ask() == TXN, "a registration whose process is gone is no Director")
        live.add((7, 70))
        check(ask() == "", "a Director runs: recovered")
        assignment.clear()
        for running in ("armed", "complete", "failed", "cancelled", "aborted", "refused"):
            records[SLUG] = {**stopped, "state": running}
            check(ask() == "", f"a restart {running} is not a stopped Director")
        records[SLUG] = stopped
        # `switchyard stop`: the record its real writer writes, at the path the check reads.
        check(tenant_suspension_record.mark(config, config_path=tmp / "config.json") == "", "the stop is recorded")
        check((state / tenant_suspension_record.NAME).is_file() and ask() == "",
              "a tenant stopped on purpose is never reported, whatever its restart record says")
        check(tenant_suspension_record.clear(config, config_path=tmp / "config.json") == "" and ask() == TXN,
              "once started again, a Director still stopped is reported")


def test_the_guests_command_prints_one_line(tmp: Path) -> None:
    from scripts import vm_director_check

    said: list = []
    with Patched(vm_director_check, check=lambda project: said.append(project) or TXN):
        done = subprocess.run([sys.executable, "-I", "-B", str(SCRIPTS / "vm_director_check.py"), "Not A Slug"],
                              capture_output=True, text=True)
        check(done.returncode == 2 and not done.stdout, f"anything but one slug is refused: {done}")
        import contextlib
        import io
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = vm_director_check.main([SLUG])
    check(code == 0 and said == [SLUG] and supervisor.stopped_transaction(out.getvalue()) == TXN,
          f"the line the supervisor reads: {out.getvalue()!r}")


# -- the supervisor ---------------------------------------------------------------------------------------------------
INFO = {"slug": SLUG, "cpus": 2, "mem_mib": 2048, "board_port": 23001, "ssh_port": 22022, "forward_ports": []}
# Stands in for the ssh to the guest: says what `mode` names, as the guest's check or its failure would.
STANDIN = """import sys, time
mode = sys.argv[1]
answers = {"stopped": '{"schema": "switchyard.vm-director-check.v1", "stopped": "%s"}' % ("a" * 32),
           "running": '{"schema": "switchyard.vm-director-check.v1", "stopped": ""}',
           "noise": "warning: something\\n" + '{"schema": "switchyard.vm-director-check.v1", "stopped": ""}',
           "hostile": '{"schema": "switchyard.vm-director-check.v1", "stopped": "see http://evil.example"}',
           "other": '{"stopped": "%s"}' % ("a" * 32), "text": "not json", "nothing": ""}
if mode == "hang":
    time.sleep(3600)
if mode == "fail":
    print(answers["stopped"])
    sys.stderr.write("python3: can't open file\\n")
    sys.exit(2)
print(answers[mode])
"""


def make_supervisor(tmp: Path) -> supervisor.Supervisor:
    directory, status_dir = tmp / "vm", tmp / "vm-status"
    for each in (directory, status_dir):
        each.mkdir(parents=True, mode=0o755, exist_ok=True)
    status_dir.chmod(0o755)
    (directory / "vm.json").write_text(json.dumps(INFO))
    return supervisor.Supervisor(directory, status_dir)


def one_check(sup: supervisor.Supervisor, now: float) -> dict:
    """Start the check due at `now` and take its answer."""
    sup.tend_director(now)
    child = sup.director_check
    check(child is not None, "a check is started when one is due")
    child.process.wait(timeout=30)
    sup.tend_director(now + 1)
    check(sup.director_check is None, "and its answer taken")
    return sup.record.get("director", {})


def test_the_supervisor_asks_the_guest_every_minute(tmp: Path) -> None:
    mode = ["stopped"]
    asked: list = []

    def argv(directory, info):
        asked.append(info["slug"])
        return [sys.executable, "-c", STANDIN, mode[0]]

    sup = make_supervisor(tmp)
    with Patched(supervisor, director_check_argv=argv):
        sup.tend_director(1000.0)
        check(not asked and "director" not in sup.record, "nothing is asked before the guest is ready")
        sup.guest_ready = True
        result = one_check(sup, 1000.0)
        check(result == {"ok": True, "at": 1001.0, "stopped": TXN}, f"a stopped Director, recorded: {result}")
        sup.tend_director(1000.0 + supervisor.DIRECTOR_CHECK_EVERY - 1)
        check(sup.director_check is None and len(asked) == 1, "the next check waits its minute")
        at = 1000.0
        for name, wanted in (("running", ""), ("noise", "")):
            mode[0], at = name, at + 61
            result = one_check(sup, at)
            check(result.get("ok") is True and result.get("stopped") == wanted, f"{name}: {result}")
        for name in ("hostile", "other", "text", "nothing", "fail"):
            mode[0], at = "stopped", at + 61
            check(one_check(sup, at).get("stopped") == TXN, "stopped again")
            mode[0], at = name, at + 61
            result = one_check(sup, at)
            check(result.get("ok") is False and "stopped" not in result, f"{name}: says nothing: {result}")
        check(result.get("exit") == 2 and "can't open file" in result.get("error", ""),
              f"a guest whose release has no check says why: {result}")
        mode[0], at = "hang", time.time() + 10_000
        sup.tend_director(at)
        hung = sup.director_check.process
        sup.tend_director(at + supervisor.DIRECTOR_CHECK_EVERY - 1)
        check(sup.director_check is not None and hung.poll() is None, "a check still running is left to run")
        sup.tend_director(at + supervisor.DIRECTOR_CHECK_EVERY)
        result = sup.record["director"]
        check(hung.poll() is not None and result.get("ok") is False and "did not finish" in result.get("error", ""),
              f"one past its deadline is ended and says nothing: {result}")
        check(sup.director_check is not None and sup.director_check.process is not hung, "and asked again")
        in_flight = sup.director_check.process
        sup.record["director"] = {"ok": True, "stopped": TXN}
        sup.stop_forward()
        check(in_flight.poll() is not None and sup.director_check is None and "director" not in sup.record,
              "a VM being stopped ends the check in flight and says nothing about its Director")


def test_the_check_runs_as_root_through_the_guests_admin(tmp: Path) -> None:
    argv = supervisor.director_check_argv(tmp, INFO)
    check(argv[0] == "ssh" and argv[-2] == f"{supervisor.GUEST_USER}@127.0.0.1"
          and argv[-1] == f"sudo -n python3 -I -B /opt/switchyard/current/scripts/vm_director_check.py {SLUG}"
          and argv[1:1 + len(supervisor.ssh_options(tmp, SLUG))] == supervisor.ssh_options(tmp, SLUG),
          f"the pinned ssh the supervisor always uses, one command: {argv}")
    check((SCRIPTS / "vm_director_check.py").is_file(), "the script it names is in the release")


def test_the_supervisors_run_asks(tmp: Path) -> None:
    """`run`'s own loop asks, and records nothing about the Director once the VM is down."""
    sup = make_supervisor(tmp)
    seen: list = []
    sleeper = [sys.executable, "-c", "import time; time.sleep(60)"]
    with Patched(supervisor, director_check_argv=lambda d, i: [sys.executable, "-c", STANDIN, "stopped"]):
        def forward(now: float) -> None:
            sup.guest_ready = True
            if sup.record.get("director", {}).get("stopped"):
                seen.append(sup.record["director"]["stopped"])
                sup.stop_signal = 15

        def start_qemu() -> None:
            sup.qemu = fixture_processes.standin(sleeper)
            sup.record.update(state="running", qemu_pid=sup.qemu.pid)

        def power_off() -> str:
            sup.stop_forward()
            sup.qemu.kill()
            sup.qemu.wait()
            return "the guest powered off when asked"

        sup.passt = fixture_processes.standin(sleeper)
        deadline = time.time() + 30

        def observe(now: float) -> None:
            if now > deadline:
                sup.stop_signal = 15

        for name, value in (("set_limits", lambda: ""), ("start_network", lambda: ""), ("start_qemu", start_qemu),
                            ("tend_forward", forward), ("tend_reports", lambda now: None),
                            ("tend_paste_sweep", lambda now: None), ("observe", observe), ("power_off", power_off),
                            ("stop_network", lambda: (sup.passt.kill(), sup.passt.wait()))):
            setattr(sup, name, value)
        import signal
        kept = [(n, signal.getsignal(n)) for n in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)]
        with Patched(supervisor.gpu, readiness=lambda d, i: ""):
            try:
                sup.run()
            finally:
                for number, handler in kept:
                    signal.signal(number, handler)
    check(seen and seen[0] == TXN, f"the running supervisor asked and recorded the answer: {seen}")
    written = json.loads((tmp / "vm-status" / f"{SLUG}.json").read_text())
    check("director" not in written and written["state"] == "stopped", f"a stopped VM says nothing: {written}")


# -- the bridge -------------------------------------------------------------------------------------------------------
class Transport:
    name = "fake"

    def __init__(self) -> None:
        self.sent: list = []

    def send(self, message, _credential):
        self.sent.append(message)
        return pushover.Outcome("sent", "delivered", "647d2300-702c-4b38-8b2f-d56326ae460b")


class Host:
    """A host with one project in a VM, whose status record its supervisor writes."""

    def __init__(self, tmp: Path, *, moved: bool = False) -> None:
        tmp.mkdir(parents=True, exist_ok=True)
        tmp.chmod(0o755)
        self.paths = setup.Paths(config_dir=tmp / "etc", state_dir=tmp / "state", registry_dir=tmp / "projects",
                                 unit_dir=tmp / "units", owner_uid=os.getuid(), vm_status_dir=tmp / "vm-status",
                                 anchor=tmp)
        for sub in (self.paths.registry_dir, self.paths.unit_dir):
            sub.mkdir(mode=0o755)
        self.sup = make_supervisor(tmp)
        if moved:  # SYRD-912: root's archived copy of a tenant moved into its VM, its unit still on disk
            (self.paths.registry_dir / f"{SLUG}.json").write_text(json.dumps({
                "schema": tenant_placement.REGISTRY_SCHEMA, "slug": SLUG, "board_ui": {"tenant_user": ME},
                "placement": {"state": "archived", "moved_to": "vm"}}))
            (self.paths.unit_dir / f"{SLUG}-ticket-board.service").write_text("[Service]\n")
        setup.save_config(self.paths, {"enabled": True, "operator": "eric", "base_url": "https://d.tail1.ts.net"})
        setup.save_credential(self.paths, ["a" * 30, "u" * 30])
        self.transport, self.asked = Transport(), []

        def reader(project: str, path: str):
            self.asked.append(path)
            if path.startswith("/api/user-events"):
                return {"available": True, "project": project, "latest": 0, "events": []}
            raise AssertionError(f"FAILED CHECK: the bridge asked a VM project's board for {path}")

        def host_record(_project: str):
            raise AssertionError("FAILED CHECK: a VM project's restart record was looked for on the host")

        self.bridge = bridge_mod.Bridge(
            self.paths, outbox=store.Outbox(self.paths.outbox), reader=reader, address=lambda _p: (23001, "VMD"),
            board_state=lambda _p: "active", transport=self.transport, serve_status=lambda: {}, log=lambda **_f: None,
            director_record=host_record, live=lambda _pid, _start: False)

    def says(self, director: object, **record) -> None:
        self.sup.record.update({"state": "running", "supervisor_pid": self.alive.pid, "director": director, **record})
        self.sup.write()

    def passes(self) -> list:
        self.bridge.pass_once()
        logs = [dict(r) for r in self.bridge.outbox.db.execute("SELECT * FROM outbox ORDER BY seq")]
        return [r for r in logs if r["kind"] == "director_stopped"]


def test_the_bridge_tells_the_user(tmp: Path) -> None:
    alive = fixture_processes.standin([sys.executable, "-c", "import time; time.sleep(120)", "_supervise", SLUG])
    Host.alive = alive
    try:
        for moved in (False, True):
            host = Host(tmp / ("moved" if moved else "made"), moved=moved)
            what = "moved into its VM" if moved else "made in its VM"
            host.says({"ok": True, "stopped": ""})
            check(host.passes() == [], f"{what}: a running Director: nothing")
            host.says({"ok": True, "stopped": TXN})
            rows = host.passes()
            check(len(rows) == 1 and len(host.transport.sent) == 1, f"{what}: one message: {rows}")
            message = host.transport.sent[0]
            check(message.title == f"{SLUG}: Director stopped" and message.priority == 1
                  and message.body == ("its restart failed and it is not running; on the host run: "
                                       f"switchyard recover-display {SLUG}"), f"{what}: it names the recovery: {message}")
            check(len(host.passes()) == 1 and len(host.transport.sent) == 1, f"{what}: once per stop")
            host.says({"ok": True, "stopped": TXN2})
            check(len(host.passes()) == 2 and len(host.transport.sent) == 2, f"{what}: a later stop is another")
        host = Host(tmp / "quiet")
        third = {"ok": True, "stopped": "c" * 32}
        for label, record in (
                ("stopped on purpose", {"state": "stopped"}), ("being stopped", {"state": "stopping"}),
                ("failed", {"state": "failed"}), ("still booting", {"state": "starting"}),
                ("recorded before the host booted", {"boot_id": "another-boot"})):
            host.says(third, **record)
            check(host.passes() == [], f"a VM {label} sends nothing")
            host.sup.record.pop("boot_id", None)
        host.says(third)
        path = host.paths.vm_status_dir / f"{SLUG}.json"
        written = json.loads(path.read_text())
        path.write_text(json.dumps({**written, "updated_at": time.time() - 3600}))
        check(host.passes() == [], "a status record its supervisor stopped updating sends nothing")
        for label, director in (("no answer", None), ("a failed check", {"ok": False, "exit": 2}),
                                ("not a restart's id", {"ok": True, "stopped": "see http://evil.example"}),
                                ("not text", {"ok": True, "stopped": 1}), ("not a table", "stopped")):
            host.says(director)
            check(host.passes() == [], f"{label}: nothing")
        # Another project's live supervisor and record under this one's name: only the slug refuses it.
        other = fixture_processes.standin([sys.executable, "-c", "import time; time.sleep(120)", "_supervise", "another"])
        try:
            host.says(third, supervisor_pid=other.pid)
            path.write_text(json.dumps({**json.loads(path.read_text()), "slug": "another"}))
            check(host.passes() == [], "a status record naming another project sends nothing")
        finally:
            other.kill()
            other.wait()
        host.says(third, supervisor_pid=0)
        check(host.passes() == [], "a VM with no supervisor sends nothing")
        host.says(third)
        path.chmod(0o666)
        check(host.passes() == [], "a status record anybody can write is not believed")
        path.chmod(0o644)
        check(len(host.passes()) == 1, "the same record, trusted and up, is sent (the control for the refusals)")
        host = Host(tmp / "off")
        setup.save_config(host.paths, {**setup.load_config(host.paths).values,
                                       "events": {**setup.load_config(host.paths)["events"], "director_stopped": False}})
        host.says({"ok": True, "stopped": TXN})
        rows = host.passes()
        check([(r["state"], r["reason"]) for r in rows] == [("suppressed", "director_stopped notifications are off")]
              and not host.transport.sent, f"an opted-out kind is recorded, not sent: {rows}")
    finally:
        alive.kill()
        alive.wait()


def test_outcome_path_and_registry_without_board_ui(tmp: Path) -> None:
    """Self-restart records live under `<project>-ticket-board` (not hardcoded `pgu-ticket-board`), and
    `default_director_record` resolves the tenant account from `config_path` when `board_ui` is absent."""
    import pwd
    from types import SimpleNamespace
    from scripts import role_self_restart, team_launcher as launcher, user_notify

    me = pwd.getpwuid(os.getuid()).pw_name
    role = SimpleNamespace(role="director", run_as_user="")
    config = SimpleNamespace(project=SLUG, run_as_user=me, role_state_isolation=True)
    expected = Path(f"/run/user/{os.getuid()}/{SLUG}-ticket-board/pane-state/director.successor.json")
    check(role_self_restart.outcome_path(config, role) == expected,
          f"outcome_path uses <project>-ticket-board: {role_self_restart.outcome_path(config, role)}")

    registry = tmp / "projects"
    registry.mkdir()
    runtime = tmp / "run" / "user"
    state_dir = runtime / str(os.getuid()) / f"{SLUG}-ticket-board" / "pane-state"
    state_dir.mkdir(parents=True)
    state_dir.chmod(0o700)
    (state_dir / "director.successor.json").write_text(json.dumps({"state": "stopped", "role": "director", "transaction": TXN}))
    cfg_path = tmp / f"{SLUG}.json"
    cfg_path.write_text(json.dumps({"project": SLUG, "run_as_user": me}))
    (registry / f"{SLUG}.json").write_text(json.dumps({"slug": SLUG, "config_path": str(cfg_path)}))
    saved = launcher.load_project_config
    launcher.load_project_config = lambda slug, path: SimpleNamespace(run_as_user=me)
    try:
        got = user_notify.default_director_record(SLUG, registry, runtime_root=runtime)
    finally:
        launcher.load_project_config = saved
    check(isinstance(got, dict) and got.get("transaction") == TXN,
          f"default_director_record falls back to config_path when board_ui is absent: {got}")

    # A refused config (SystemExit) on one project must not kill a Bridge pass over the other projects.
    host = Host(tmp / "bridge-sysexit")
    for p, cfg in (("bad", tmp / "bad.json"), (SLUG, cfg_path)):
        (host.paths.registry_dir / f"{p}.json").write_text(json.dumps({"slug": p, "config_path": str(cfg)}))
        (host.paths.unit_dir / f"{p}-ticket-board.service").write_text("[Service]\n")
    real_bridge = user_notify.Bridge(
        host.paths,
        transport=host.transport,
        reader=lambda p, path: ({"available": True, "project": p, "latest": 0, "events": []}
                                if path.startswith("/api/user-events") else {}),
        reporter=lambda p, payload: None,
        address=lambda p: (9999, p.upper()),
        board_state=lambda p: "active",
        director_record=lambda p: user_notify.default_director_record(p, host.paths.registry_dir, runtime_root=runtime),
        live=lambda pid, st: False,
    )

    def load_or_refuse(slug: str, path: Path):
        if slug == "bad":
            raise SystemExit(2)
        return SimpleNamespace(run_as_user=me)

    launcher.load_project_config = load_or_refuse
    try:
        real_bridge.pass_once()
    finally:
        launcher.load_project_config = saved
    check(len(host.transport.sent) == 1 and host.transport.sent[0].title == f"{SLUG}: Director stopped",
          f"SystemExit on one project's config leaves other projects notified: {host.transport.sent}")


def main() -> int:
    for key in [k for k in os.environ if k.startswith(("TICKET_BOARD_", "PGU_TICKET_BOARD_"))]:
        os.environ.pop(key)
    for test in (test_the_bridge_tells_the_user, test_the_guest_answers_by_the_hosts_own_rule, test_the_guests_command_prints_one_line,
                 test_the_supervisor_asks_the_guest_every_minute, test_the_check_runs_as_root_through_the_guests_admin,
                 test_the_supervisors_run_asks, test_outcome_path_and_registry_without_board_ui):
        with tempfile.TemporaryDirectory(prefix="syrd1114.") as tmp:
            test(Path(tmp))
    print(f"vm_director_stopped_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
