#!/usr/bin/env python3
"""SYRD-1014: host release notices reach a project VM tenant's Director once per real upgrade, and
`switchyard vm-install-release <slug> [<commit>]` installs a host-verified release into the VM.

Covers:
1. Guest side (`scripts/vm_release_notice.py`):
   - refuses non-root, non-VM / wrong slug, unregistered or unprovisioned slug, malformed commits/messages;
   - against a real temporary PostgreSQL cluster: proves running release, inspects `already_told` / `announced`,
     records one Director notice via `note_release_available`, delivers once, returns `'already'` on rerun,
     returns `'already_running'` when guest already upgraded to `new`, and refuses when guest running release changed;
   - unwraps the compatibility envelope (`{"script", "payload"}`) cleanly.
2. Host VM discovery & release verification (`scripts/project_vm_release.py`):
   - `discover_vms` trusts only root-anchored status directories and owner-owned non-symlink records, ignores dotfiles,
     reports untrusted records in problems, and judges live vs stopped VMs;
   - `verified_host_release` verifies owner, non-group/other-writable dirs/manifest/entry, manifest commit, and +x;
   - `guest_notice_argv` / `inspect_in_guest` / `tell_in_guest` keep all payload on stdin (never in argv), handle
     pre-SYRD-1014 guest compatibility envelope, and surface ssh/guest errors cleanly;
   - `guest_install_script` + `install_release_in_guest` + `scripts/install-switchyard --activate-release`:
     verifies `project-vm.json` + `hypervisor` before touching `/opt/switchyard`, unpacks atomically, rewrites a clean
     manifest without host checkout paths, preserves an existing release dir, activates `current` + trampoline, and
     touches no tenant.
3. Host `scripts/release_notice.py`:
   - tells VM tenants once per real upgrade with VM-specific steps (`switchyard vm-install-release <slug> <new>` +
     3 privileged actions + `release-status`), commit subjects, and resolved host-board reports;
   - respects equal, older (SYRD-918), diverged/unprovable (SYRD-940 `--pending`), already-told, and already-announced
     covering (SYRD-943);
   - reports stopped or unreachable VMs under `not told` without stopping other tenants;
   - skips archived-to-VM host records in the host loop, lets a live host tenant win over a VM of the same slug, and
     leaves ordinary host tenants unchanged;
   - `main()` wires VM discovery, `vm_inspect_via_runner`, `vm_tell_via_runner`, and `host_runs`.
4. Runner & CLI wiring (`project_vm.py`, `project_vm_attach.py`, `project_vm_panes.py`, `switchyard_commands.py`,
   `switchyard_dispatch.py`):
   - `switchyard-project-vm release-notice SLUG inspect|tell` (VM-account only, not under `pane`);
   - `pane SLUG install-release COMMIT` (admits recorded User or root, refuses others, refuses `-- COMMAND`, refuses
     bad commit, refuses VM down);
   - `switchyard vm-install-release SLUG [COMMIT]` is unprivileged, resolves host `current` when COMMIT omitted,
     refuses bad args/commit/untrusted release/unknown VM/sudo password prompt, and invokes `pane SLUG install-release`.
"""

from __future__ import annotations

import io
import json
import os
import pwd
import shutil
import stat
import subprocess
import sys
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.dont_write_bytecode = True
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

from scripts import project_vm_panes as panes  # noqa: E402
from scripts import project_vm_release as vm_rel  # noqa: E402
from scripts import release_notice as rn  # noqa: E402
from scripts import switchyard_commands as sw_cmds  # noqa: E402
from scripts import switchyard_dispatch as sw_disp  # noqa: E402
from scripts import vm_release_notice as guest_rn  # noqa: E402

CHECKS = 0
ME = pwd.getpwuid(os.getuid()).pw_name
MY_UID = os.getuid()
NEW = "a" * 40
OLD = "b" * 40
OLDER = "c" * 40
DIVERGED = "d" * 40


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


def _make_fake_release(shared_root: Path, commit: str, *, with_real_installer: bool = False) -> Path:
    release = shared_root / "releases" / commit
    (release / "scripts").mkdir(parents=True, exist_ok=True)
    for d in (shared_root, shared_root / "releases", release, release / "scripts"):
        os.chmod(d, 0o755)
    sw = release / "switchyard"
    sw.write_text("#!/usr/bin/env bash\nif [ \"${1:-}\" = \"--version\" ]; then echo 'switchyard test'; exit 0; fi\n"
                  "if [ \"${1:-}\" = \"--help\" ]; then echo 'Usage: switchyard'; exit 0; fi\nexit 0\n",
                  encoding="utf-8")
    os.chmod(sw, 0o755)
    for name in ("team-launcher", "switchyard-pane-window"):
        p = release / "scripts" / name
        p.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        os.chmod(p, 0o755)
    inst = release / "scripts" / "install-switchyard"
    if with_real_installer:
        shutil.copy(ROOT / "scripts" / "install-switchyard", inst)
    else:
        inst.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    os.chmod(inst, 0o755)
    manifest = release / rn.MANIFEST
    manifest.write_text(json.dumps({"commit": commit, "source_repo": "/home/secret/checkout", "source_ref": commit},
                                   sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(manifest, 0o644)
    return release


def _make_provision_and_registry(root: Path, slug: str, database: str) -> tuple[Path, Path]:
    prov = root / "provision"
    reg = root / "projects"
    (prov / slug).mkdir(parents=True)
    reg.mkdir(parents=True)
    plan = prov / slug / "plan.json"
    plan.write_text(json.dumps({"project": slug, "owner_user": f"{slug}-agent", "database": database}),
                    encoding="utf-8")
    os.chmod(plan, 0o600)
    entry = reg / f"{slug}.json"
    entry.write_text(json.dumps({"schema": "switchyard.project-registry.v1", "slug": slug,
                                 "board_ui": {"tenant_user": f"{slug}-agent"}}), encoding="utf-8")
    os.chmod(entry, 0o644)
    return prov, reg


# --- 1. Guest side: vm_release_notice.py ---------------------------------------------------------------------------


def test_guest_release_notice_refusals_and_real_postgres() -> None:
    import user_review_serial_release_test as urs
    from tmux_bus_isolation import isolate_tmux_bus

    isolate_tmux_bus()
    import ticket_board_write_api_test as fixture
    from temporary_cluster import temporary_cluster

    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        prov, reg = _make_provision_and_registry(Path(tmp), "sapi", "board")
        common_seams = dict(placed=lambda s: s == "sapi", euid=lambda: 0, provision_root=prov, registry=reg,
                            owner_uid=MY_UID, current_release=lambda _s: OLD)
        inspect_seams = {**common_seams, "already_told_fn": lambda _d, _c: False, "announced_fn": lambda _d: []}
        tell_seams = {**common_seams, "tell_fn": lambda _d, _n, _c, _t: "told"}

        def fail_detail(fn, *a, **kw) -> str:
            try:
                fn(*a, **kw)
            except guest_rn.NoticeRefusal as exc:
                return str(exc)
            except Exception as exc:
                return f"unexpected:{type(exc).__name__}:{exc}"
            return "allowed"

        check("as root" in fail_detail(guest_rn.inspect_tenant, "sapi", **{**inspect_seams, "euid": lambda: 1000}),
              "non-root refused")
        check("not sapi's own VM" in fail_detail(guest_rn.inspect_tenant, "sapi",
                                                 **{**inspect_seams, "placed": lambda _s: False}),
              "non-VM / wrong slug refused")
        check("not a project slug" in fail_detail(guest_rn.inspect_tenant, "../bad", **inspect_seams), "bad slug refused")
        check("not a registered tenant" in fail_detail(guest_rn.inspect_tenant, "other",
                                                       **{**inspect_seams, "placed": lambda _s: True}),
              "unregistered slug refused")
        check("full commit" in fail_detail(guest_rn.inspect_tenant, "sapi", new="short", **inspect_seams),
              "non-40-hex commit refused on inspect")
        check("two full commit" in fail_detail(guest_rn.tell_tenant, "sapi", new="bad", current=OLD, text="hi",
                                               **tell_seams),
              "bad commit refused on tell")
        check("1 to 4000" in fail_detail(guest_rn.tell_tenant, "sapi", new=NEW, current=OLD, text="   ",
                                         **tell_seams),
              "blank message refused on tell")
        check("1 to 4000" in fail_detail(guest_rn.tell_tenant, "sapi", new=NEW, current=OLD, text="x" * 4001,
                                         **tell_seams),
              "oversized message refused on tell")
        check("not " + OLD in fail_detail(guest_rn.tell_tenant, "sapi", new=NEW, current=OLD, text="msg",
                                          **{**tell_seams, "current_release": lambda _s: OLDER}),
              "tell refuses when running release changed underneath")
        try:
            already_up = guest_rn.tell_tenant("sapi", new=NEW, current=OLD, text="msg",
                                              **{**tell_seams, "current_release": lambda _s: NEW})
        except Exception as exc:
            already_up = f"raised:{type(exc).__name__}:{exc}"
        check(already_up == {"outcome": "already_running"},
              f"already running new returns already_running without calling tell: {already_up}")

        # Envelope unwrap and run_payload (must read `new` from unwrapped payload, not outer dict)
        out, err = io.StringIO(), io.StringIO()
        code = guest_rn.run_payload("inspect", "sapi", {"script": "ignored", "payload": {"new": NEW}},
                                    stdout=out, stderr=err,
                                    **{**inspect_seams, "already_told_fn": lambda _d, c: c == NEW})
        check(code == 0 and json.loads(out.getvalue()) == {"already_told": True, "announced": [], "current": OLD},
              f"envelope unwrapped cleanly and passed new to already_told: rc={code} out={out.getvalue()!r} err={err.getvalue()!r}")

        # Real temporary Postgres cluster: inspect -> tell -> deliver once -> already on repeat
        with temporary_cluster(prefix="syrd1014-", shutdown="immediate") as cluster:
            admin = urs.build_board(fixture, cluster, ROOT, "board")
            board = urs.Board(fixture, cluster, admin, "board", "s")
            try:
                board.app.apply_workflow(urs.workflow(ROOT), expected_revision=0, dry_run=False, caller_role="director")
                fixture.seed_postgres_ticket(admin, "PGU-1", title="PGU-1", state="analysis", assignee="director",
                                             commit_exempt=True)
                board.one_pass()

                def pg_runner(command, **kwargs):
                    start = command.index("psql")
                    swapped = [part if not part.startswith("host=") else admin for part in command[start:]]
                    return subprocess.run(swapped, **kwargs)

                real_seams = dict(
                    placed=lambda s: s == "sapi", euid=lambda: 0, provision_root=prov, registry=reg, owner_uid=MY_UID,
                    current_release=lambda _s: OLD,
                    already_told_fn=lambda db, c: rn.already_told(db, c, runner=pg_runner),
                    announced_fn=lambda db: rn.announced(db, runner=pg_runner),
                    tell_fn=lambda db, n, c, t: rn.tell(db, n, c, t, runner=pg_runner),
                )
                before = guest_rn.inspect_tenant("sapi", new=NEW, **{k: v for k, v in real_seams.items() if k != "tell_fn"})
                check(before == {"current": OLD, "already_told": False, "announced": []}, f"before tell: {before}")
                notice_text = rn.message("sapi", OLD, NEW, ["SYRD-1014: real notice"], in_vm=True)
                first = guest_rn.tell_tenant("sapi", new=NEW, current=OLD, text=notice_text,
                                             **{k: v for k, v in real_seams.items() if k not in ("already_told_fn", "announced_fn")})
                check(first == {"outcome": "told"}, f"first tell: {first}")
                after = guest_rn.inspect_tenant("sapi", new=NEW, **{k: v for k, v in real_seams.items() if k != "tell_fn"})
                check(after == {"current": OLD, "already_told": True, "announced": [NEW]}, f"after tell: {after}")
                sent = board.one_pass()
                delivered = [m for t, m in sent if t.endswith("-director:0.0") and m == notice_text]
                check(len(delivered) == 1 and board.one_pass() == [],
                      f"exactly one Director notice delivered on guest board: {sent}")
                second = guest_rn.tell_tenant("sapi", new=NEW, current=OLD, text="duplicate",
                                              **{k: v for k, v in real_seams.items() if k not in ("already_told_fn", "announced_fn")})
                check(second == {"outcome": "already"} and board.one_pass() == [],
                      f"second tell returns already and queues nothing: {second}")
            finally:
                board.close()


# --- 2. Host VM discovery, release verification, and guest install -------------------------------------------------


def test_discover_vms_and_verified_host_release() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        root = Path(tmp)
        os.chmod(root, 0o755)
        # Missing status dir -> empty, no problems
        vms, problems = vm_rel.discover_vms(status_dir=root / "absent", owner_uid=MY_UID, anchor=root)
        check(vms == [] and problems == [], f"missing status dir is empty and clean: {vms} {problems}")

        status_dir = root / "switchyard-vm-status"
        status_dir.mkdir(mode=0o755)
        os.chmod(status_dir, 0o755)
        (status_dir / ".tmp.json").write_text("{}", encoding="utf-8")
        (status_dir / "sapi.json").write_text(json.dumps({
            "schema": "switchyard.project-vm-status.v1", "slug": "sapi", "state": "running",
        }), encoding="utf-8")
        os.chmod(status_dir / "sapi.json", 0o644)
        (status_dir / "down.json").write_text(json.dumps({
            "schema": "switchyard.project-vm-status.v1", "slug": "down", "state": "stopped",
        }), encoding="utf-8")
        os.chmod(status_dir / "down.json", 0o644)
        (status_dir / "bad.json").write_text(json.dumps({
            "schema": "switchyard.project-vm-status.v1", "slug": "wrong", "state": "running",
        }), encoding="utf-8")
        os.chmod(status_dir / "bad.json", 0o644)
        (status_dir / "writable.json").write_text(json.dumps({
            "schema": "switchyard.project-vm-status.v1", "slug": "writable", "state": "running",
        }), encoding="utf-8")
        os.chmod(status_dir / "writable.json", 0o666)

        def fake_judge(rec):
            return ({"up": True, "state": "running", "why": ""} if rec.get("state") == "running"
                    else {"up": False, "state": "stopped", "why": ""})

        vms, problems = vm_rel.discover_vms(status_dir=status_dir, owner_uid=MY_UID, anchor=root, judge_fn=fake_judge)
        by_slug = {v.slug: v for v in vms}
        check(sorted(by_slug) == ["down", "sapi"] and by_slug["sapi"].up is True and by_slug["sapi"].account == ME
              and by_slug["down"].up is False and by_slug["down"].state == "stopped",
              f"discovered valid VMs only: {vms}")
        check(len(problems) == 2 and any("bad" in p for p in problems) and any("writable" in p for p in problems),
              f"mismatched slug and world-writable record reported in problems: {problems}")

        # verified_host_release checks
        opt = root / "opt"
        rel = _make_fake_release(opt, NEW)
        check(vm_rel.verified_host_release(NEW, shared_root=opt, owner_uid=MY_UID) == rel, "valid host release accepted")

        def verify_err(commit, **kw) -> str:
            try:
                vm_rel.verified_host_release(commit, shared_root=opt, owner_uid=kw.get("uid", MY_UID))
            except vm_rel.VmReleaseError as exc:
                return str(exc)
            return "ok"

        check("40-character" in verify_err("short"), "short commit refused")
        check("only uid" in verify_err(NEW, uid=MY_UID + 1), "wrong owner refused")
        os.chmod(rel, 0o775)
        check("only uid" in verify_err(NEW), "group-writable release dir refused")
        os.chmod(rel, 0o755)
        (rel / rn.MANIFEST).write_text(json.dumps({"commit": OLD}), encoding="utf-8")
        check("does not name" in verify_err(NEW), "manifest mismatch refused")
        (rel / rn.MANIFEST).write_text(json.dumps({"commit": NEW}), encoding="utf-8")
        os.chmod(rel / "switchyard", 0o644)
        check("not executable" in verify_err(NEW), "non-executable switchyard refused")
        os.chmod(rel / "switchyard", 0o755)
        check(verify_err(NEW) == "ok", "restored release accepted again")


def test_guest_notice_transport_and_compat_envelope() -> None:
    info = {"slug": "sapi", "ssh_port": 40122}
    directory = Path("/var/lib/switchyard-vm/vms/sapi")
    argv = vm_rel.guest_notice_argv(directory, info, "inspect", "sapi")
    check("ssh" == argv[0] and "--" in argv and "switchyard-vm@127.0.0.1" in argv
          and vm_rel.GUEST_NOTICE_SCRIPT in argv[-1] and "inspect" in argv[-1] and "sapi" in argv[-1],
          f"fixed ssh argv with pinned options and --: {argv}")
    seen: list[tuple] = []

    def fake_run(cmd, **kw):
        seen.append((cmd, kw))
        env = json.loads(kw["input"].decode("utf-8"))
        check("script" in env and "def run_payload" in env["script"] and isinstance(env["payload"], dict),
              "stdin carries compatibility script and payload")
        if "inspect" in cmd[-1]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"current": OLD, "already_told": False,
                                                                   "announced": [OLDER]}).encode(), b"")
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"outcome": "told"}).encode(), b"")

    insp = vm_rel.inspect_in_guest(directory, info, NEW, run=fake_run)
    check(insp == {"current": OLD, "already_told": False, "announced": [OLDER]}, f"inspect answer: {insp}")
    hostile_msg = "Release ready; `touch /tmp/pwn` $(id) 'quoted'"
    outcome = vm_rel.tell_in_guest(directory, info, NEW, OLD, hostile_msg, run=fake_run)
    check(outcome == "told", f"tell outcome: {outcome}")
    tell_cmd, tell_kw = seen[-1]
    check(hostile_msg not in " ".join(tell_cmd) and json.loads(tell_kw["input"])["payload"]["message"] == hostile_msg,
          "message travels on stdin JSON alone, never in ssh argv")

    # Failure surface
    def fail_ssh(cmd, **_kw):
        return subprocess.CompletedProcess(cmd, 255, b"", b"")

    try:
        vm_rel.inspect_in_guest(directory, info, NEW, run=fail_ssh)
        err = "ok"
    except vm_rel.VmReleaseError as exc:
        err = str(exc)
    check("does not answer" in err, f"ssh 255 reports VM not answering: {err}")


def test_install_release_into_guest_end_to_end() -> None:
    """Exercise real tar streaming + guest_install_script + real `install-switchyard --activate-release` locally."""
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        root = Path(tmp)
        os.chmod(root, 0o755)
        host_opt = root / "host-opt"
        _make_fake_release(host_opt, NEW, with_real_installer=True)

        guest_root = root / "guest"
        guest_opt = guest_root / "opt"
        guest_bin = guest_root / "bin" / "switchyard"
        etc_sw = guest_root / "etc" / "switchyard"
        etc_sw.mkdir(parents=True)
        for d in (guest_root, guest_root / "etc", etc_sw):
            os.chmod(d, 0o755)
        marker = etc_sw / "project-vm.json"
        marker.write_text(json.dumps({"schema": "switchyard.project-vm.v1", "slug": "sapi"}) + "\n", encoding="utf-8")
        os.chmod(marker, 0o644)
        cpuinfo = guest_root / "cpuinfo"
        cpuinfo.write_text("processor\t: 0\nflags\t\t: fpu hypervisor\n", encoding="utf-8")

        env = {
            **os.environ,
            "SWITCHYARD_PROJECT_VM_MARKER": str(marker),
            "SWITCHYARD_CPUINFO_PATH": str(cpuinfo),
            "SWITCHYARD_VM_CHECK_UID": str(MY_UID),
        }

        def run_local_install(target_slug: str, commit: str, *, guest_script_override: str | None = None) -> subprocess.CompletedProcess:
            script = guest_script_override or vm_rel.guest_install_script(
                target_slug, commit, shared_root=str(guest_opt), install_path=str(guest_bin))
            tar_proc = subprocess.Popen(
                ["tar", "-C", str(host_opt / "releases" / commit), f"--exclude=./{rn.MANIFEST}", "-cf", "-", "."],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            bash_proc = subprocess.Popen(
                ["bash", "-c", script], stdin=tar_proc.stdout, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
            )
            tar_proc.stdout.close()
            out, err = bash_proc.communicate(timeout=60)
            tar_proc.wait(timeout=10)
            return subprocess.CompletedProcess(["bash"], bash_proc.returncode, out.decode(), err.decode())

        # Wrong slug refused BEFORE creating guest_opt
        wrong = run_local_install("other", NEW)
        check(wrong.returncode != 0 and "not other's own project VM" in wrong.stderr and not guest_opt.exists(),
              f"wrong slug refused before touching /opt/switchyard: rc={wrong.returncode} err={wrong.stderr!r}")

        # Non-hypervisor host refused BEFORE creating guest_opt
        cpuinfo.write_text("processor\t: 0\nflags\t\t: fpu sse\n", encoding="utf-8")
        no_vm = run_local_install("sapi", NEW)
        check(no_vm.returncode != 0 and "non-VM host" in no_vm.stderr and not guest_opt.exists(),
              f"non-VM host refused before touching /opt/switchyard: rc={no_vm.returncode} err={no_vm.stderr!r}")
        cpuinfo.write_text("processor\t: 0\nflags\t\t: fpu hypervisor\n", encoding="utf-8")

        # Real install into guest root
        ok = run_local_install("sapi", NEW)
        installed_dir = guest_opt / "releases" / NEW
        check(ok.returncode == 0 and installed_dir.is_dir()
              and os.readlink(guest_opt / "current") == str(installed_dir)
              and guest_bin.is_file() and os.access(guest_bin, os.X_OK),
              f"release installed and activated via install-switchyard --activate-release: rc={ok.returncode} "
              f"out={ok.stdout!r} err={ok.stderr!r}")
        manifest = json.loads((installed_dir / rn.MANIFEST).read_text(encoding="utf-8"))
        check(manifest == {"commit": NEW, "source_ref": NEW, "source_repo": ""}
              and "/home/secret" not in (installed_dir / rn.MANIFEST).read_text(encoding="utf-8"),
              f"guest manifest names commit and leaks no host path: {manifest}")
        check("Nothing of sapi was upgraded or restarted" in ok.stdout
              and f"switchyard privileged-action sapi deploy-release commit={NEW}" in ok.stdout,
              f"output names Director's next steps: {ok.stdout!r}")
        # Trampoline works
        ver = subprocess.run([str(guest_bin), "--version"], capture_output=True, text=True, timeout=15)
        check(ver.returncode == 0 and "switchyard test" in ver.stdout, f"guest trampoline works: {ver.stdout!r}")

        # Idempotent rerun leaves existing release dir intact (sentinel stays, no nested .tmp dir)
        sentinel = installed_dir / "keep-existing.txt"
        sentinel.write_text("kept", encoding="utf-8")
        os.chmod(sentinel, 0o644)
        again = run_local_install("sapi", NEW)
        check(again.returncode == 0 and sentinel.read_text(encoding="utf-8") == "kept"
              and not list(installed_dir.glob(".tmp.*")) and not list((guest_opt / "releases").glob(".tmp.*")),
              f"existing release directory preserved with no nested temp dir: rc={again.returncode} "
              f"entries={sorted(p.name for p in installed_dir.iterdir())} err={again.stderr!r}")

        # `install-switchyard --activate-release` refuses a corrupt release marker
        (installed_dir / rn.MANIFEST).write_text(json.dumps({"commit": OLD}) + "\n", encoding="utf-8")
        bad_act = subprocess.run(
            [str(installed_dir / "scripts" / "install-switchyard"), "--activate-release", NEW],
            env={**env, "SWITCHYARD_SHARED_INSTALL_ROOT": str(guest_opt), "SWITCHYARD_INSTALL_PATH": str(guest_bin)},
            capture_output=True, text=True, timeout=30,
        )
        check(bad_act.returncode != 0 and "does not name" in bad_act.stderr or "not its release" in bad_act.stderr,
              f"activate-release refuses mismatched marker: rc={bad_act.returncode} err={bad_act.stderr!r}")

        # `install_release_in_guest` refuses down VM cleanly
        vm_dir = root / "vm"
        vm_dir.mkdir()
        info = {"slug": "sapi", "ssh_port": 40122}
        down_rc = vm_rel.install_release_in_guest(
            vm_dir, info, NEW, shared_root=host_opt, owner_uid=MY_UID,
            run=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 255, "", ""),
        )
        check(down_rc == 75, f"down VM returns VM_DOWN (75): {down_rc}")


# --- 3. Host release_notice.py with VM tenants ---------------------------------------------------------------------


def test_release_notice_for_vm_tenants_and_host_unchanged() -> None:
    host_tenants = [SimpleNamespace(project=p, database=f"{p}_ticket_board") for p in ("otto", "sapi", "syrd")]
    # sapi is archived-to-VM on the host; otto and syrd run on the host; fresh VM slugs are unregistered on host.
    host_registered = {"otto", "sapi", "syrd"}
    host_archived = {"sapi"}
    host_runs = {"otto": OLD, "syrd": NEW}
    host_told: dict[str, str] = {}
    vm_targets = [
        vm_rel.VmTarget("sapi", "switchyard-vm", True, "running", ""),
        vm_rel.VmTarget("same", "switchyard-vm", True, "running", ""),
        vm_rel.VmTarget("past", "switchyard-vm", True, "running", ""),
        vm_rel.VmTarget("apart", "switchyard-vm", True, "running", ""),
        vm_rel.VmTarget("covered", "switchyard-vm", True, "running", ""),
        vm_rel.VmTarget("downvm", "switchyard-vm", False, "stopped", ""),
        vm_rel.VmTarget("otto", "switchyard-vm", True, "running", ""),  # host tenant otto wins!
    ]
    vm_state = {
        "sapi": {"current": OLD, "already_told": False, "announced": []},
        "same": {"current": NEW, "already_told": False, "announced": []},
        "past": {"current": OLDER, "already_told": False, "announced": []},  # OLDER contains NEW in history below
        "apart": {"current": DIVERGED, "already_told": False, "announced": []},
        "covered": {"current": OLD, "already_told": False, "announced": [OLDER]},
    }
    history = {
        (NEW, OLD): True, (OLD, NEW): False,
        (OLDER, NEW): True, (NEW, OLDER): False,
        (NEW, DIVERGED): False, (DIVERGED, NEW): False,
    }
    vm_told: dict[str, str] = {}
    host_current_calls: list[str] = []
    vm_inspect_calls: list[str] = []
    vm_tell_calls: list[str] = []
    fixed = "1" * 40
    boards = {"syrd_ticket_board": [("SYRD-999", "sapi", fixed)], "otto_ticket_board": [], "sapi_ticket_board": []}

    def host_current(project):
        host_current_calls.append(project)
        return host_runs[project]

    def inspect_vm(target, _new):
        vm_inspect_calls.append(target.slug)
        return dict(vm_state[target.slug])

    def tell_vm(target, new, _cur, text):
        vm_tell_calls.append(target.slug)
        if vm_state[target.slug]["already_told"]:
            return "already"
        vm_state[target.slug]["already_told"] = True
        vm_state[target.slug]["announced"].append(new)
        vm_told[target.slug] = text
        return "told"

    def tell_host(database, _new, _cur, text):
        host_told[database] = text
        return "told"

    # Timer (--pending / upgrade_only=True) run: only otto (host) and sapi (VM) are real upgrades
    line = rn.run(
        new=NEW, repo=ROOT, user="eric",
        tenants=lambda: (host_tenants, []),
        registered=lambda p: p in host_registered,
        current_release=host_current,
        tell_board=tell_host,
        subjects_for=lambda _c, _n: ["SYRD-1014: host release reaches VM"],
        commits_for=lambda _c, _n: [fixed, NEW],
        reports_on=lambda db: boards.get(db, []),
        contained_for=lambda newer, older: history.get((newer, older)),
        upgrade_only=True,
        told_before=lambda _db, _n: False,
        announced_on=lambda _db: [],
        vm_tenants=lambda: (vm_targets, []),
        vm_inspect=inspect_vm,
        vm_tell=tell_vm,
        archived_to_vm=lambda p: p in host_archived,
    )
    check(sorted(host_told) == ["otto_ticket_board"] and sorted(vm_told) == ["sapi"],
          f"host tells otto only (not archived sapi); VM tells sapi only (not host otto, same, past, apart, covered, down): "
          f"host={sorted(host_told)} vm={sorted(vm_told)} line={line}")
    check("sapi" not in host_current_calls and "otto" not in vm_inspect_calls and "downvm" not in vm_inspect_calls,
          f"archived sapi skipped on host, live host otto skipped in VM loop, down VM never inspected: "
          f"host_current={host_current_calls} vm_inspect={vm_inspect_calls}")
    # Host notice unchanged
    check("is installed on this host and ready for otto" in host_told["otto_ticket_board"]
          and "vm-install-release" not in host_told["otto_ticket_board"],
          f"host tenant notice unchanged: {host_told['otto_ticket_board']}")
    # VM notice carries VM install step, 3 privileged actions, release-status, resolved report above subjects, subjects
    sapi_msg = vm_told["sapi"]
    check(f"Release {NEW} is installed on the host and ready for sapi, which runs {OLD}." in sapi_msg
          and f"switchyard vm-install-release sapi {NEW}" in sapi_msg
          and f"switchyard privileged-action sapi preview-upgrade commit={NEW}" in sapi_msg
          and f"switchyard privileged-action sapi upgrade-tenant-release commit={NEW}" in sapi_msg
          and f"switchyard privileged-action sapi deploy-release commit={NEW}" in sapi_msg
          and "switchyard release-status sapi" in sapi_msg
          and "This release resolves your report SYRD-999 on syrd's board." in sapi_msg
          and "SYRD-1014: host release reaches VM" in sapi_msg
          and sapi_msg.index("resolves your report") < sapi_msg.index("What changed"),
          f"VM notice carries every required piece in order: {sapi_msg}")
    not_told_part = line.partition("; not told: ")[2]
    check("told 2 Directors" in line and "otto, sapi" in line
          and "skipped syrd, same, past (runs cccccccccccc, which already contains it)" in line
          and "apart (runs dddddddddddd, which aaaaaaaaaaaa does not contain)" in line
          and "covered (told of cccccccccccc, which already contains it)" in line
          and not_told_part == "downvm (its VM is stopped)",
          f"summary line accounts for every tenant accurately: {line}")

    # Install (upgrade_only=False) run: past (older release) is still skipped by SYRD-918 ancestry rule
    vm_tell_calls.clear()
    vm_told.clear()
    inst_line = rn.run(
        new=NEW, repo=ROOT, user="eric",
        tenants=lambda: ([], []), registered=lambda _p: False, current_release=lambda _p: NEW,
        tell_board=tell_host, subjects_for=lambda _c, _n: [], commits_for=lambda _c, _n: [], reports_on=lambda _db: [],
        contained_for=lambda newer, older: history.get((newer, older)), upgrade_only=False,
        vm_tenants=lambda: ([vm_rel.VmTarget("past", "switchyard-vm", True, "running", "")], []),
        vm_inspect=inspect_vm, vm_tell=tell_vm, archived_to_vm=lambda _p: False,
    )
    check(vm_tell_calls == [] and "past (runs cccccccccccc, which already contains it)" in inst_line,
          f"./install run also skips older release for VM tenant: calls={vm_tell_calls} line={inst_line}")

    # Timer rerun: no repeat and tell_vm is never even invoked (caught before git/tell by already_told)!
    vm_told.clear()
    vm_tell_calls.clear()
    host_told.clear()
    again = rn.run(
        new=NEW, repo=ROOT, user="eric",
        tenants=lambda: (host_tenants, []),
        registered=lambda p: p in host_registered,
        current_release=host_current,
        tell_board=tell_host,
        subjects_for=lambda _c, _n: ["SYRD-1014: host release reaches VM"],
        commits_for=lambda _c, _n: [],
        reports_on=lambda _db: [],
        contained_for=lambda newer, older: history.get((newer, older)),
        upgrade_only=True,
        told_before=lambda _db, _n: True,
        announced_on=lambda _db: [NEW],
        vm_tenants=lambda: (vm_targets, []),
        vm_inspect=inspect_vm,
        vm_tell=tell_vm,
        archived_to_vm=lambda p: p in host_archived,
    )
    check(vm_tell_calls == [] and vm_told == {} and host_told == {} and "told 0 Directors" in again
          and "sapi (already told)" in again,
          f"timer rerun skips before tell_vm and adds nothing: calls={vm_tell_calls} line={again}")

    # Verify release_notice_currency.current_text works cleanly on VM notice message too
    from scripts.ticket_board import release_notice_currency as rnc

    rewritten = rnc.current_text({"commit": NEW, "current": OLD}, sapi_msg, running=OLDER)
    check(f", which runs {OLDER}." in rewritten and f"What changed since {OLD[:12]}" in rewritten,
          f"release_notice_currency updates VM notice cleanly if intermediate deploy happened: {rewritten}")

    # Verify rn.main() passes vm_tenants, vm_inspect, vm_tell (bound to installed runner), and archived_to_vm
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        shared = Path(tmp) / "opt"
        old_runner = shared / "releases" / OLD / "scripts" / "switchyard-project-vm"
        old_runner.parent.mkdir(parents=True)
        old_runner.write_text("#!/bin/sh\n", encoding="utf-8")
        installed_runner = shared / "releases" / NEW / "scripts" / "switchyard-project-vm"
        installed_runner.parent.mkdir(parents=True)
        installed_runner.write_text("#!/bin/sh\n", encoding="utf-8")
        for p in (shared, shared / "releases", shared / "releases" / OLD, old_runner.parent, old_runner,
                  shared / "releases" / NEW, installed_runner.parent, installed_runner):
            os.chmod(p, 0o755)
        (shared / "current").symlink_to(shared / "releases" / OLD)
        seen_kw: dict = {}
        with Patched(rn.os, geteuid=lambda: 0), Patched(rn, RUNNER_OWNER_UID=MY_UID), \
                Patched(rn, installed_release=lambda _r: NEW), \
                Patched(rn, manifest_source=lambda _r, _c: (ROOT, "eric")), \
                Patched(rn, run=lambda **kw: seen_kw.update(kw) or "switchyard: told 0 Directors release aaaaaaaaaaaa is ready"):
            with redirect_stdout(io.StringIO()):
                rn.main(["--pending", "--shared-root", str(shared)])
        seen_paths: list[Path | None] = []
        sample_vm = vm_rel.VmTarget("sapi", "switchyard-vm", True, "running", "")
        with Patched(rn, vm_inspect_via_runner=lambda t, c, runner_path=None: seen_paths.append(runner_path) or {"current": OLD}), \
                Patched(rn, vm_tell_via_runner=lambda t, n, c, m, runner_path=None: seen_paths.append(runner_path) or "told"):
            seen_kw["vm_inspect"](sample_vm, NEW)
            seen_kw["vm_tell"](sample_vm, NEW, OLD, "hi")
        check(callable(seen_kw.get("vm_tenants")) and callable(seen_kw.get("archived_to_vm"))
              and seen_paths == [installed_runner, installed_runner],
              f"release_notice.main wires installed VM runner path: {seen_paths}")

        # Missing installed runner: rn.main refuses to fall back to checkout and records VM in not told
        missing_shared = Path(tmp) / "missing-opt"
        missing_kw: dict = {}
        with Patched(rn.os, geteuid=lambda: 0), Patched(rn, RUNNER_OWNER_UID=MY_UID), \
                Patched(rn, installed_release=lambda _r: NEW), \
                Patched(rn, manifest_source=lambda _r, _c: (ROOT, "eric")), \
                Patched(rn, run=lambda **kw: missing_kw.update(kw) or "switchyard: told 0 Directors release aaaaaaaaaaaa is ready"):
            with redirect_stdout(io.StringIO()):
                rn.main(["--pending", "--shared-root", str(missing_shared)])
        with Patched(rn, vm_inspect_via_runner=lambda *a, **kw: {"current": OLD}):
            try:
                missing_kw["vm_inspect"](sample_vm, NEW)
                check(False, "vm_inspect must refuse when no root-owned runner is installed")
            except RuntimeError as exc:
                check("no root-owned switchyard-project-vm installed" in str(exc),
                      f"vm_inspect refusal explains missing installed runner: {exc}")


# --- 4. CLI, panes, and runner wiring ------------------------------------------------------------------------------


def test_cli_panes_and_runner_wiring() -> None:
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import project_vm  # noqa: E402
    import project_vm_attach as attach  # noqa: E402
    import project_vm_release as runner_vm_rel  # noqa: E402

    # Unprivileged classification and help
    check("vm-install-release" in sw_cmds.SWITCHYARD_COMMANDS
          and "vm-install-release" in sw_cmds.SWITCHYARD_UNPRIVILEGED_COMMANDS
          and "vm-install-release" not in sw_cmds.SWITCHYARD_PRIVILEGED_COMMANDS
          and sw_cmds.switchyard_invocation_requires_root(["vm-install-release", "sapi"]) is False
          and "vm-install-release" in sw_cmds.switchyard_help_text(),
          "vm-install-release is registered as unprivileged and documented in help")

    # Dispatch through switchyard_main -> paste_image.vm_shell -> project_vm_panes.install_release_command
    dispatched: list = []
    with Patched(panes, install_release_command=lambda rest: dispatched.append(rest) or 0):
        rc = sw_disp.switchyard_main(["vm-install-release", "sapi", NEW])
    check(rc == 0 and dispatched == [["sapi", NEW]], f"switchyard_main dispatches vm-install-release: rc={rc} {dispatched}")

    # project_vm_panes.install_release_command checks & refusals
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        opt = Path(tmp) / "opt"
        rel = _make_fake_release(opt, NEW)
        (opt / "current").symlink_to(rel)
        lines: list[str] = []
        check(panes.install_release_command([], shared_root=opt, owner_uid=MY_UID, print_func=lines.append) == 2
              and "usage:" in lines[-1], "missing slug returns 2 with usage")
        check(panes.install_release_command(["sapi", "not-a-sha"], shared_root=opt, owner_uid=MY_UID,
                                            print_func=lines.append) == 2
              and "40-character" in lines[-1], "bad commit returns 2")
        check(panes.install_release_command(["sapi", OLD], shared_root=opt, owner_uid=MY_UID,
                                            print_func=lines.append) == 1
              and "not installed" in lines[-1], "missing host release returns 1 before touching VM")
        with Patched(panes, vm_project=lambda _s: ""):
            check(panes.install_release_command(["nosuch"], shared_root=opt, owner_uid=MY_UID,
                                                print_func=lines.append) == 1
                  and "has no project VM" in lines[-1], "unknown VM returns 1")
        ran_cmds: list = []

        def fake_sudo(cmd, **kw):
            ran_cmds.append(cmd)
            return subprocess.CompletedProcess(cmd, 0)

        with Patched(panes, vm_project=lambda _s: "switchyard-vm"), Patched(panes.os, geteuid=lambda: 1000), \
                Patched(panes.os, chdir=lambda _p: None):
            # Default commit resolved from /opt/switchyard/current
            rc = panes.install_release_command(["sapi"], shared_root=opt, owner_uid=MY_UID, run=fake_sudo,
                                               print_func=lines.append)
            check(rc == 0 and len(ran_cmds) == 2 and ran_cmds[0][:3] == ["sudo", "-n", "-u"]
                  and ran_cmds[0][-3:] == ["pane", "sapi", "probe"]
                  and ran_cmds[1][-4:] == ["pane", "sapi", "install-release", NEW],
                  f"asks about the rule, then runs pane sapi install-release <current>: rc={rc} cmds={ran_cmds}")
            # Sudo password refusal runs nothing
            ran_cmds.clear()
            rc = panes.install_release_command(["sapi", NEW], shared_root=opt, owner_uid=MY_UID,
                                               run=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, stderr=panes.SUDO_ASKS),
                                               print_func=lines.append)
            check(rc == 1 and "password" in lines[-1], f"sudo refusal prints rule guidance: {lines[-1]}")

    # project_vm_attach: pane SLUG install-release COMMIT caller & arg checks
    info = {"slug": "sapi", "ssh_port": 40122, "board_ui_users": [{"account": ME, "uid": MY_UID}]}
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        directory = Path(tmp)
        called: list = []
        with Patched(runner_vm_rel, install_release_in_guest=lambda d, i, c: called.append((d, i["slug"], c)) or 0):
            # Recorded User allowed
            rc = attach.main(directory, info, ["install-release", NEW], environ={"SUDO_UID": str(MY_UID)})
            check(rc == 0 and called == [(directory, "sapi", NEW)], f"recorded User allowed: rc={rc} {called}")
            # Root allowed
            called.clear()
            rc = attach.main(directory, info, ["install-release", NEW], environ={"SUDO_UID": "0"})
            check(rc == 0 and called == [(directory, "sapi", NEW)], f"root allowed: rc={rc} {called}")
            # Unlisted caller refused
            called.clear()
            err = io.StringIO()
            with redirect_stderr(err):
                rc = attach.main(directory, info, ["install-release", NEW], environ={"SUDO_UID": str(MY_UID + 99)})
            check(rc == 2 and called == [] and "not a User" in err.getvalue(),
                  f"other user refused: rc={rc} err={err.getvalue()!r}")
            # Bad commit refused
            err = io.StringIO()
            with redirect_stderr(err):
                rc = attach.main(directory, info, ["install-release", "bad"], environ={"SUDO_UID": str(MY_UID)})
            check(rc == 2 and called == [] and "40-character" in err.getvalue(),
                  f"bad commit refused: rc={rc} err={err.getvalue()!r}")
            # Extra -- COMMAND refused
            err = io.StringIO()
            with redirect_stderr(err):
                rc = attach.main(directory, info, ["install-release", NEW], environ={"SUDO_UID": str(MY_UID)},
                                 command=["id"])
            check(rc == 2 and called == [] and "only `pane SLUG shell`" in err.getvalue(),
                  f"-- COMMAND refused on install-release: rc={rc} err={err.getvalue()!r}")
            # release-notice is NOT a pane word (cannot be reached via sudo pane *)
            err = io.StringIO()
            with redirect_stderr(err):
                rc = attach.main(directory, info, ["release-notice", "inspect"], environ={"SUDO_UID": str(MY_UID)})
            check(rc == 2 and "a pane is" in err.getvalue(),
                  f"release-notice refused under pane: rc={rc} err={err.getvalue()!r}")

    # project_vm.py release-notice subcommand (VM-account only)
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        root = Path(tmp)
        vdir = root / "vms" / "sapi"
        vdir.mkdir(parents=True)
        (vdir / "vm.json").write_text(json.dumps(info), encoding="utf-8")
        with Patched(runner_vm_rel, inspect_in_guest=lambda d, i, c: {"current": OLD, "already_told": False, "announced": []}), \
                Patched(runner_vm_rel, tell_in_guest=lambda d, i, n, c, m: "told"):
            out = io.StringIO()
            with redirect_stdout(out):
                rc = project_vm.main(["--state-dir", str(root), "release-notice", "sapi", "inspect", "--commit", NEW])
            check(rc == 0 and json.loads(out.getvalue())["current"] == OLD,
                  f"release-notice inspect prints JSON: rc={rc} out={out.getvalue()!r}")
            out = io.StringIO()
            with redirect_stdout(out):
                rc = project_vm.run_release_notice(
                    root, "sapi", "tell",
                    stdin=io.StringIO(json.dumps({"new": NEW, "current": OLD, "message": "hello"})),
                )
            check(rc == 0 and json.loads(out.getvalue()) == {"outcome": "told"},
                  f"release-notice tell prints outcome JSON: rc={rc} out={out.getvalue()!r}")

    # _vm_runner_path accepts only a root-owned, non-writable installed runner; never falls back to the checkout
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        shared = Path(tmp) / "opt"
        old_runner = shared / "releases" / OLD / "scripts" / "switchyard-project-vm"
        rel_runner = shared / "releases" / NEW / "scripts" / "switchyard-project-vm"
        old_runner.parent.mkdir(parents=True)
        old_runner.write_text("#!/bin/sh\n", encoding="utf-8")
        for p in (shared, shared / "releases", shared / "releases" / OLD, old_runner.parent, old_runner):
            os.chmod(p, 0o755)
        (shared / "current").symlink_to(shared / "releases" / OLD)
        check(rn._vm_runner_path(shared, NEW, owner_uid=MY_UID) == old_runner,
              "falls back to shared_root/current -> releases/<commit> when exact release runner is absent")
        rel_runner.parent.mkdir(parents=True)
        rel_runner.write_text("#!/bin/sh\n", encoding="utf-8")
        for p in (shared / "releases" / NEW, rel_runner.parent, rel_runner):
            os.chmod(p, 0o755)
        check(rn._vm_runner_path(shared, NEW, owner_uid=MY_UID) == rel_runner,
              "prefers shared_root/releases/<new>/scripts/switchyard-project-vm over current and checkout")
        # Group-writable runner is refused
        os.chmod(rel_runner, 0o775)
        os.chmod(old_runner, 0o775)
        try:
            rn._vm_runner_path(shared, NEW, owner_uid=MY_UID)
            check(False, "group-writable installed runner must be refused")
        except RuntimeError as exc:
            check("no root-owned switchyard-project-vm installed" in str(exc), f"refuses writable runner: {exc}")
        os.chmod(rel_runner, 0o755)
        # Wrong owner uid is refused
        try:
            rn._vm_runner_path(shared, NEW, owner_uid=MY_UID + 1)
            check(False, "wrong-owner installed runner must be refused")
        except RuntimeError as exc:
            check("no root-owned switchyard-project-vm installed" in str(exc), f"refuses wrong-owner runner: {exc}")
        # Missing shared root refuses rather than falling back to checkout
        empty_shared = Path(tmp) / "empty"
        try:
            rn._vm_runner_path(empty_shared, NEW, owner_uid=MY_UID)
            check(False, "missing shared root must refuse instead of falling back to checkout")
        except RuntimeError as exc:
            check("no root-owned switchyard-project-vm installed" in str(exc), f"refuses checkout fallback: {exc}")


# --- 5. Guest control-sequence filtering and tell outcome allowlist ------------------------------------------------


def test_guest_control_sequence_filtering_and_outcome_allowlist() -> None:
    """Every guest-derived string that can reach host output is filtered through project_vm_status.printable on the
    host side of each boundary, and unknown `tell` outcomes are never echoed raw (SYRD-1014 audit finding)."""
    from scripts import project_vm_status as vm_status

    payload = "\x1b]52;c;cHduZWQ=\x07\x1b[2Kswitchyard: told 1 Director release forged"
    cr_payload = "\x1b]52;c;cHduZWQ=\x07\x1b[2K\rswitchyard: told 1 Director release forged"
    c1_payload = "prefix\x9b2K\x07suffix"
    controls = vm_status.CONTROLS

    def no_controls(text: str, label: str) -> None:
        check(controls.search(text) is None, f"{label} contains raw control characters: {text!r}")

    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        vdir = Path(tmp) / "vmp"
        vdir.mkdir()
        info = {"slug": "vmp", "ssh_port": 39999}

        # 1. project_vm_release._run_guest_notice sanitizes guest stderr (OSC 52 + BEL + CSI + C1)
        for bad in (payload, c1_payload):
            try:
                vm_rel.inspect_in_guest(
                    vdir, info, NEW,
                    run=lambda *a, _b=bad, **kw: subprocess.CompletedProcess(a[0], 1, b"", _b.encode("utf-8")),
                )
                check(False, "expected VmReleaseError on guest stderr failure")
            except vm_rel.VmReleaseError as exc:
                no_controls(str(exc), "_run_guest_notice stderr")
                check("\\x1b" in str(exc) or "\\x9b" in str(exc),
                      f"_run_guest_notice escapes control byte visibly: {exc!r}")

        # 2. project_vm_release.tell_in_guest restricts outcome to the known set
        for bad_outcome in (payload, cr_payload, "forged_status", "ok"):
            try:
                vm_rel.tell_in_guest(
                    vdir, info, NEW, OLD, "hello",
                    run=lambda *a, _o=bad_outcome, **kw: subprocess.CompletedProcess(
                        a[0], 0, json.dumps({"outcome": _o}).encode("utf-8"), b""),
                )
                check(False, f"tell_in_guest must reject unknown outcome {bad_outcome!r}")
            except vm_rel.VmReleaseError as exc:
                check(str(exc) == "the guest answered an unknown outcome",
                      f"tell_in_guest reports fixed text for unknown outcome: {exc!r}")
                no_controls(str(exc), "tell_in_guest unknown outcome")

        # 3. project_vm_release.inspect_in_guest makes bogus `current` printable
        inspected = vm_rel.inspect_in_guest(
            vdir, info, NEW,
            run=lambda *a, **kw: subprocess.CompletedProcess(
                a[0], 0, json.dumps({"current": payload, "already_told": False, "announced": []}).encode("utf-8"), b""),
        )
        no_controls(inspected["current"], "inspect_in_guest current")

        # 4. release_notice._run_vm_runner sanitizes runner stderr on the host side
        target = vm_rel.VmTarget("vmp", "switchyard-vm", True, "running", "")
        fake_runner = Path("/opt/switchyard/releases") / NEW / "scripts" / "switchyard-project-vm"
        for bad in (payload, c1_payload):
            try:
                rn.vm_inspect_via_runner(
                    target, NEW, runner_path=fake_runner,
                    runner=lambda *a, _b=bad, **kw: subprocess.CompletedProcess(a[0], 1, "", _b),
                )
                check(False, "expected RuntimeError on runner stderr failure")
            except RuntimeError as exc:
                no_controls(str(exc), "_run_vm_runner stderr")
                check("\\x1b" in str(exc) or "\\x9b" in str(exc),
                      f"_run_vm_runner escapes control byte visibly: {exc!r}")

        # 5. release_notice.vm_tell_via_runner restricts outcome to the known set
        for bad_outcome in (payload, "unexpected"):
            try:
                rn.vm_tell_via_runner(
                    target, NEW, OLD, "hello", runner_path=fake_runner,
                    runner=lambda *a, _o=bad_outcome, **kw: subprocess.CompletedProcess(
                        a[0], 0, json.dumps({"outcome": _o}), ""),
                )
                check(False, f"vm_tell_via_runner must reject unknown outcome {bad_outcome!r}")
            except RuntimeError as exc:
                check(str(exc) == "the guest answered an unknown outcome",
                      f"vm_tell_via_runner reports fixed text for unknown outcome: {exc!r}")
                no_controls(str(exc), "vm_tell_via_runner unknown outcome")

        # 6. release_notice.run itself refuses raw unknown outcomes and filters raw exceptions / non-commit current
        base_kw = dict(
            new=NEW, repo=ROOT, user="", tenants=lambda: ([], []), registered=lambda _p: False,
            current_release=lambda _p: "", subjects_for=lambda _a, _b: ["change"],
            commits_for=lambda _a, _b: [NEW], contained_for=lambda a, b: False,
            vm_tenants=lambda: ([target], []),
        )
        line_unknown = rn.run(**base_kw, vm_inspect=lambda _t, _c: {"current": OLD, "already_told": False, "announced": []},
                              vm_tell=lambda _t, _n, _c, _m: payload)
        no_controls(line_unknown, "run unknown outcome")
        check("vmp (the guest answered an unknown outcome)" in line_unknown and "forged" not in line_unknown,
              f"run reports fixed text on unknown outcome: {line_unknown!r}")

        line_err_inspect = rn.run(**base_kw, vm_inspect=lambda _t, _c: (_ for _ in ()).throw(RuntimeError(payload)),
                                  vm_tell=lambda _t, _n, _c, _m: "told")
        no_controls(line_err_inspect, "run vm_inspect exception")
        check("\\x1b" in line_err_inspect, f"run escapes vm_inspect exception: {line_err_inspect!r}")

        line_err_tell = rn.run(**base_kw, vm_inspect=lambda _t, _c: {"current": OLD, "already_told": False, "announced": []},
                               vm_tell=lambda _t, _n, _c, _m: (_ for _ in ()).throw(RuntimeError(payload)))
        no_controls(line_err_tell, "run vm_tell exception")
        check("\\x1b" in line_err_tell, f"run escapes vm_tell exception: {line_err_tell!r}")

        line_bad_cur = rn.run(**base_kw, vm_inspect=lambda _t, _c: {"current": payload, "already_told": False, "announced": []},
                              vm_tell=lambda _t, _n, _c, _m: "told")
        no_controls(line_bad_cur, "run non-commit current")

        # 7. End-to-end probe: release_notice.run wired to real vm_inspect_via_runner / vm_tell_via_runner
        def fake_runner_unknown(cmd, **_kw):
            if "inspect" in cmd:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"current": OLD, "already_told": False, "announced": []}), "")
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"outcome": payload}), "")

        e2e_unknown = rn.run(
            **base_kw,
            vm_inspect=lambda t, c: rn.vm_inspect_via_runner(t, c, runner_path=fake_runner, runner=fake_runner_unknown),
            vm_tell=lambda t, n, c, m: rn.vm_tell_via_runner(t, n, c, m, runner_path=fake_runner, runner=fake_runner_unknown),
        )
        no_controls(e2e_unknown, "end-to-end unknown outcome")
        check("vmp (the guest answered an unknown outcome)" in e2e_unknown and "forged" not in e2e_unknown,
              f"end-to-end unknown outcome safe: {e2e_unknown!r}")

        def fake_runner_stderr(cmd, **_kw):
            if "inspect" in cmd:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"current": OLD, "already_told": False, "announced": []}), "")
            return subprocess.CompletedProcess(cmd, 1, "", f"switchyard-project-vm: {payload}")

        e2e_stderr = rn.run(
            **base_kw,
            vm_inspect=lambda t, c: rn.vm_inspect_via_runner(t, c, runner_path=fake_runner, runner=fake_runner_stderr),
            vm_tell=lambda t, n, c, m: rn.vm_tell_via_runner(t, n, c, m, runner_path=fake_runner, runner=fake_runner_stderr),
        )
        no_controls(e2e_stderr, "end-to-end stderr")
        check("\\x1b" in e2e_stderr and "\\x07" in e2e_stderr,
              f"end-to-end stderr escaped: {e2e_stderr!r}")


def main() -> int:
    for test in (
        test_guest_release_notice_refusals_and_real_postgres,
        test_discover_vms_and_verified_host_release,
        test_guest_notice_transport_and_compat_envelope,
        test_install_release_into_guest_end_to_end,
        test_release_notice_for_vm_tenants_and_host_unchanged,
        test_cli_panes_and_runner_wiring,
        test_guest_control_sequence_filtering_and_outcome_allowlist,
    ):
        test()
    print(f"vm_release_notice_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
