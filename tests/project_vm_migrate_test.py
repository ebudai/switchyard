#!/usr/bin/env python3
"""SYRD-912: a tenant moves into its project VM and back; the copy left behind is archived and does not start.

- **The placement note** (`tenant_placement`): root's `placement` in the registry record; what it says, the refusal
  it gives, its writers.
- **Its readers:** `resume_tenant` (every start) refuses an archived copy; the host's bare launch opens an
  archived-to-VM tenant's VM window; SYRD-909's mint and SYRD-910's paste take that slug as the VM's.
- **The migration** (`switchyard-project-vm-migrate`), with stand-in sides: the copy out keeps everything, the copy
  in raises nothing (no xattrs, devices, setuid or outside ids); the guest's listing read as the copy leaves it; the
  board moved as rows into statements built from the host's catalog, never the guest's text; refusals when the
  schemas or tables differ, when a number is not one, for the wrong direction, port, release or an absent VM; the
  archive and its undoing; the accounts with the same ids.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import io
import json
import os
import shlex
import sys
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.dont_write_bytecode = True
sys.path[:0] = [str(SCRIPTS), str(ROOT)]
from scripts import paste_image, project_vm_report_credential as mint, tenant_placement  # noqa: E402
from scripts import project_vm_panes, switchyard_dispatch, team_launcher, tenant_suspension  # noqa: E402

loader = importlib.machinery.SourceFileLoader("migrate", str(SCRIPTS / "switchyard-project-vm-migrate"))
spec = importlib.util.spec_from_loader("migrate", loader)
migrate = importlib.util.module_from_spec(spec)
sys.modules["migrate"] = migrate  # its dataclasses look their module up while it loads
loader.exec_module(migrate)

CHECKS = 0
T = migrate.Tenant(slug="mig", owner="mig-agent", home="/home/mig-agent", repository="/srv/mig",
                   database="mig_ticket_board", port=25000, units=["mig-ticket-board.service"],
                   accounts=[("mig-agent", 1001, 1001, "/home/mig-agent", "/bin/bash", ["mig-agent"])],
                   groups=[("mig-agent", 1001)], clis=["codex"])
SSH = ["ssh", "-F", "/dev/null", "-p", "40022", "switchyard-vm@127.0.0.1"]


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


def registry(tmp: Path, slug: str = "mig", **extra) -> Path:
    path = tmp / f"{slug}.json"
    path.write_text(json.dumps({"schema": tenant_placement.REGISTRY_SCHEMA, "slug": slug, "name": slug, **extra}))
    return path


def refused(call, said: str) -> None:
    try:
        call()
    except migrate.MigrationRefusal as why:
        check(said in str(why), f"refused, saying {said!r}: {why}")
        return
    check(False, f"must be refused: {said}")


# --- the placement note ------------------------------------------------------------------------------------------


def test_root_notes_an_archived_copy_and_nothing_else_reads_as_one() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp_name:
        tmp = Path(tmp_name)
        path = registry(tmp, tenant_reports={"accepted": True})
        check(tenant_placement.moved_to("mig", tmp) == "" and tenant_placement.archived_refusal("mig", tmp) == "",
              "a tenant that runs here")
        check(tenant_placement.mark("mig", "vm", by="test", registry_dir=tmp) == "", "root marks it")
        held = json.loads(path.read_text())
        check(held["placement"]["state"] == "archived" and held["placement"]["moved_to"] == "vm"
              and held["tenant_reports"] == {"accepted": True}, f"the note, the record's other keys kept: {held}")
        refusal = tenant_placement.archived_refusal("mig", tmp)
        check(tenant_placement.moved_to("mig", tmp) == "vm" and "moved to its project VM" in refusal
              and "switchyard-project-vm-migrate to-host mig" in refusal, f"why it does not start: {refusal}")
        check(tenant_placement.mark("mig", "host", by="test", registry_dir=tmp) == ""
              and "to-vm mig" in tenant_placement.archived_refusal("mig", tmp), "the other way, its own way back")
        check(tenant_placement.clear("mig", registry_dir=tmp) == "" and tenant_placement.moved_to("mig", tmp) == ""
              and "placement" not in json.loads(path.read_text()), "cleared: it runs here again")
        check(tenant_placement.mark("mig", "mars", by="t", registry_dir=tmp) != "", "only vm or host")
        for odd in ({"state": "archived", "moved_to": "mars"}, {"state": "live", "moved_to": "vm"}, "archived"):
            path.write_text(json.dumps({"schema": tenant_placement.REGISTRY_SCHEMA, "slug": "mig", "placement": odd}))
            check(tenant_placement.moved_to("mig", tmp) == "", f"not a note: {odd!r}")
        check(tenant_placement.moved_to("../etc", tmp) == "" and tenant_placement.moved_to("nope", tmp) == "",
              "no record, or no slug")


def test_the_vms_listener_leaves_the_board_port_to_a_host_copy_that_runs() -> None:
    import project_vm_supervisor as supervisor  # as the supervisor imports its neighbours: from scripts/ itself

    class Listener:
        def __init__(self):
            self.server, self.binds, self.closes, self.counts, self.fallbacks = None, 0, 0, {}, 0

        def bind(self):
            self.binds += 1
            self.server = object()
            return ""

        def close(self):
            self.closes += 1
            self.server = None

    held = supervisor.Supervisor.__new__(supervisor.Supervisor)
    held.slug, held.listener, held.listen_next, held.record = "mig", Listener(), 0.0, {}
    held.board_port_owner = ""
    held.directory, held.info, held.guest_ready, held.tunnels = Path("/v"), {"slug": "mig"}, False, {}
    seen = []
    saved = os.environ.get("SWITCHYARD_PROJECT_REGISTRY_DIR")
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp_name, \
            Patched(supervisor, forward_argv=lambda d, i: ["ssh"]), \
            Patched(supervisor.Supervisor, tend_tunnel=lambda self, lane, argv, now: {"state": "up"},
                    tend_setup=lambda self, now: None):
        tmp = Path(tmp_name)
        os.environ["SWITCHYARD_PROJECT_REGISTRY_DIR"] = tmp_name
        try:
            for now, state in ((0.0, None), (10.0, "live"), (20.0, "archived"), (30.0, "live")):
                if state == "live":
                    registry(tmp)
                elif state == "archived":
                    registry(tmp, placement={"state": "archived", "moved_to": "vm", "at": "t", "by": "t"})
                held.tend_forward(now)
                seen.append((held.record["listen"]["state"], held.listener.server is not None))
        finally:
            if saved is None:
                os.environ.pop("SWITCHYARD_PROJECT_REGISTRY_DIR", None)
            else:
                os.environ["SWITCHYARD_PROJECT_REGISTRY_DIR"] = saved
    check(seen == [("up", True), ("yielded", False), ("up", True), ("yielded", False)],
          f"no host tenant: it listens; the host copy runs: it steps aside; moved to the VM: it listens again: {seen}")
    check(tenant_placement.runs_here("nope") is False, "no record, no tenant running here")


def test_an_archived_copy_never_starts() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp_name:
        tmp = Path(tmp_name)
        registry(tmp, placement={"state": "archived", "moved_to": "vm", "at": "x", "by": "y"})
        config = SimpleNamespace(project="mig")
        with Patched(team_launcher, DEFAULT_SWITCHYARD_REGISTRY_DIR=tmp), \
                Patched(team_launcher, ensure_staged_role_tooling=lambda *a, **k: check(False, "nothing staged")):
            os.environ.pop("SWITCHYARD_PROJECT_REGISTRY_DIR", None)
            problems = tenant_suspension.resume_tenant(config, config_path=tmp / "c.json")
        check(len(problems) == 1 and "archived" in problems[0] and "to-host mig" in problems[0],
              f"resume_tenant, which every start passes through, refuses first: {problems}")


def test_the_hosts_bare_launch_opens_a_moved_tenants_vm_window() -> None:
    opened = []
    entry = SimpleNamespace(slug="mig", config_path=Path("/srv/mig/c.json"))
    with Patched(team_launcher, _resolve_switchyard_project=lambda selection, **k: entry,
                 _load_switchyard_project_config_for_command=lambda *a, **k: check(False, "the archive is not loaded")), \
            Patched(tenant_placement, moved_to=lambda slug, registry_dir=None: "vm"), \
            Patched(project_vm_panes, vm_project=lambda slug: "switchyard-vm",
                    open_windows=lambda slug, **k: opened.append(slug) or 0):
        code = switchyard_dispatch.switchyard_main(["mig"])
    check(code == 0 and opened == ["mig"], f"its VM's window, not the archived copy: {code} {opened}")


def test_the_vm_checks_take_a_moved_tenant_as_the_vms() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp_name:
        tmp = Path(tmp_name)
        registry(tmp, placement={"state": "archived", "moved_to": "vm"})
        with Patched(team_launcher, DEFAULT_SWITCHYARD_REGISTRY_DIR=tmp):
            os.environ.pop("SWITCHYARD_PROJECT_REGISTRY_DIR", None)
            access = tmp / ".config" / "switchyard" / "desktop-access"
            access.mkdir(parents=True)
            (access / f"switchyard-desktop-4242-1001-mig.json").write_text("{}")
            check(paste_image.pane_handoff_offered("mig", uid=4242, home=tmp) is False,
                  "its archived host policy hands nothing over, though the policy file is there")
            registry(tmp)
            check(paste_image.pane_handoff_offered("mig", uid=4242, home=tmp) is True,
                  "a tenant that runs here: its policy does, as before")
            registry(tmp, placement={"state": "archived", "moved_to": "vm"})
        reasons = []
        with Patched(mint, vm_status_holder=lambda slug: os.getuid(), ROOT_UID=os.getuid(),
                     parent_secrets=lambda parent, directory: reasons.append(parent) or ("s", "k" * 43),
                     write_credential=lambda path, token, group: None):
            try:
                mint.mint("mig", "syrd", os.environ.get("USER") or __import__("pwd").getpwuid(os.getuid()).pw_name,
                          root=tmp, registry_dir=tmp, euid=os.getuid, print_func=lambda _s: None)
            except mint.MintRefusal as why:
                check(False, f"the mint refused a slug whose host record is archived-to-VM: {why}")
            check(reasons == ["syrd"], "the mint takes a slug whose host record is archived-to-VM")
            registry(tmp)
            try:
                mint.mint("mig", "syrd", __import__("pwd").getpwuid(os.getuid()).pw_name, root=tmp, registry_dir=tmp,
                          euid=os.getuid, print_func=lambda _s: None)
                check(False, "a live host tenant's slug")
            except mint.MintRefusal as why:
                check("is a tenant on this host" in str(why), why)


# --- the migration -----------------------------------------------------------------------------------------------


def test_the_copy_out_keeps_everything_and_the_copy_in_raises_nothing() -> None:
    out = migrate.rsync_argv(SSH, "/home/mig-agent", inbound=False, delete=True, t=T)
    check(out[:2] == ["rsync", "-aHAX"] and "--numeric-ids" not in out and "--delete" in out
          and out[-2:] == ["/home/mig-agent/", "switchyard-vm@127.0.0.1:/home/mig-agent/"]
          and "--rsync-path=sudo -n rsync" in out,
          f"out to the VM: everything, owners and ACL entries by name (boardsvc's uid differs there): {out}")
    back = migrate.rsync_argv(SSH, "/srv/mig", inbound=True, delete=False, t=T)
    check(back[:2] == ["rsync", "-aH"] and not any(a in back for a in ("-aHA", "-aHAX", "-A", "-X", "--acls"))
          and not any(a.startswith("--exclude-from") for a in back) and "--no-D" in back and "--chmod=u-s,g-s" in back
          and "--usermap=1001:1001,*:1001" in back and "--groupmap=1001:1001,*:1001" in back and "--delete" not in back
          and back[-2:] == ["switchyard-vm@127.0.0.1:/srv/mig/", "/srv/mig/"],
          f"in from the VM: no ACLs, xattrs, devices, setuid, nor any outside id: {back}")
    kept = migrate.rsync_argv(SSH, "/srv/mig", inbound=True, delete=True, t=T, keep="/tmp/k")
    check("--exclude-from=/tmp/k" in kept, f"what the host holds under other owners stays as it is: {kept}")
    check("--exclude-from=/tmp/k" not in migrate.rsync_argv(SSH, "/srv/mig", inbound=False, delete=True, t=T),
          "out to the VM, nothing is left out")
    check(back[back.index("-e") + 1] == shlex.join(SSH[:-1]), "over the VM's own pinned ssh")
    for entry, wanted in (("1001 1001 755 f evil -> ", "1001 1001 755 f evil -> "),
                          ("0 0 4755 f evil-suid -> ", "1001 1001 755 f evil-suid -> "),
                          ("4242 4242 2755 d shared -> ", "1001 1001 755 d shared -> "),
                          ("1001 1001 644 c tty -> ", None), ("1001 1001 644 p fifo -> ", None),
                          ("1001 1001 777 l link -> /etc/shadow", "1001 1001 777 l link -> /etc/shadow")):
        check(migrate.normalized(entry, T) == wanted, f"{entry!r} arrives as {wanted!r}")


class Side(migrate.Side):
    """A side whose scripts are answered from a table, every script kept."""

    def __init__(self, name: str, answers: list[tuple[str, bytes]]) -> None:
        self.name, self.answers, self.scripts, self.inputs = name, answers, [], []

    def run(self, script, *, input=None, timeout=None):
        self.scripts.append(script)
        self.inputs.append(input)
        for needle, answer in self.answers:
            if needle in script:
                return SimpleNamespace(returncode=0, stdout=answer, stderr=b"")
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")


CATALOG = b"ticket_board|tickets|id,title\nticket_board|ticket_comments|id,ticket_id,text\n"
EVIL = b"1,MIG-1,\"x'); COPY (SELECT 1) TO PROGRAM 'touch /tmp/pwned'; --\"\n\\.\nDROP TABLE x;\n"


def board_side(name: str, *, migrations: bytes = b"v1|\nv2|\n", catalog: bytes = CATALOG, last: bytes = b"7|t\n"):
    return Side(name, [("getent passwd postgres", b"/var/lib/postgres\n"), ("schema_migrations", migrations), ("string_agg(a.attname", catalog),
                       ("c.relnamespace\nWHERE", b"ticket_board|tickets_seq\n"), ("last_value", last),
                       ("ticket_comments\" (\"id\"", EVIL), ("TO STDOUT", b"1,hello\n"),
                       ("UNION ALL", b"ticket_board.tickets|1\nticket_board.ticket_comments|1\n")])


def test_the_board_moves_as_rows_into_statements_this_side_builds() -> None:
    host, guest = board_side("host"), board_side("VM")
    with Patched(migrate, STAGING=Path("/tmp")):
        result = migrate.carry_board(guest, host, T, host=host)
    check(result == {"ticket_board.tickets": 1, "ticket_board.ticket_comments": 1}, f"the counts after: {result}")
    loads = [i for s, i in zip(host.scripts, host.inputs) if "psql -X -q -1" in s]
    check(len(loads) == 1, f"one load, in one transaction: {host.scripts}")
    sql = loads[0].decode()
    check(sql.startswith("SET session_replication_role = replica;") and
          'TRUNCATE "ticket_board"."tickets", "ticket_board"."ticket_comments";' in sql
          and "COPY \"ticket_board\".\"ticket_comments\" (\"id\", \"ticket_id\", \"text\") FROM "
              "'/var/lib/postgres/switchyard-migrate-load/1.csv' WITH (FORMAT csv);" in sql
          and "SELECT setval('\"ticket_board\".\"tickets_seq\"', 7, true);" in sql,
          f"truncate, server-side COPY from files, sequences from numbers: {sql}")
    check("PROGRAM" not in sql and "DROP" not in sql and "pwned" not in sql,
          "nothing the guest sent is in what runs here: its rows stay in the files")
    tarred = [i for s, i in zip(host.scripts, host.inputs) if "tar -C /var/lib/postgres/switchyard-migrate-load -xf -" in s]
    check(tarred and b"TO PROGRAM" in tarred[0], "the rows go over as data, to a directory postgres reads")
    check(any("SELECT name FROM ticket_board.schema_migrations ORDER BY 1" in s for s in host.scripts)
          and not any("SELECT * FROM ticket_board.schema_migrations" in s for s in host.scripts),
          "migrations compared by name: when each was applied differs between boards made apart")
    check(not any("TO STDOUT" in s for s in host.scripts) and any("TO STDOUT" in s for s in guest.scripts),
          "rows are read on the source and only loaded here")
    refused(lambda: migrate.carry_board(board_side("VM", migrations=b"v1|\n"), board_side("host"), T, host=host),
            "schema differs")
    refused(lambda: migrate.carry_board(board_side("VM", catalog=CATALOG + b"ticket_board|evil|id\n"),
                                        board_side("host"), T, host=host), "tables differ")
    with Patched(migrate, STAGING=Path("/tmp")):
        refused(lambda: migrate.carry_board(board_side("VM", last=b"7; DROP|t\n"), board_side("host"), T, host=host),
                "has no sequence value")


def test_the_checks_read_both_copies_alike() -> None:
    listing = b"1001\x001001"  # placeholder replaced below
    out_listing = "1001 1001 755 f a -> \x000 0 4755 f evil -> \x001001 1001 644 c tty -> \x00".encode()
    in_listing = "1001 1001 755 f a -> \x001001 1001 755 f evil -> \x00".encode()
    guest = Side("VM", [("find . -printf", out_listing), ("xargs -0 -r sha256sum", b"c" * 64 + b"\n")])
    host = Side("host", [("find . -printf", in_listing), ("xargs -0 -r sha256sum", b"c" * 64 + b"\n")])
    check(migrate.fingerprint(guest, "/home/mig-agent", t=T) == migrate.fingerprint(host, "/home/mig-agent"),
          "coming back, the guest's listing as the copy leaves it equals the host's")
    check(migrate.fingerprint(guest, "/home/mig-agent") != migrate.fingerprint(host, "/home/mig-agent"),
          "read raw, it would not: the folding is what makes them equal")
    del listing
    skipped = Side("host", [("find . -printf", "1001 1001 755 f a -> \x000 0 644 f .switchyard/x -> \x00".encode()),
                            ("xargs -0 -r sha256sum", f"{'c' * 64}  a\x00{'d' * 64}  .switchyard/x\x00".encode())])
    alone = Side("host", [("find . -printf", "1001 1001 755 f a -> \x00".encode()),
                          ("xargs -0 -r sha256sum", f"{'c' * 64}  a\x00".encode())])
    check(migrate.fingerprint(skipped, "/srv/mig", skip=[".switchyard/x"]) == migrate.fingerprint(alone, "/srv/mig")
          and migrate.fingerprint(skipped, "/srv/mig") != migrate.fingerprint(alone, "/srv/mig"),
          "what an inbound copy leaves as it is is not compared, in the listing or the contents")
    migrate.fingerprint(alone, "/srv/mig", names=True)
    migrate.fingerprint(alone, "/srv/mig")
    check("'%u %g %m" in alone.scripts[-4] and "'%U %G %m" in alone.scripts[-2],
          f"out to the VM owners are compared by name, coming back by id: {alone.scripts}")


def test_the_host_keeps_its_own_paths_and_acls_coming_back() -> None:
    host = Side("host", [("find . -mindepth 1", b".switchyard/provision/a.service\x00odd [*]?\x00"),
                         ("getfacl", DUMP)])
    keep = migrate.foreign_paths(host, T)
    check(keep["/srv/mig"] == [".switchyard/provision/a.service", "odd [*]?"]
          and "! -uid 1001" in host.scripts[0] and "! -gid 1001" in host.scripts[0],
          f"the paths the host holds under owners not the tenant's: {keep}")
    rules = []
    def run(argv, capture_output):
        rule = next((a.split("=", 1)[1] for a in argv if a.startswith("--exclude-from=")), "")
        rules.append(Path(rule).read_text() if rule else "")
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
    migrate.copy_files(SSH, T, inbound=True, delete=True, run=run, keep=keep)
    check("/.switchyard/provision/a.service\n/odd \\[\\*]\\?\n" in rules,
          f"anchored and with wildcards escaped, so only those paths are left out: {rules}")
    rules.clear()
    migrate.copy_files(SSH, T, inbound=False, delete=True, run=run, keep=keep)
    check(rules == ["", ""], f"out to the VM nothing is left out: {rules}")
    found = migrate.acl_entries(DUMP.decode())
    check(found == [("/home/mig-agent", ["user:965:--x", "mask::--x"], []),
                    ("/home/mig-agent/a b", ["user:965:r-x", "mask::r-x"], ["user:965:rwx", "mask::rwx"])],
          f"named entries only, access and default apart, octal escapes undone: {found}")
    two = migrate.Tenant(**{**vars(T), "accounts": [*T.accounts, ("mig-main", 1002, 1001, "/home/mig-main",
                                                                    "/bin/bash", ["mig-agent"])]})
    missed = migrate.acl_restore(host, DUMP.decode(), two)
    restores = [(s, i) for s, i in zip(host.scripts, host.inputs) if i and b"setfacl" in i]
    check([s for s, _i in restores] == ["cd / && runuser -u mig-agent -- bash -s",
                                       "cd / && runuser -u mig-main -- bash -s"]
          and not any("setfacl" in s for s in host.scripts),
          f"set as each tenant account, the owner first, never as root, on standard input: {host.scripts}")
    check(missed == [], f"read back afterwards: every path's entries are back: {missed}")
    script = restores[0][1].decode()
    check("setfacl -P -n -m user:965:--x,mask::--x -- /home/mig-agent" in script
          and "setfacl -P -n -d -m user:965:rwx,mask::rwx -- '/home/mig-agent/a b'" in script
          and "user::" not in script and "other::" not in script,
          f"put back by number, as root had them, modes left as the copy brought them: {script}")


def test_a_guest_link_never_carries_the_hosts_acls_out_of_the_tree() -> None:
    """Audit's case, on a real file system: a directory the host's ACLs name, swapped in the guest for a link to a
    directory outside the tenant (root's), gets nothing set through it. The setfacl runs as a non-root account, as
    the tenant's do, so the kernel refuses it there; the path is said, and an ACL'd sibling is put back."""
    import subprocess
    outside = Path("/usr/share/doc")
    if not outside.is_dir() or outside.stat().st_uid != 0 or os.geteuid() == 0:
        check(True, "needs a root-owned /usr/share/doc and a non-root run")
        return
    before = subprocess.run(["getfacl", "-p", "-n", str(outside)], capture_output=True, text=True).stdout

    class Local(migrate.Side):
        name = "host"

        def run(self, script, *, input=None, timeout=None):
            # `runuser -u <account> --` stands for the tenant's own account: this run's, which is not root either.
            script = script.replace("cd / && runuser -u mig-agent -- bash -s", "bash -s")
            if "runuser -u" in script:
                return SimpleNamespace(returncode=1, stdout=b"", stderr=b"")
            return subprocess.run(["bash", "-c", script], input=input, capture_output=True, timeout=timeout)

    with tempfile.TemporaryDirectory(dir="/tmp") as tmp_name:
        tmp = Path(tmp_name)
        home, srv = tmp / "home", tmp / "srv"
        (home / "share" / "doc").mkdir(parents=True)
        (home / "kept").mkdir()
        srv.mkdir()
        for path in (home / "share" / "doc", home / "kept"):
            subprocess.run(["setfacl", "-m", "u:65534:rwx", str(path)], check=True)
            subprocess.run(["setfacl", "-d", "-m", "u:65534:rwx", str(path)], check=True)
        t = migrate.Tenant(**{**vars(T), "home": str(home), "repository": str(srv)})
        side = Local()
        snapshot = migrate.acl_snapshot(side, t)
        check(f"# file: {home}/share/doc" in snapshot, f"the host's ACLs, read before the copy: {snapshot[:300]}")
        # What the inbound copy leaves when the guest swapped `share` for a link out of the tree:
        subprocess.run(["rm", "-rf", str(home / "share")], check=True)
        (home / "share").symlink_to("/usr/share")
        subprocess.run(["setfacl", "-b", "-k", str(home / "kept")], check=True)
        missed = migrate.acl_restore(side, snapshot, t)
        after = subprocess.run(["getfacl", "-p", "-n", str(outside)], capture_output=True, text=True).stdout
        check(after == before and "65534" not in after, f"the directory outside is as it was: {after}")
        check(missed == [f"{home}/share/doc"], f"the path that became a link is said: {missed}")
        kept = subprocess.run(["getfacl", "-p", "-n", str(home / "kept")], capture_output=True, text=True).stdout
        check("user:65534:rwx" in kept and "default:user:65534:rwx" in kept, f"a path still in the tree is back: {kept}")


DUMP = (b"# file: /home/mig-agent\n# owner: 1001\n# group: 1001\nuser::rwx\nuser:965:--x\ngroup::---\nmask::--x\n"
        b"other::---\n\n# file: /home/mig-agent/a\\040b\n# owner: 1001\nuser::rwx\nuser:965:r-x\t#effective:r-x\n"
        b"group::r-x\nmask::r-x\nother::r-x\ndefault:user::rwx\ndefault:user:965:rwx\ndefault:group::r-x\n"
        b"default:mask::rwx\ndefault:other::r-x\n\n")


def test_the_other_copy_is_archived_only_after_this_one_started() -> None:
    class Failing(Side):
        def run(self, script, *, input=None, timeout=None):
            self.scripts.append(script)
            return SimpleNamespace(returncode=1, stdout=b"board never answered", stderr=b"")
    side = Failing("VM", [])
    refused(lambda: migrate.start(side, "mig"), "did not start on the VM")
    check("set -o pipefail" in side.scripts[-1], f"the start's own status, not tail's: {side.scripts[-1]}")
    check("started" in migrate.start(Side("VM", [("start mig", b"started")]), "mig"), "a start that worked")


def test_wrong_moves_are_refused_before_anything_is_touched() -> None:
    answering = SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    class Quiet(migrate.Side):
        def __init__(self, ssh=None, release="r1", answers=True):
            self.ssh, self.release_name, self.answers, self.name = ssh, release, answers, "VM"

        def run(self, script, *, input=None, timeout=None):
            if script == "true":
                return SimpleNamespace(returncode=0 if self.answers else 255, stdout=b"", stderr=b"")
            return answering

    def attempt(direction, *, here="live", there="none", port=25000, host_release="r1", guest_release="r1",
                answers=True):
        releases = {"host": host_release, "VM": guest_release}
        with Patched(migrate, tenant=lambda slug: T, vm=lambda slug: (Path("/v/vms/mig"), {"slug": "mig",
                     "ssh_port": 40022, "board_port": port}), guest_ssh=lambda d, i: SSH,
                     Guest=lambda ssh: Quiet(ssh, answers=answers), release=lambda side: releases[side.name],
                     local_state=lambda slug: here, guest_state=lambda guest, slug: there,
                     lacking_clis=lambda *_a: []):
            return migrate.preflight("mig", direction, lambda _s: None)

    attempt("to-vm")
    attempt("to-vm", there="archived")
    attempt("to-host", here="archived", there="live")
    refused(lambda: attempt("to-vm", port=26000), "must be the same port")
    refused(lambda: attempt("to-vm", guest_release="r2"), "the release differs")
    refused(lambda: attempt("to-vm", guest_release=""), "the release differs")
    refused(lambda: attempt("to-vm", answers=False), "does not answer")
    refused(lambda: attempt("to-vm", here="archived"), "to-vm takes a tenant live on the host")
    try:
        attempt("to-vm", there="live")  # an earlier move that did not finish: the host copy is still the live one
    except migrate.MigrationRefusal as why:
        check(False, f"to-vm takes up a move that did not finish: {why}")
    refused(lambda: attempt("to-host", here="live", there="live"), "onto its archived host copy")
    refused(lambda: attempt("to-host", here="none", there="live"), "is not moved onto a host")
    refused(lambda: attempt("to-host", here="archived", there="archived"), "to-host takes a tenant live in the VM")


HOMED = migrate.Tenant(**{**vars(T), "repository": "/home/mig-agent/Projects/mig"})


def test_syrd990_a_repository_inside_the_home_is_carried_with_it_once() -> None:
    """sapi's repository is /home/sapi-agent/Projects/stellaris_api: the move refused it for not being under /srv.
    Inside the carried home it goes with the home -- one root copied, hashed, ACL'd and archived -- and /srv/<slug>
    is as before. Anything else is still refused, saying why."""
    import grp
    import pwd

    def found(repository: str, home: str = "/home/mig-agent") -> migrate.Tenant:
        plan = SimpleNamespace(data={"project": "mig", "owner_user": "mig-agent", "owner_home": home, "port": 25000,
                                     "board_unit": "mig-ticket-board.service"})
        config = SimpleNamespace(run_as_user="mig-agent", roles=[], repository=repository)
        user = SimpleNamespace(pw_uid=1001, pw_gid=1001, pw_dir=home, pw_shell="/bin/bash")
        with Patched(team_launcher, read_plan_no_follow=lambda *_a, **_k: (plan, ""),
                     privileged_baseline_plan_path=lambda slug: Path("/nowhere"),
                     _registry_project_entries=lambda: [SimpleNamespace(slug="mig", config_path=Path("/c.json"))],
                     root_recorded_owner=lambda *_a: ("mig-agent", ""), load_project_config=lambda *_a: config), \
                Patched(pwd, getpwnam=lambda name: user), \
                Patched(grp, getgrgid=lambda gid: SimpleNamespace(gr_name="mig-agent", gr_gid=gid),
                        getgrnam=lambda name: (_ for _ in ()).throw(KeyError(name))), \
                Patched(migrate.subprocess, run=lambda *_a, **_k: SimpleNamespace(stdout="mig-agent\n")):
            return migrate.tenant("mig")

    homed = found("/home/mig-agent/Projects/mig")
    check(homed.repository == "/home/mig-agent/Projects/mig" and homed.repository_in_home
          and homed.paths == ["/home/mig-agent"], f"a repository inside the home: the home alone is carried: {homed}")
    check(found("/home/mig-agent").paths == ["/home/mig-agent"], "the home itself as the repository: the home, once")
    srv = found("/srv/mig")
    check(srv.paths == ["/home/mig-agent", "/srv/mig"] and not srv.repository_in_home,
          f"/srv/<slug> is carried as before, a root of its own: {srv.paths}")
    for odd in ("/opt/mig", "/home/other-agent/mig", "/home/mig-agent-evil/mig", "/home"):
        refused(lambda: found(odd), "is neither under /srv nor inside its owner's home /home/mig-agent")
    with tempfile.TemporaryDirectory(prefix="syrd990.") as raw:
        # A home reached through a link (/home -> /var/home, say): the repository resolves to the real path.
        (Path(raw) / "real" / "Projects" / "mig").mkdir(parents=True)
        (Path(raw) / "link").symlink_to(Path(raw) / "real")
        try:
            linked = found(f"{raw}/link/Projects/mig", home=f"{raw}/link")
        except migrate.MigrationRefusal as why:
            linked = why
        check(not isinstance(linked, Exception) and linked.repository == f"{raw}/real/Projects/mig" and linked.paths == [f"{raw}/link"],
              f"a home behind a link still carries the repository resolved inside it, once: {linked}")

    # check: what it sizes, and what it says it carries.
    said, sized = [], []

    class Quiet(migrate.Side):
        def __init__(self, name):
            self.name, self.ssh = name, SSH

        def run(self, script, *, input=None, timeout=None):
            if "du -s" in script:
                sized.append(script)
            return SimpleNamespace(returncode=0, stdout=b"1\n", stderr=b"")

    with Patched(migrate, tenant=lambda slug: migrate.Tenant(**vars(HOMED)), origin=lambda t: None,
                 vm=lambda slug: (Path("/v/vms/mig"), {"slug": "mig", "ssh_port": 40022, "board_port": 25000}),
                 guest_ssh=lambda d, i: SSH, Guest=lambda ssh: Quiet("VM"), Host=lambda: Quiet("host"),
                 release=lambda side: "r1", local_state=lambda slug: "live", guest_state=lambda guest, slug: "none",
                 lacking_clis=lambda *_a: []):
        check(migrate.check("mig", said.append) == 0, f"check passes: {said}")
    check(len(sized) == 1 and " /home/mig-agent " in f" {sized[0].split('|')[0]} " and "Projects" not in sized[0],
          f"it sizes the home once, not the repository again: {sized}")
    check(any("/home/mig-agent (its repository /home/mig-agent/Projects/mig with it)" in line for line in said),
          f"and says the repository goes with the home: {said}")

    # to-vm and to-host, through the real copy, checks, foreign paths and ACLs: each root once, never the repository.
    real_copy = migrate.copy_files
    for direction in ("to-vm", "to-host"):
        rsynced, hashed, scripts = [], [], []

        def rsync(argv, **_k):
            rsynced.append(argv[-1] if direction == "to-host" else argv[-2])
            return SimpleNamespace(returncode=0, stderr=b"")

        def side(name):
            return SimpleNamespace(name=name, ssh=SSH, sh=lambda script, **_k: scripts.append(script) or "")

        host, guest = side("host"), side("VM")
        nothing = lambda *_a, **_k: None  # noqa: E731
        with Patched(migrate, preflight=lambda slug, d, say, **_k: (migrate.Tenant(**vars(HOMED)), host, guest, [],
                                                                    "live" if direction == "to-host" else "archived"),
                     copy_files=lambda ssh, t, **k: real_copy(ssh, t, run=rsync, **k),
                     fingerprint=lambda s, path, **_k: hashed.append((s.name, path)) or ["i", "c"],
                     catalog=lambda *_a: [], counts=lambda *_a: {}, migrations=lambda *_a: "",
                     carry_board=nothing, copy_origin=nothing, serve_origin=nothing, unserve_origin=nothing,
                     stop=nothing, start=lambda *_a: "ok", archive=nothing, unarchive=nothing, port_freed=nothing,
                     ensure_accounts=nothing, lacking_clis=lambda *_a: [], ready=lambda *_a: (True, []),
                     root_grant=nothing):
            (migrate.to_vm if direction == "to-vm" else migrate.to_host)("mig", lambda _s: None)
        check(rsynced == ["/home/mig-agent/", "/home/mig-agent/"]
              and sorted(hashed) == [("VM", "/home/mig-agent"), ("host", "/home/mig-agent")],
              f"{direction}: the home copied once per pass and compared once, the repository never as its own root: "
              f"{rsynced} {hashed}")
        if direction == "to-host":
            listed = [s for s in scripts if s.startswith(("cd ", "getfacl"))]
            check(len(listed) == 2 and all("Projects" not in s for s in listed)
                  and listed[0].startswith("cd /home/mig-agent &&") and listed[1].split(" 2>")[0].endswith(
                      " /home/mig-agent"),
                  f"to-host: the host's own paths and ACLs read from the home once, not the repository again: {listed}")


def test_nothing_of_the_destination_runs_until_its_copy_is_checked() -> None:
    def flow(direction, there, problems=()):
        steps = []
        def step(name, result=None):
            def record(*args, **kwargs):
                side = next((a.name for a in args if isinstance(a, SimpleNamespace)), "")
                steps.append(f"{name}:{side}" if side else name)
                return result
            return record
        host = SimpleNamespace(name="host", sh=lambda script, **_k: steps.append(f"sh:{script.split()[-2:]}"))
        guest = SimpleNamespace(name="VM", ssh=SSH)
        with Patched(migrate, preflight=lambda slug, d, say, **_k: (T, host, guest, [], there),
                     foreign_paths=step("foreign", {}), acl_snapshot=step("acls", ""), copy_files=step("copy"),
                     stop=step("stop"), acl_restore=step("restore"), carry_board=step("board"),
                     verify=step("verify", list(problems)), unarchive=step("unarchive"), start=step("start", "ok"),
                     archive=step("archive"), ensure_accounts=step("accounts"), lacking_clis=step("clis", []),
                     carry_provision_record=step("record"), provision_in_vm=step("provision"),
                     port_freed=step("port"), copy_origin=step("origin"), serve_origin=step("serve"),
                     unserve_origin=step("unserve"), quiesce=step("quiet"), ready=step("ready", (True, [])),
                     root_grant=step("grant"), carry_commercial=step("commercial")):
            try:
                (migrate.to_vm if direction == "to-vm" else migrate.to_host)("mig", lambda _s: None)
            except migrate.MigrationRefusal:
                steps.append("refused")
        return steps
    def verified(steps):
        return next(i for i, s in enumerate(steps) if s.startswith("verify"))
    back = flow("to-host", "live")
    check(back.index("unarchive:host") > verified(back)
          and back[back.index("unarchive:host") - 1:] == ["unserve:host", "unarchive:host", "sh:['_clear', 'mig']",
                                                          "commercial:VM", "port", "start:host", "archive:VM"]  # SYRD-1092
          and [s for s in back if s.startswith("origin")] == ["origin:VM", "origin:VM"]
          and back.index("origin:VM") < back.index("stop:VM") < verified(back),
          f"to-host: the host copy is unlocked and lingering only once the copy is checked, its mark cleared so the "
          f"VM's listener steps aside, and started once the port is free: {back}")
    again = flow("to-vm", "archived")
    check(again.index("unarchive:VM") > verified(again)
          and again[again.index("unarchive:VM"):again.index("unarchive:VM") + 4] == ["unarchive:VM", "serve:host",
                                                                                     "commercial:host",  # SYRD-1092
                                                                                     "start:VM"]
          and again.count("origin:VM") == 2
          and again[-1] == "archive:host", f"to-vm again: the same in the VM: {again}")
    first = flow("to-vm", "none")
    check(first.index("unarchive:VM") > verified(first) and first[-2:] == ["start:VM", "archive:host"],
          f"a first move too: made ready to run only after the check: {first}")
    taken_up = flow("to-vm", "live")
    check(taken_up.index("unarchive:VM") > verified(taken_up) and taken_up[-2:] == ["start:VM", "archive:host"],
          f"an unfinished move taken up: the VM's copy made ready to run, after the check: {taken_up}")
    for direction, there, again in (("to-host", "live", "start:VM"), ("to-vm", "archived", "start:host")):
        failed = flow(direction, there, problems=["rows differ"])
        # SYRD-995: and the copy that ran, stopped for the move, runs again.
        check(failed[-2:] == [again, "refused"]
              and not any(s.startswith(("unarchive", "archive", "serve", "unserve")) for s in failed)
              and [s for s in failed if s.startswith("start")] == [again],
              f"{direction}: copies that differ leave both copies as they are, the one that ran started again: "
              f"{failed}")


def test_the_host_waits_for_its_board_port() -> None:
    answers = iter([False, False, True])
    migrate.port_freed(21527, pause=0, bind=lambda: next(answers))
    check(next(answers, "spent") == "spent", "it waits until the port can be bound, and no longer")
    refused(lambda: migrate.port_freed(21527, attempts=3, pause=0, bind=lambda: False), "is still held")


def test_the_vms_copy_of_roots_record_names_the_vms_admin_as_controller() -> None:
    import subprocess
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp_name:
        root = Path(tmp_name) / "provision"
        (root / "mig").mkdir(parents=True)
        plan = root / "mig" / "plan.json"
        plan.write_text(json.dumps({"project": "mig", "control_user": "operator", "port": 21527}))
        guest = Side("VM", [])
        guest.ssh = SSH
        with Patched(migrate, PROVISION_ROOT=root):
            migrate.carry_provision_record(guest, T)
        check(b"mig/plan.json" in guest.inputs[0] and b'"operator"' in guest.inputs[0],
              "root's record goes over as it is")
        script = guest.scripts[-1]
        check(script.endswith(f"{root}/mig/plan.json switchyard-vm"), f"rewritten for the VM's admin: {script}")
        argv = shlex.split(script)
        subprocess.run([sys.executable, *argv[1:]], check=True)
        rewritten = json.loads(plan.read_text())
        check(rewritten == {"project": "mig", "control_user": "switchyard-vm", "port": 21527}
              and oct(plan.stat().st_mode & 0o777) == "0o600",
              f"only control_user changes, and the record stays root's alone: {rewritten}")
        guest.ssh = [*SSH[:-1], "odd name@127.0.0.1"]
        with Patched(migrate, PROVISION_ROOT=root):
            refused(lambda: migrate.carry_provision_record(guest, T), "not a plain name")


def test_root_registers_a_tenant_whose_repository_is_the_one_it_provisioned() -> None:
    from scripts.tenant_config_records import tenant_config_conflicts
    plan = SimpleNamespace(project="mig", owner_user="mig-agent", owner_home="/home/mig-agent", ticket_prefix="MIG",
                           socket_path="/run/mig/s.sock", port=21527, caller_roles=["main"],
                           project_repository="/srv/mig")
    def config(repository, session_dir="/home/mig-agent/.switchyard"):
        return SimpleNamespace(project="mig", run_as_user="mig-agent", ticket_prefix="MIG",
                               board_socket="/run/mig/s.sock", board_url="http://127.0.0.1:21527",
                               repository=Path(repository), session_dir=Path(session_dir),
                               roles=[SimpleNamespace(role="main")])
    check(tenant_config_conflicts(plan, config("/srv/mig")) == [] and
          tenant_config_conflicts(plan, config("/srv/mig/sub")) == [],
          "the repository root's own plan records (/srv/<slug>, where `switchyard new` puts it) is not a conflict")
    for odd in ("/srv/other", "/srv/mig/../other", "/srv/mig-evil"):
        check(any(c.startswith("repository:") for c in tenant_config_conflicts(plan, config(odd))),
              f"anything else outside the owner's home still is: {odd}")
    check(any(c.startswith("session_dir:") for c in tenant_config_conflicts(plan, config("/srv/mig", "/srv/mig/s"))),
          "only the repository: a session store under it is still outside the owner's home")
    check(any(c.startswith("repository:") for c in tenant_config_conflicts(
        SimpleNamespace(**{**vars(plan), "project_repository": ""}), config("/srv/mig"))),
          "with no repository in root's plan, nothing is exempt")


def test_a_bare_origin_on_the_host_moves_with_its_tenant() -> None:
    import subprocess
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp_name:
        tmp = Path(tmp_name)
        bare = tmp / "git" / "mig.git"
        subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
        conf = tmp / "config"
        def pointing(url, t=T):
            conf.write_text(f'[remote "origin"]\n\turl = {url}\n')
            return migrate.origin(t, conf)
        found = pointing(str(bare))
        check(found == migrate.Origin(str(bare), os.getuid(), os.getgid()) and found.name == "mig.git"
              and found.url(29418) == "git://127.0.0.1:29418/mig.git", f"a bare repository on this host: {found}")
        check(pointing(f"file://{bare}") == found, "a file:// URL is the same path")
        for url in ("git@github.com:x/y.git", "https://example.org/y.git", "../relative.git"):
            check(pointing(url) is None, f"not moved: {url} (a network remote, or not a path)")
        carrying = migrate.Tenant(**{**vars(T), "home": str(tmp / "git")})
        try:
            check(pointing(str(bare), carrying) is None, "an origin inside what is carried is carried with it already")
        except migrate.MigrationRefusal as why:
            check(False, f"an origin inside what is carried: {why}")
        conf.write_text("[core]\n\tbare = false\n")
        check(migrate.origin(T, conf) is None, "no origin at all")
        (tmp / "work" / ".git").mkdir(parents=True)
        refused(lambda: pointing(str(tmp / "work")), "is not a bare repository")
        refused(lambda: pointing(str(tmp / "nothing.git")), "is not a bare repository")
        with_origin = migrate.Tenant(**{**vars(T), "origin": found})
        check(migrate.origin_port(with_origin, {"forward_ports": [29418]}) == 29418, "the VM's only forwarded port")
        check(migrate.origin_port(with_origin, {"forward_ports": [29418, 8080]}, 8080) == 8080, "or the one named")
        refused(lambda: migrate.origin_port(with_origin, {"forward_ports": []}), "--forward-port N")
        refused(lambda: migrate.origin_port(with_origin, {"forward_ports": [1, 2]}), "--origin-port")
        refused(lambda: migrate.origin_port(with_origin, {"forward_ports": [1]}, 2), "is not a port")
        with_origin.origin_port = 29418
        unit = migrate.origin_unit(with_origin)
        check("User=mig-agent\n" in unit and f"--listen=127.0.0.1 --port=29418 --export-all --base-path={bare.parent} "
              f"{bare}\n" in unit and "receive-pack" not in unit,
              f"served read-only, that repository alone, on the guest's loopback, as its owner: {unit}")
        guest = Side("VM", [])
        guest.ssh = SSH
        argvs = []
        def run(argv, capture_output):
            argvs.append(argv)
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
        migrate.copy_origin(guest, with_origin, inbound=False, run=run)
        out = argvs[-1]
        check(guest.scripts[0] == f"install -d -m 0755 {bare.parent}" and out[:2] == ["rsync", "-aHAX"]
              and out[-2:] == [f"{bare}/", f"switchyard-vm@127.0.0.1:{bare}/"]
              and guest.scripts[-1] == f"chown -R 1001:1001 {bare}",
              f"out: as it is, then the tenant's in its VM: {guest.scripts} {out}")
        migrate.copy_origin(guest, with_origin, inbound=True, run=run)
        back = argvs[-1]
        check(back[:8] == ["rsync", "--exclude=/config", "--exclude=/hooks/", "--exclude=/description",
                           "--exclude=/commondir", "--exclude=/objects/info/alternates",
                           "--exclude=/objects/info/http-alternates", "-aH"]
              and f"--usermap=*:{os.getuid()}" in back and f"--groupmap=*:{os.getgid()}" in back
              and "--chmod=u-s,g-s" in back and "--no-D" in back and "-aHAX" not in back,
              f"back: sanitized, onto the host copy's own owner, its own config and hooks kept, nothing git would "
          f"follow out of it (commondir, alternates): {back}")
        reads = Side("host", [])
        migrate.origin_refs(reads, with_origin, "mig-agent")
        check(reads.scripts[-1].startswith("cd / && runuser -u mig-agent -- env GIT_CONFIG_NOSYSTEM=1 "
                                           "GIT_CONFIG_GLOBAL=/dev/null git --git-dir=")
              and "safe.directory" not in reads.scripts[-1],
              f"its refs read as its owner, with no system or global config, never as root: {reads.scripts[-1]}")
        check(found.reader(True, with_origin) == __import__("pwd").getpwuid(os.getuid()).pw_name
              and found.reader(False, with_origin) == "mig-agent",
              "the host copy's own owner reads it there; the tenant's owner in the VM")
        host = Side("host", [])
        migrate.serve_origin(host, guest, with_origin)
        check("systemctl enable --now switchyard-origin-mig.service" in guest.scripts[-1]
              and guest.inputs[-1] == unit.encode(), f"the VM serves it: {guest.scripts[-1]}")
        key = "url.git://127.0.0.1:29418/mig.git.insteadOf"
        check(f"git config --system --add {key} {bare}" in host.scripts[-1]
              and f"git config --system --add {key} file://{bare}" in host.scripts[-1],
              f"the host's git goes there for its path, so clones on the host go on fetching: {host.scripts[-1]}")
        migrate.unserve_origin(host, guest, with_origin)
        check("systemctl disable --now switchyard-origin-mig.service" in guest.scripts[-1]
              and f"git config --system --unset-all {key}" in host.scripts[-1], "and back: off, and the path is local")
        migrate.copy_origin(guest, T, inbound=True, run=lambda *a, **k: check(False, "no origin, no copy"))
        migrate.serve_origin(host, guest, T)
        check(host.scripts[-1].startswith("git config --system --unset-all"), "no origin: nothing served")
        differing = SimpleNamespace(name="x", sh=lambda script, **_k: "a refs/heads/main\n")
        other = SimpleNamespace(name="y", sh=lambda script, **_k: "b refs/heads/main\n")
        with Patched(migrate, fingerprint=lambda *a, **k: ["i", "c"], catalog=lambda side, db: [],
                     counts=lambda side, db, tables: {}, migrations=lambda side, db: "m"):
            check(any("refs differ" in p for p in migrate.verify(differing, other, with_origin, host=other))
                  and migrate.verify(differing, differing, with_origin, host=differing) == [],
                  "the checks cover the origin's refs")


def test_syrd937_verify_reads_each_side_as_its_own_owner_and_misses_are_said() -> None:
    """SYRD-912 Audit's four survivors, as pins (SYRD-937): verify's two origin reads, default ACL entries in the
    readback, and to-host's "not back" message."""
    import pwd
    me = pwd.getpwuid(os.getuid()).pw_name  # the host copy's owner here: this run's account, never root
    check(me not in ("root", T.owner), f"this pin needs a host owner that is neither root nor {T.owner}: {me}")
    origin = migrate.Origin("/srv/git/mig.git", os.getuid(), os.getgid())
    with_origin = migrate.Tenant(**{**vars(T), "origin": origin})
    with Patched(migrate, fingerprint=lambda *a, **k: ["i", "c"], catalog=lambda side, db: [],
                 counts=lambda side, db, tables: {}, migrations=lambda side, db: "m"):
        for direction in ("to-host", "to-vm"):
            host, guest = Side("host", [("for-each-ref", b"a refs/heads/main\n")]), \
                Side("VM", [("for-each-ref", b"a refs/heads/main\n")])
            source, destination = (guest, host) if direction == "to-host" else (host, guest)
            check(migrate.verify(source, destination, with_origin, host=host) == [], f"{direction}: the same refs")
            reads = {side.name: [x for x in side.scripts if "for-each-ref" in x] for side in (host, guest)}
            check(len(reads["host"]) == 1 and reads["host"][0].startswith(f"cd / && runuser -u {me} -- ")
                  and len(reads["VM"]) == 1 and reads["VM"][0].startswith(f"cd / && runuser -u {T.owner} -- ")
                  and not any("runuser -u root" in x for x in reads["host"] + reads["VM"]),
                  f"{direction}: verify reads the host's origin as its own owner and the VM's as the tenant's owner, "
                  f"never as root: {reads}")
    # A path whose access entries came back but whose default entries did not is not back.
    access_only = DUMP.replace(b"default:user:965:rwx\n", b"").replace(b"default:mask::rwx\n", b"")
    host = Side("host", [("getfacl", access_only)])
    missed = migrate.acl_restore(host, DUMP.decode(), T)
    check(missed == ["/home/mig-agent/a b"], f"its access entries back and its default entries not: said: {missed}")
    defaults_only = DUMP.replace(b"user:965:r-x\t#effective:r-x\n", b"")
    check(migrate.acl_restore(Side("host", [("getfacl", defaults_only)]), DUMP.decode(), T) == ["/home/mig-agent/a b"],
          "and the other way about")
    # to-host says how many of the host's own ACL'd paths are not back, and names them.
    def moved(missing: list[str]) -> list[str]:
        said: list[str] = []
        host = SimpleNamespace(name="host", sh=lambda script, **_k: "")
        guest = SimpleNamespace(name="VM", ssh=SSH)
        quiet = lambda *a, **k: None  # noqa: E731
        with Patched(migrate, preflight=lambda slug, d, say, **_k: (T, host, guest, [], "live"),
                     foreign_paths=lambda *a, **k: {}, acl_snapshot=lambda *a, **k: "", copy_files=quiet,
                     copy_origin=quiet, stop=quiet, acl_restore=lambda *a, **k: list(missing), carry_board=quiet,
                     verify=lambda *a, **k: [], unserve_origin=quiet, unarchive=quiet, port_freed=quiet,
                     start=lambda *a, **k: "started", archive=quiet, quiesce=quiet,
                     lacking_clis=lambda *_a: []):
            migrate.to_host("mig", said.append)
        return said
    one = moved(["/home/mig-agent/.config"])
    check(any(line == "mig: 1 of the host's own ACL'd paths are not back (in the VM they became links, or went): "
                      "/home/mig-agent/.config" for line in one), f"to-host says the path that is not back: {one}")
    many = moved([f"/home/mig-agent/p{n}" for n in range(7)])
    line = next((x for x in many if "not back" in x), "")
    check(line.startswith("mig: 7 of the host's own ACL'd paths are not back") and "/home/mig-agent/p4" in line
          and "/home/mig-agent/p5" not in line and line.endswith(" ..."), f"seven: the count, the first five: {line}")
    check(not any("not back" in x for x in moved([])), "and nothing when every path is back")

def test_a_launch_in_the_projects_own_vm_opens_no_window_there() -> None:
    from scripts import presentation_window_launch as launch, vm_placement
    opened, said = [], []
    config = SimpleNamespace(project="mig", run_as_user="mig-agent")
    state = {"slot_count": 2, "slots": []}

    def attempt(*, declared, desktop, shown):
        with Patched(team_launcher, presentation_gui_user=lambda c: "switchyard-vm",
                     pane_window_program=lambda launcher: "/p", switchyard_pane_launcher_for=lambda c: "/l",
                     presentation_slot_titles=lambda c, n, s: ["a", "b"], detected_invoking_desktop=lambda **k: desktop,
                     desktop_presentation_layout_path=lambda c, **k: Path("/tmp/layout"),
                     write_desktop_layout=lambda *a, **k: "", project_window_title=lambda c: "mig",
                     presentation_pane_program_problem=lambda c, **k: "", display_bridge_launch_problem=lambda c, **k: "",
                     launch_konsole_window=lambda *a, **k: opened.append(1) or 0), \
                Patched(launch, _hand_off_desktop_half=lambda *a, **k: False), \
                Patched(vm_placement, declared_project=lambda: declared):
            launch._launch_separate(config, state, config_path=Path("/c"), runner=None, process_launcher=None,
                                    shown=(lambda: set()) if shown else None, print_func=said.append)
    attempt(declared=True, desktop="", shown=True)
    check(not opened and "its window opens on the host" in said[-1],
          f"a launch in its declared VM, nobody at a desktop there: the slots, no Konsole: {said}")
    attempt(declared=False, desktop="", shown=True)
    attempt(declared=True, desktop="KDE", shown=True)
    attempt(declared=True, desktop="", shown=False)
    check(len(opened) == 3, f"anywhere else, with a desktop, or an explicit bootstrap: a window as before: {opened}")


def test_the_first_move_builds_the_vms_root_artifacts_from_roots_record() -> None:
    guest, said = Side("VM", []), []
    with Patched(migrate, guest_state=lambda side, slug: "live"):
        migrate.provision_in_vm(guest, migrate.Tenant(**{**vars(T), "config_path": "/srv/mig/.switchyard/x.json"}),
                                said.append)
    resume = "resume-provision mig --config /srv/mig/.switchyard/x.json"
    check([("resume" if resume in s else "packet" if "operator-commands.sh" in s else s) for s in guest.scripts]
          == ["resume", "packet", "resume"],
          f"regenerate from root's record, run root's packet, then register and start: {guest.scripts}")
    with Patched(migrate, guest_state=lambda side, slug: "none"):
        refused(lambda: migrate.provision_in_vm(guest, T, said.append), "was not registered in the VM")


def test_the_copy_left_behind_is_archived_and_can_come_back() -> None:
    side = Side("host", [])
    migrate.archive(side, T, "vm")
    script = side.scripts[-1]
    check("systemctl disable --now mig-ticket-board.service" in script and "loginctl disable-linger mig-agent" in script
          and 'usermod -L -e 1 "$a"' in script and "for a in mig-agent;" in script
          and script.rstrip().endswith("switchyard-project-vm-migrate _mark mig vm"),
          f"units off, linger off, accounts locked, and marked: {script}")
    migrate.unarchive(side, T)
    script = side.scripts[-1]
    check("systemctl start user@1001.service" in script
          and script.index("loginctl enable-linger mig-agent") < script.index("systemctl start user@1001.service"),
          f"its owner's manager is up before anything is started through it: {script}")
    check("usermod -U -e ''" in script and "loginctl enable-linger mig-agent" in script
          and "systemctl enable mig-ticket-board.service" in script and "set -euo pipefail" in script,
          f"unlocked, lingering, units on: {script}")
    migrate.ensure_accounts(side, T)
    script = side.scripts[-1]
    check("groupadd -g 1001 mig-agent" in script and "useradd -u 1001 -g 1001 -d /home/mig-agent -m -s /bin/bash "
          "mig-agent" in script and "exists in the VM with other ids or home" in script
          and "linger" not in script,
          f"the same ids and home, or a refusal; no linger, which would start a copy being replaced: {script}")


def test_the_command_takes_root_and_its_words_only() -> None:
    err = io.StringIO()
    with redirect_stderr(err):
        check(migrate.main(["to-vm"]) == 2 and migrate.main(["to-mars", "mig"]) == 2
              and migrate.main(["to-vm", "Bad Slug"]) == 2 and migrate.main(["to-vm", "mig", "--origin-port", "x"]) == 2
              and migrate.main(["_state", "mig", "--origin-port", "1"]) == 2, "its words")
    taken = []
    with Patched(migrate.os, geteuid=lambda: 0), Patched(migrate, to_vm=lambda slug, **k: taken.append((slug, k)) or 0):
        check(migrate.main(["to-vm", "mig", "--origin-port", "29418"]) == 0
              and taken == [("mig", {"chosen_port": 29418})], f"--origin-port, to name the VM's port for it: {taken}")
    if os.geteuid() != 0:
        with redirect_stderr(err):
            check(migrate.main(["to-vm", "mig"]) == 2, "as root only")
        check("pkexec /opt/switchyard/current/scripts/switchyard-project-vm-migrate to-vm mig" in err.getvalue(),
              "names the User's step")
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp_name:
        tmp = Path(tmp_name)
        out = io.StringIO()
        with Patched(team_launcher, DEFAULT_SWITCHYARD_REGISTRY_DIR=tmp), redirect_stdout(out):
            os.environ.pop("SWITCHYARD_PROJECT_REGISTRY_DIR", None)
            states = [migrate.local_state("mig")]
            registry(tmp)
            states.append(migrate.local_state("mig"))
            registry(tmp, placement={"state": "archived", "moved_to": "host"})
            states.append(migrate.local_state("mig"))
        check(states == ["none", "live", "archived"], f"each side's own state: {states}")


def main() -> int:
    for name, case in sorted(globals().items()):
        if name.startswith("test_") and callable(case):
            case()
    print(f"project_vm_migrate_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
