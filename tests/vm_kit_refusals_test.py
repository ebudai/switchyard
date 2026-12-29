#!/usr/bin/env python3
"""SYRD-857: the review VM kit's test-tenant path is refused outside a kit VM, and every VM it starts is bounded.

No KVM is needed here (tests/vm_kit_test.py boots a real VM):
- the stand-in Codex and the role runner refuse wherever the kit's first-boot marker is not, and record nothing;
- inside a VM -- the marker pointed at a scratch file -- the stand-in signs in, trusts the folder it opens, fires the
  hooks Switchyard installed around every line, and runs a `!` line as its own child;
- the design artifact and workflow the kit writes load through the product's own validators;
- a VM's supervisor powers it off at its lifetime, and `down` stops a running one, then proves it gone, with a fake
  qemu standing in for the real one. A supervisor killed outright takes its qemu with it;
- a supervisor signalled by a wrapper ending (switchyard-bounded: SIGINT, SIGTERM, SIGKILL five seconds apart) stops
  its qemu and leaves nothing, before the SIGKILL; `boot` refuses a state directory whose QMP socket path qemu could
  not bind (SYRD-903).
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import fcntl
import io
import json
import os
import pty
import select
import shutil
import signal
import socket
import struct
import subprocess
import fixture_processes  # SYRD-1252: the stand-ins are started through it
import sys
import tempfile
import termios
import threading
import time
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
KIT = ROOT / "tests" / "vm_kit"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(KIT))
sys.dont_write_bytecode = True  # importing the kit, or the stand-in as a module, leaves nothing in the kit
import vm_kit  # noqa: E402
from scripts.ticket_board import bounded_exec, pane_composer  # noqa: E402

CHECKS = 0


def check(condition: object, detail: str) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


def load_standin():
    loader = importlib.machinery.SourceFileLoader("codex_standin", str(KIT / "standins" / "codex"))
    spec = importlib.util.spec_from_loader("codex_standin", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def run_standin(module, argv: list[str], *, stdin: str = "") -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    saved = sys.stdin
    sys.stdin = io.StringIO(stdin)
    try:
        with redirect_stdout(out), redirect_stderr(err):
            try:
                code = module.main(argv)
            except SystemExit as exc:
                code = exc.code
    finally:
        sys.stdin = saved
    return code, out.getvalue(), err.getvalue()


def test_standin_refuses_outside_a_kit_vm() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        home.mkdir()
        env = {"PATH": "/usr/bin:/bin", "HOME": str(home),
               **({"PYTHONPATH": os.environ["PYTHONPATH"]} if os.environ.get("PYTHONPATH") else {})}
        if not Path(vm_kit.MARKER).exists():  # this host is no kit VM: the real file refuses here
            for argv in (["login", "status"], ["--version"], []):
                done = subprocess.run([str(KIT / "standins" / "codex"), *argv], cwd=tmp, env=env, text=True,
                                      capture_output=True, input="hello\n", timeout=60)
                check(done.returncode == 3 and "not a switchyard-test-vm review VM" in done.stderr
                      and "Logged in" not in done.stdout,
                      f"the stand-in refuses `codex {' '.join(argv)}` on a host without the kit's marker: {done}")
            check(not (home / ".codex").exists(), "and records nothing: no trust, no config")
        module = load_standin()
        module.HOME = home / ".codex"
        module.MARKER = Path(tmp) / "marker"
        module.MARKER_OWNER = os.getuid()  # this marker's owner passes: its text is what differs
        module.MARKER.write_text("switchyard-test-vm\n")
        code, out, err = run_standin(module, ["login", "status"])
        check(code == 3 and "Logged in" not in out, f"a marker without the kit's exact text is refused too: {err}")
        module.MARKER.unlink()
        os.chdir(tmp)
        code, out, err = run_standin(module, [], stdin="hello\n")
        check(code == 3 and not (home / ".codex").exists(), "a pane start outside a kit VM trusts nothing")


def test_role_runner_refuses_outside_a_kit_vm() -> None:
    if Path(vm_kit.MARKER).exists():
        return
    done = subprocess.run([sys.executable, "-B", str(KIT / "role_run.py"), "vmt", "director", "--", "true"],
                          text=True, capture_output=True, timeout=60)
    check(done.returncode != 0 and "not a switchyard-test-vm review VM" in done.stderr,
          f"role_run refuses on a host without the kit's marker: {done}")


def load_role_run():
    spec = importlib.util.spec_from_file_location("role_run_under_test", KIT / "role_run.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_marker_is_roots_exact_text_never_through_a_link() -> None:
    standin, role_run = load_standin(), load_role_run()
    check(standin.MARKER_TEXT == role_run.MARKER_TEXT == vm_kit.MARKER_TEXT and
          standin.MARKER_OWNER == role_run.MARKER_OWNER == 0,
          "the kit writes, and both readers require, one text, owned by root")
    for label, module in (("the stand-in", standin), ("role_run", role_run)):
        with tempfile.TemporaryDirectory() as tmp:
            good = Path(tmp) / "marker"
            good.write_text(vm_kit.MARKER_TEXT)
            module.MARKER_OWNER = 0
            check(not module.marker_holds(good), f"{label}: the kit's text in a file root does not own is refused")
            module.MARKER_OWNER = os.getuid()  # the owner it requires, pointed at this suite's own account
            check(module.marker_holds(good), f"{label}: the kit's text, owned as required, is the marker")
            other = Path(tmp) / "other"
            other.write_text(vm_kit.MARKER_TEXT.upper())
            check(not module.marker_holds(other), f"{label}: other text, owned as required, is refused")
            longer = Path(tmp) / "longer"
            longer.write_text(vm_kit.MARKER_TEXT + "and more\n")
            check(not module.marker_holds(longer), f"{label}: the kit's text and more is refused")
            link = Path(tmp) / "link"
            link.symlink_to(good)
            check(not module.marker_holds(link), f"{label}: a link to the marker is refused, never followed")
            os.mkfifo(Path(tmp) / "fifo")
            answer: list[bool] = []
            reader = threading.Thread(target=lambda: answer.append(module.marker_holds(Path(tmp) / "fifo")),
                                      daemon=True)
            reader.start()
            reader.join(10)
            check(answer == [False], f"{label}: a FIFO is refused at once, without hanging: {answer}")
            check(not module.marker_holds(Path(tmp) / "absent"), f"{label}: no marker, no VM")


def test_standin_draws_what_is_typed_as_codex_does() -> None:
    """SYRD-1223: on a terminal, a notice longer than a row is one the listener can read back whole, so it presses Enter."""
    with tempfile.TemporaryDirectory() as tmp:
        ours, theirs = pty.openpty()
        fcntl.ioctl(theirs, termios.TIOCSWINSZ, struct.pack("HHHH", 38, 80, 0, 0))
        code = (f"import sys; sys.path[:0] = [{str(ROOT / 'tests')!r}]; import os, termios, time; from pathlib import Path; import vm_kit_refusals_test as t\n"
                "real_tcsetattr = termios.tcsetattr\n"
                "def slow_tcsetattr(fd, when, attrs):\n"
                "    if not (attrs[3] & (termios.ICANON | termios.ECHO)):\n"
                "        time.sleep(0.3)\n"  # SYRD-1286: widen the window before ECHO/ICANON are off
                "    return real_tcsetattr(fd, when, attrs)\n"
                "termios.tcsetattr = slow_tcsetattr\n"
                f"m = t.load_standin(); m.HOME = Path({tmp!r}); m.MARKER = m.HOME / 'marker'; m.MARKER.write_text(m.MARKER_TEXT)\n"
                "m.MARKER_OWNER = os.getuid(); raise SystemExit(m.main([]))")
        pane = subprocess.Popen([sys.executable, "-c", code], stdin=theirs, stdout=theirs, stderr=theirs, cwd=tmp)
        os.close(theirs)
        shown = ""

        def until(text: str) -> str:
            nonlocal shown
            while text not in shown:
                ready, _, _ = select.select([ours], [], [], 60)
                check(ready, f"the pane shows {text!r}: {shown!r}")
                shown += os.read(ours, 65536).decode()
            return shown

        try:
            until("ready (switchyard-test-vm)\r\n> ")
            for notice in ("VMT-1 -- vm_kit delivery probe entered Implementation. Testing is in batches: " + "run only these " * 8 + "end-1",
                           "short and " + "x" * 200 + " end-2"):
                shown = "> "
                os.write(ours, notice.encode())
                until("end-" + notice[-1])
                rows = shown.replace("\r", "").split("\n")
                check(len(rows) > 1 and all(len(row) < 80 for row in rows), f"further rows are drawn: {rows}")
                said = pane_composer.verdict("\n".join(rows), len(rows[-1]), len(rows) - 1, notice)
                check(said == "typed", f"read back whole, not as {said}: {rows}")
                os.write(ours, b"\r")
                until(f"received {len(notice)} characters")
                until("\r\n> ")
            shown = ""
            os.write(ours, b"left unsent " * 12 + b"\x15" + "kept \u00e9".encode() + b"\r")
            until("received 6 characters")
            os.write(ours, b"!test -t 0 && stty -a | grep -c ' icanon'\r")
            until("\r\n1\r\n")
            os.write(ours, b"/exit\r")
            check(pane.wait(60) == 0, "/exit ends the pane")
        finally:
            pane.kill()
            pane.wait()
            os.close(ours)


def test_standin_inside_a_kit_vm() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        module = load_standin()
        module.MARKER = tmp_path / "marker"
        module.MARKER.write_text(vm_kit.MARKER_TEXT)
        module.MARKER_OWNER = os.getuid()  # stands in for root: the suite cannot make a root-owned file
        module.HOME = tmp_path / "home" / ".codex"
        module.HOME.mkdir(parents=True)
        events = tmp_path / "events.jsonl"
        recorder = tmp_path / "record-hook"
        recorder.write_text(f"#!{sys.executable}\nimport json, sys\n"
                            f"open({str(events)!r}, 'a').write(json.dumps(json.load(sys.stdin)) + '\\n')\n")
        recorder.chmod(0o755)
        hook = str(recorder)
        (module.HOME / "hooks.json").write_text(json.dumps({"hooks": {
            event: [{"hooks": [{"type": "command", "command": hook}]}]
            for event in ("SessionStart", "UserPromptSubmit", "Stop")}}))
        code, out, _ = run_standin(module, ["login", "status"])
        check(code == 0 and "Logged in" in out, f"in a kit VM it is signed in: {out}")
        work = tmp_path / "work"
        work.mkdir()
        os.chdir(work)
        ran = tmp_path / "ran"
        code, out, _ = run_standin(module, [], stdin=f"a notification\n!echo from-the-pane >{ran}\n/exit\n")
        check(code == 0, f"/exit ends the pane: {code}")
        config = (module.HOME / "config.toml").read_text() if (module.HOME / "config.toml").exists() else ""
        check(f'[projects."{work}"]\ntrust_level = "trusted"' in config,
              f"the folder it opened is trusted as Codex records it: {config}")
        seen = [json.loads(line) for line in events.read_text().splitlines()]
        check([e["hook_event_name"] for e in seen] == ["SessionStart", "UserPromptSubmit", "Stop", "UserPromptSubmit",
                                                       "Stop"],
              f"SessionStart once, then UserPromptSubmit and Stop around each line: {seen}")
        check(len({e["session_id"] for e in seen}) == 1 and all(e["cwd"] == str(work) for e in seen),
              "one session, the pane's directory, in every payload")
        check(ran.exists() and ran.read_text().strip() == "from-the-pane", "a ! line runs as a shell command in the pane")
        check("received 14 characters" in out, f"a delivered line is read like a prompt: {out}")


def test_kit_artifacts_load_through_the_product() -> None:
    from scripts import team_launcher as launcher
    from scripts.ticket_board.workflow_config import validate

    workflow = vm_kit.tenant_workflow(ROOT, "vmt")
    validated = validate(workflow)
    check(validated["project"] == "vmt" and all(
        r.get("runtime") in (None, "codex") for r in validated["roles"]),
        "the declared workflow validates, for the tenant, with every running role on the stand-in Codex")
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "vmt-project.json"
        path.write_text(json.dumps(vm_kit.tenant_artifact("vmt", workflow)))
        artifact = launcher.load_project_design_artifact(path)
    targets = {r["name"] for r in workflow["roles"] if r.get("active") and r.get("target")}
    check({role for role, _cli in artifact.role_clis} == targets and {cli for _r, cli in artifact.role_clis} == {"codex"},
          f"the design artifact loads, naming exactly the workflow's pane roles, all on codex: {artifact.role_clis}")
    for slug in ("Bad", "9lives", "a-b", ""):
        try:
            vm_kit.tenant(Path(tmp), "nothing", slug, repo=ROOT)
        except SystemExit as exc:
            check("slug" in str(exc), f"a slug the kit does not make is refused before anything: {slug!r}: {exc}")
        else:
            check(False, f"slug {slug!r} was accepted")


def test_the_scripts_run_in_the_vm_parse_and_keep_install_status() -> None:
    install = vm_kit.install_script("0" * 40, ["codex"])
    tenant = vm_kit.tenant_script("vmt", ["sudo", "switchyard", "new", "--from", "/home/operator/vmt-project.json"])
    for label, script in (("install", install), ("tenant", tenant)):
        done = subprocess.run(["bash", "-n"], input=script, text=True, capture_output=True, timeout=30)
        check(done.returncode == 0, f"the {label} script is valid bash: {done.stderr}")
    check("python-pillow" in install and "--noconfirm" in install,
          "every package the prerequisites script would ask about is installed first, without a question")
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        (tmp_path / "sudo").write_text('#!/bin/sh\nexec "$@"\n')
        (tmp_path / "install").write_text('#!/bin/sh\nprintf "Proceed? [Y/n] "; read -r a; [ "$a" = y ] && exit 7; exit 9\n')
        for tool in ("sudo", "install"):
            (tmp_path / tool).chmod(0o755)
        lines = install.splitlines()
        tail = "\n".join(lines[lines.index("set +e +o pipefail"):]).replace("$(echo \"$EPOCHREALTIME - $start\" | bc)", "0").replace(
            "$(readlink /opt/switchyard/current)", "(the VM's release)")  # nothing of this host's
        done = subprocess.run(["bash", "-c", "set -euo pipefail; start=0; HOME=" + tmp + "\n" + tail], cwd=tmp,
                              env={"PATH": f"{tmp}:/usr/bin:/bin"}, text=True, capture_output=True, timeout=30)
        check(done.returncode == 7 and "install rc=7" in done.stdout,
              f"./install's question is answered yes, and its own status is the script's: {done.returncode} {done.stdout}")


def keygen(path: Path) -> None:
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(path)], check=True,
                   stdin=subprocess.DEVNULL, timeout=60)


def test_the_guest_host_key_is_seeded_and_pinned() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        keygen(directory / vm_kit.HOST_KEY)
        config = vm_kit.cloud_config(directory, "pin", "ssh-ed25519 AAAA operator")
        check(config["ssh_keys"] == {"ed25519_private": (directory / vm_kit.HOST_KEY).read_text(),
                                     "ed25519_public": (directory / f"{vm_kit.HOST_KEY}.pub").read_text().strip()}
              and config["ssh_genkeytypes"] == [] and config["ssh_deletekeys"] is True,
              "the guest's sshd gets the host key made on the host, and generates none of its own")
        marker = config["write_files"][0]
        check(marker["path"] == vm_kit.MARKER and marker["owner"] == "root:root"
              and marker["content"] == vm_kit.MARKER_TEXT, "the marker is written root's, with the kit's text")
        vm_kit.pin_host_key(directory, "pin")
        options = vm_kit.ssh_options(directory, {"name": "pin", "port": 1})
        check("StrictHostKeyChecking=yes" in options and f"UserKnownHostsFile={directory / 'known_hosts'}" in options
              and "HostKeyAlias=switchyard-test-vm-pin" in options and "StrictHostKeyChecking=no" not in options,
              f"ssh and scp believe only the pinned key, from the VM's own known_hosts: {options}")
        check(options[:2] == ["-F", "/dev/null"], "and read no ssh config that could loosen that")


def test_a_guest_showing_another_host_key_is_refused() -> None:
    """A real sshd on loopback, as another account binding the VM's port first would be."""
    sshd = Path("/usr/sbin/sshd")
    check(sshd.is_file(), "this suite needs OpenSSH's sshd, to stand in for a guest")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        directory = root / "vms" / "pin"
        directory.mkdir(parents=True)
        directory.chmod(0o700)
        for key in ("key", vm_kit.HOST_KEY):
            keygen(directory / key)
        vm_kit.pin_host_key(directory, "pin")
        keygen(root / "impostor")
        port = vm_kit.free_port()
        info = {"name": "pin", "port": port}
        for label, host_key in (("the seeded key", directory / vm_kit.HOST_KEY), ("another key", root / "impostor")):
            config = root / "sshd_config"
            config.write_text(f"Port {port}\nListenAddress 127.0.0.1\nHostKey {host_key}\nPidFile {root}/sshd.pid\n"
                              "UsePAM no\nStrictModes no\nAuthorizedKeysFile none\nPasswordAuthentication no\n")
            server = subprocess.Popen([str(sshd), "-f", str(config), "-D", "-e"], stdin=subprocess.DEVNULL,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                                      # sshd writes its title over its environment, the run's mark with it (SYRD-1270)
                                      preexec_fn=fixture_processes.child_dies_with_this_process())
            try:
                for _ in range(100):
                    with socket.socket() as probe:
                        if probe.connect_ex(("127.0.0.1", port)) == 0:
                            break
                    time.sleep(0.05)
                ran = root / "ran"
                done = vm_kit.ssh(directory, info, ["touch", str(ran)], timeout=30, check=False, capture=True)
                pushed = subprocess.run(["scp", "-q", *vm_kit.ssh_options(directory, info), "-P", str(port),
                                         str(directory / "known_hosts"), f"{vm_kit.USER}@127.0.0.1:"],
                                        capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30)
            finally:
                server.terminate()
                server.wait(timeout=30)
            verified = "Host key verification failed" not in done.stderr + pushed.stderr
            if label == "the seeded key":
                check(done.returncode != 0 and verified and "Permission denied" in done.stderr,
                      f"showing the seeded key, the server is believed (and only then refuses the login): {done}")
            else:
                check(done.returncode == 255 and not verified and "Permission denied" not in done.stderr
                      and pushed.returncode != 0 and not ran.exists(),
                      f"showing another key, ssh and scp stop before sending anything: {done} {pushed}")


def boot_stand_ins(root: Path, *, qemu: str, real_qemu_img: bool = False) -> Path:
    """Fakes for everything boot runs but a real VM: qemu (given), qemu-img (unless the real one is wanted), and an
    ssh nobody answers."""
    bin_dir = root / "bin"
    bin_dir.mkdir()
    fakes = [("qemu-system-x86_64", qemu), ("ssh", "#!/bin/sh\nexit 255\n")]
    if not real_qemu_img:
        fakes.append(("qemu-img", '#!/bin/sh\nfor a; do last2=$prev; prev=$a; done\n: > "$last2"\n'))
    for name, body in fakes:
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    return bin_dir


def run_check(root: Path, bin_dir: Path, name: str) -> tuple[str, str]:
    image = root / "base.qcow2"
    if not image.exists():
        image.write_text("not an image")
    saved_path, saved_access = os.environ.get("PATH", ""), vm_kit.os.access
    os.environ["PATH"] = f"{bin_dir}:{saved_path}"
    vm_kit.os.access = lambda path, mode: True if str(path) == "/dev/kvm" else saved_access(path, mode)
    out = io.StringIO()
    try:
        with redirect_stdout(out):
            vm_kit.check(root, repo=ROOT, commit="HEAD", name=name, slug="vmt", image=str(image), keep_logs=None,
                         lifetime=60)
    except SystemExit as exc:
        return str(exc), out.getvalue()
    finally:
        os.environ["PATH"], vm_kit.os.access = saved_path, saved_access
    return "", out.getvalue()


def test_check_ends_with_down_when_qemu_dies_during_boot() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        bin_dir = boot_stand_ins(root, qemu="#!/bin/sh\nexit 1\n")
        error, out = run_check(root, bin_dir, "dies")
        check("qemu ended during boot" in error, f"check says qemu ended during boot: {error}")
        check("dies: gone" in out and not (root / "vms" / "dies").exists(),
              f"and it still ends with down: the VM's directory is gone, and said to be: {out}")


def test_an_early_boot_failure_says_why_and_leaves_nothing() -> None:
    """Before boot records anything: an image qemu-img cannot use, and a host with no tool to build the seed."""
    real_which = vm_kit.shutil.which
    for label, real_qemu_img, which, cause in (
            ("an unusable --image", True, real_which, "not in qcow2 format"),
            ("no ISO tool", False, lambda name, *a, **k: None if name in ("xorriso", "mkisofs", "genisoimage")
             else real_which(name, *a, **k), "building the seed needs xorriso, mkisofs or genisoimage")):
        if real_qemu_img and not real_which("qemu-img"):
            check(False, "this case needs the real qemu-img")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = boot_stand_ins(root, qemu="#!/bin/sh\nexit 1\n", real_qemu_img=real_qemu_img)
            vm_kit.shutil.which = which
            try:
                for attempt in ("first", "again, under the same name"):
                    error, out = run_check(root, bin_dir, "early")
                    check(cause in error and "boot it first" not in error and "already exists" not in error,
                          f"{label}, {attempt}: the real cause is the error: {error}")
                    check(not (root / "vms" / "early").exists(),
                          f"{label}, {attempt}: no vms/early is left, keys and all: "
                          f"{sorted(p.name for p in (root / 'vms').glob('*/*'))}")
            finally:
                vm_kit.shutil.which = real_which


def test_boot_itself_removes_what_an_early_failure_left() -> None:
    """boot alone, not through check: its own cleanup, before anything of the VM runs."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        image = root / "base.qcow2"
        image.write_text("not an image")
        real_access, real_which = vm_kit.os.access, vm_kit.shutil.which
        vm_kit.os.access = lambda path, mode: True if str(path) == "/dev/kvm" else real_access(path, mode)
        vm_kit.shutil.which = lambda name, *a, **k: None if name in ("xorriso", "mkisofs", "genisoimage") \
            else real_which(name, *a, **k)
        try:
            vm_kit.boot(root, "alone", image=str(image), cpus=1, mem=64, lifetime=60)
        except SystemExit as exc:
            check("building the seed needs" in str(exc), f"boot's own error is the one raised: {exc}")
        else:
            check(False, "boot went on without a seed")
        finally:
            vm_kit.os.access, vm_kit.shutil.which = real_access, real_which
        check(not (root / "vms" / "alone").exists(), "and boot itself removed the directory it made, keys and all")


def test_a_failed_cleanup_is_said_as_well_never_instead() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        bin_dir = boot_stand_ins(root, qemu="#!/bin/sh\nexit 1\n")
        real_down = vm_kit.down

        def failing_down(*args, **kwargs):
            raise vm_kit.KitError("cleanup could not finish")

        vm_kit.down = failing_down
        err = io.StringIO()
        try:
            with redirect_stderr(err):
                error, _ = run_check(root, bin_dir, "twice")
        finally:
            vm_kit.down = real_down
            if (root / "vms" / "twice").exists():
                real_down(root, "twice", wait=1)
        check("qemu ended during boot" in error and "cleanup could not finish" not in error,
              f"the boot's own error is the one check raises: {error}")
        check("taking it down failed too" in err.getvalue() and "cleanup could not finish" in err.getvalue(),
              f"and the cleanup's failure is said as well: {err.getvalue()}")


def test_down_and_list_handle_a_directory_with_nothing_recorded() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        stray = root / "vms" / "half"
        stray.mkdir(parents=True)
        for leftover in ("key", "key.pub", vm_kit.HOST_KEY, "known_hosts", "seed.iso"):
            (stray / leftover).write_text("x")
        out = io.StringIO()
        with redirect_stdout(out):
            vm_kit.list_vms(root)
        check("half\tincomplete" in out.getvalue(), f"list shows a VM directory with nothing recorded: {out.getvalue()}")
        out = io.StringIO()
        try:
            with redirect_stdout(out):
                vm_kit.down(root, "half", wait=1)
        except SystemExit as exc:
            out.write(f"refused: {exc}")
        check("half: gone" in out.getvalue() and not stray.exists(),
              f"and down removes it, since nothing of it ever ran: {out.getvalue()}")


def test_check_never_takes_down_a_vm_it_did_not_make() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        theirs = root / "vms" / "taken"
        theirs.mkdir(parents=True)
        (theirs / "vm.json").write_text(json.dumps({"name": "taken", "supervisor": 0}))
        bin_dir = boot_stand_ins(root, qemu="#!/bin/sh\nexit 1\n")
        error, out = run_check(root, bin_dir, "taken")
        check("already exists" in error and (theirs / "vm.json").exists() and "gone" not in out,
              f"a VM of that name already there is refused and left exactly as it was: {error} {out}")


def test_names_and_lifetimes_are_refused() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for name in ("", "../x", "Upper", "-x", "a" * 33):
            try:
                vm_kit.vm_dir(root, name)
            except SystemExit as exc:
                check("VM name" in str(exc), f"VM name {name!r} is refused: {exc}")
            else:
                check(False, f"VM name {name!r} was accepted")
        looked: list[str] = []
        real_access = vm_kit.os.access
        vm_kit.os.access = lambda path, mode: looked.append(str(path)) or False  # nothing of this host is read
        try:
            vm_kit.boot(root, "x", image=str(root / "no-image"), cpus=1, mem=512, lifetime=0)
        except SystemExit as exc:
            check("every VM is bounded" in str(exc) and not any(root.iterdir()) and not looked,
                  f"a VM with no lifetime is refused first, before anything is looked at or made: {exc} {looked}")
        else:
            check(False, "a VM with no lifetime was booted")
        finally:
            vm_kit.os.access = real_access


LEFTOVERS = ("overlay.qcow2", "seed.iso", "key", "key.pub", vm_kit.HOST_KEY, f"{vm_kit.HOST_KEY}.pub")


def fake_vm(root: Path, name: str, *, lifetime: float) -> tuple[Path, dict]:
    """A VM directory as boot leaves it, with a fake qemu on PATH that just runs until stopped."""
    directory = root / "vms" / name
    directory.mkdir(parents=True)
    for leftover in LEFTOVERS:
        (directory / leftover).write_text("x")
    info = {"name": name, "port": 1, "cpus": 1, "mem": 64, "image": "none", "lifetime": lifetime,
            "deadline": time.time() + lifetime, "booted_at": time.time()}
    (directory / "vm.json").write_text(json.dumps(info))
    return directory, info


def fake_bin(root: Path) -> Path:
    bin_dir = root / "bin"
    bin_dir.mkdir(exist_ok=True)
    qemu = bin_dir / "qemu-system-x86_64"
    qemu.write_text(f"#!{sys.executable}\nimport time\nwhile True: time.sleep(1)\n")
    ssh = bin_dir / "ssh"
    ssh.write_text("#!/bin/sh\nexit 255\n")
    for tool in (qemu, ssh):
        tool.chmod(0o755)
    return bin_dir


def qemu_pid(directory: Path) -> int:
    try:
        return int((directory / "qemu.pid").read_text().strip())
    except (OSError, ValueError):
        return 0


def alive(pid: int) -> bool:
    """By signal 0, not /proc: a reparented qemu is no longer this suite's to read."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def start_supervisor(directory: Path, bin_dir: Path) -> subprocess.Popen:
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}"}
    supervisor = subprocess.Popen([sys.executable, "-B", str(KIT / "vm_kit.py"), "_supervise", str(directory)],
                                  env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, start_new_session=True)
    info = json.loads((directory / "vm.json").read_text())
    info["supervisor"] = supervisor.pid
    (directory / "vm.json").write_text(json.dumps(info))
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        qemu = qemu_pid(directory)
        if qemu and vm_kit.pid_runs(qemu, str(directory / "overlay.qcow2")):
            break
        time.sleep(0.05)
    return supervisor


def test_a_vm_ends_at_its_lifetime() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        directory, _ = fake_vm(root, "short", lifetime=2)
        supervisor = start_supervisor(directory, fake_bin(root))
        check(vm_kit.survivors(directory) == [supervisor.pid, qemu_pid(directory)],
              "its supervisor runs, and its qemu runs the VM's overlay")
        try:
            supervisor.wait(timeout=60)
        except subprocess.TimeoutExpired:
            supervisor.kill()
            check(False, "the supervisor outlived its VM's lifetime")
        ended = json.loads((directory / "ended.json").read_text())
        check(ended["reason"] == "lifetime reached", f"it powered the VM off at its lifetime: {ended}")
        check(not alive(qemu_pid(directory)) and not vm_kit.survivors(directory), "and its qemu has ended")
        check(not any((directory / f).exists() for f in LEFTOVERS),
              "and the overlay, seed and keys are gone")


def test_down_stops_a_running_vm_and_proves_it_gone() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        directory, _ = fake_vm(root, "long", lifetime=3600)
        bin_dir = fake_bin(root)
        supervisor = start_supervisor(directory, bin_dir)
        qemu = qemu_pid(directory)
        saved = os.environ.get("PATH", "")
        os.environ["PATH"] = f"{bin_dir}:{saved}"
        out = io.StringIO()
        try:
            with redirect_stdout(out):
                vm_kit.down(root, "long", wait=2)
        finally:
            os.environ["PATH"] = saved
        supervisor.wait(timeout=30)
        check("long: gone" in out.getvalue() and "stopped by request" in out.getvalue(),
              f"down stops a guest that does not power off, and says so: {out.getvalue()}")
        check(not directory.exists() and not alive(qemu) and not alive(supervisor.pid),
              "nothing of the VM is left: no supervisor, no qemu, no directory")
        try:
            vm_kit.down(root, "long")
        except SystemExit as exc:
            check("no VM named long" in str(exc), f"a VM already gone is said to be: {exc}")


def test_down_refuses_while_the_overlay_still_runs() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        directory, _ = fake_vm(root, "stray", lifetime=3600)
        qemu = fake_bin(root) / "qemu-system-x86_64"
        stray = subprocess.Popen([str(qemu), "-drive", f"file={directory / 'overlay.qcow2'},if=virtio"],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        (directory / "qemu.pid").write_text(f"{stray.pid}\n")  # what a supervisor that died uncleanly leaves
        try:
            deadline = time.monotonic() + 30
            while not vm_kit.pid_runs(stray.pid, str(directory / "overlay.qcow2")) and time.monotonic() < deadline:
                time.sleep(0.1)
            try:
                vm_kit.down(root, "stray", wait=1)
            except SystemExit as exc:
                check("still running" in str(exc) and (directory / "overlay.qcow2").exists(),
                      f"a qemu still running the overlay with no supervisor: down refuses and removes nothing: {exc}")
            else:
                check(False, "down removed a VM whose overlay a process still runs")
        finally:
            stray.kill()
            stray.wait()


def test_a_killed_supervisor_takes_its_qemu() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        directory, _ = fake_vm(root, "orphan", lifetime=3600)
        supervisor = start_supervisor(directory, fake_bin(root))
        qemu = qemu_pid(directory)
        check(qemu and vm_kit.pid_runs(qemu, str(directory / "overlay.qcow2")), "qemu runs")
        os.kill(supervisor.pid, signal.SIGKILL)
        supervisor.wait(timeout=30)
        deadline = time.monotonic() + 15
        while alive(qemu) and time.monotonic() < deadline:
            time.sleep(0.1)
        survived = alive(qemu)
        if survived:  # a mutant's orphan: never leave it running
            os.kill(qemu, signal.SIGKILL)
        check(not survived, "a supervisor killed outright takes its qemu with it (parent-death signal)")
        out = io.StringIO()
        with redirect_stdout(out):
            vm_kit.down(root, "orphan", wait=1)
        check("orphan: gone" in out.getvalue() and not directory.exists(), "and down still clears what it left")


def listed(root: Path) -> str:
    out = io.StringIO()
    with redirect_stdout(out):
        vm_kit.list_vms(root)
    return out.getvalue()


def test_a_signalled_supervisor_stops_its_vm_and_leaves_nothing() -> None:
    for sig in (signal.SIGINT, signal.SIGTERM):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            directory, _ = fake_vm(root, "signalled", lifetime=3600)
            supervisor = start_supervisor(directory, fake_bin(root))
            qemu = qemu_pid(directory)
            check(qemu and vm_kit.pid_runs(qemu, str(directory / "overlay.qcow2")), f"{sig.name}: qemu runs")
            sent = time.monotonic()
            os.kill(supervisor.pid, sig)
            try:
                supervisor.wait(timeout=30)
            except subprocess.TimeoutExpired:
                supervisor.kill()
            took = time.monotonic() - sent
            survived = alive(qemu)
            if survived:  # a mutant's orphan: never leave it running
                os.kill(qemu, signal.SIGKILL)
            check(supervisor.returncode == 0 and took < 5,
                  f"{sig.name}: the supervisor ends cleanly within the 5 s a wrapper gives before its next signal "
                  f"(rc {supervisor.returncode}, {took:.1f}s)")
            check(not survived, f"{sig.name}: and its qemu has been stopped")
            check(not directory.exists(), f"{sig.name}: nothing of the VM is left: no overlay, no keys, no directory")
            check(listed(root) == "", f"{sig.name}: and `list` shows nothing: {listed(root)!r}")


HELPER = """import json, subprocess, sys, time
from pathlib import Path
kit, directory, path = sys.argv[1], Path(sys.argv[2]), sys.argv[3]
supervisor = subprocess.Popen([sys.executable, "-B", kit, "_supervise", str(directory)], env={"PATH": path},
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              start_new_session=True)  # as boot starts it
info = json.loads((directory / "vm.json").read_text()); info["supervisor"] = supervisor.pid
(directory / "vm.json").write_text(json.dumps(info))
deadline = time.monotonic() + 30
while not (directory / "qemu.pid").exists() and time.monotonic() < deadline:
    time.sleep(0.1)
print(supervisor.pid, (directory / "qemu.pid").read_text().strip())  # and returns, as boot does, leaving it running
"""


def test_a_wrapper_ending_stops_the_vm_before_its_sigkill() -> None:
    """The case SYRD-901 met: `boot` returned under switchyard-bounded, and when the wrapper ended it stopped what its
    command left running -- SIGINT, SIGTERM, SIGKILL, five seconds apart (ticket_board/bounded_exec.py STOP_SIGNALS,
    DEFAULT_GRACE_SECONDS). The wrapper itself scans every process on the host, which this suite's guard refuses, so
    its sequence is replayed here against a supervisor left behind as boot leaves it."""
    check(bounded_exec.STOP_SIGNALS == (signal.SIGINT, signal.SIGTERM, signal.SIGKILL)
          and bounded_exec.DEFAULT_GRACE_SECONDS == 5.0, "the sequence replayed is the wrapper's own")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        directory, _ = fake_vm(root, "wrapped", lifetime=3600)
        bin_dir = fake_bin(root)
        helper = root / "boot_like.py"
        helper.write_text(HELPER)
        done = subprocess.run([sys.executable, "-B", str(helper), str(KIT / "vm_kit.py"), str(directory),
                               f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}"],
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        pids = [int(word) for word in done.stdout.split()[:2] if word.isdigit()]
        check(len(pids) == 2, f"a boot-like command started a supervised VM and returned: {done.stdout}{done.stderr}")
        supervisor, qemu = pids
        needed = []
        for sig in bounded_exec.STOP_SIGNALS:
            if not alive(supervisor):
                break
            needed.append(sig.name)
            os.kill(supervisor, sig)
            until = time.monotonic() + bounded_exec.DEFAULT_GRACE_SECONDS
            while alive(supervisor) and time.monotonic() < until:
                time.sleep(0.02)
        deadline = time.monotonic() + 5
        while alive(qemu) and time.monotonic() < deadline:
            time.sleep(0.05)
        if alive(qemu):  # a mutant's orphan: never leave it running
            os.kill(qemu, signal.SIGKILL)
            check(False, "the VM's qemu outlived the wrapper's signals")
        check(needed == ["SIGINT"], f"the wrapper's SIGINT was enough; it never came to SIGKILL: sent {needed}")
        check(not directory.exists() and listed(root) == "",
              f"and nothing is left: no overlay, no keys, no directory, and `list` shows nothing: {listed(root)!r}")


def test_down_copes_when_a_wrapper_stops_the_vm_meanwhile() -> None:
    """`down` asks the guest to power off over ssh; meanwhile a wrapper ending signals the supervisor, which kills qemu
    and removes the whole directory. down still ends cleanly, and says the VM is gone."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        directory, _ = fake_vm(root, "raced", lifetime=3600)
        bin_dir = fake_bin(root)
        supervisor = start_supervisor(directory, bin_dir)
        qemu = qemu_pid(directory)
        (root / "supervisor.pid").write_text(str(supervisor.pid))
        (bin_dir / "ssh").write_text(f'#!/bin/sh\nkill -INT "$(cat {root / "supervisor.pid"})"\nsleep 1\nexit 255\n')
        saved = os.environ.get("PATH", "")
        os.environ["PATH"] = f"{bin_dir}:{saved}"
        out, error = io.StringIO(), ""
        try:
            with redirect_stdout(out):
                vm_kit.down(root, "raced", wait=30)
        except BaseException as exc:  # noqa: BLE001 -- a crash here is the defect this case is about
            error = repr(exc)
        finally:
            os.environ["PATH"] = saved
            supervisor.wait(timeout=30)
        check(not error and "raced: gone" in out.getvalue(),
              f"down ends cleanly and says the VM is gone: {error or out.getvalue()}")
        check(not alive(qemu) and not directory.exists(), "and nothing of it runs or is left")


QMP_QEMU = """#!{python}
import json, os, signal, socket, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)  # a guest that will not go
path = next(a for a in sys.argv if a.startswith("unix:"))[5:].split(",")[0]
server = socket.socket(socket.AF_UNIX); server.bind(path); server.listen(4)
while True:
    conn, _ = server.accept()
    conn.sendall(json.dumps({{"QMP": {{}}}}).encode() + b"\\n")
    for line in conn.makefile():
        if "system_powerdown" in line:
            open({log!r}, "a").write("system_powerdown\\n")  # the button is pressed, and nothing happens
        conn.sendall(json.dumps({{"return": {{}}}}).encode() + b"\\n")
    conn.close()
"""


def test_a_signal_in_the_lifetime_powerdown_cuts_it_short() -> None:
    """A wrapper ending while the guest has its 90 seconds to power off: the wait is cut short, before the SIGKILL."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        directory, _ = fake_vm(root, "button", lifetime=1)
        bin_dir = fake_bin(root)
        log = root / "qmp.log"
        (bin_dir / "qemu-system-x86_64").write_text(QMP_QEMU.format(python=sys.executable, log=str(log)))
        supervisor = start_supervisor(directory, bin_dir)
        qemu = qemu_pid(directory)
        deadline = time.monotonic() + 30
        while not log.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        check(log.exists() and alive(supervisor.pid), "at its lifetime the supervisor pressed the power button, and waits")
        sent = time.monotonic()
        os.kill(supervisor.pid, signal.SIGINT)
        try:
            supervisor.wait(timeout=30)
        except subprocess.TimeoutExpired:
            supervisor.kill()
        took = time.monotonic() - sent
        if alive(qemu):  # a mutant's orphan: never leave it running
            os.kill(qemu, signal.SIGKILL)
        check(took < 5 and supervisor.returncode == 0,
              f"a signal in the powerdown wait ends it within the wrapper's 5 s (rc {supervisor.returncode}, {took:.1f}s)")
        check(not directory.exists() and listed(root) == "", "and nothing of the VM is left, nor in `list`")


def test_down_during_the_lifetime_powerdown_still_reports_it() -> None:
    """`down` comes while the guest has its 90 seconds: its SIGTERM cuts the wait short, and the supervisor, seeing
    down's mark, leaves the directory for down to prove the VM gone and say why."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        directory, _ = fake_vm(root, "late", lifetime=1)
        bin_dir = fake_bin(root)
        log = root / "qmp.log"
        (bin_dir / "qemu-system-x86_64").write_text(QMP_QEMU.format(python=sys.executable, log=str(log)))
        supervisor = start_supervisor(directory, bin_dir)
        qemu = qemu_pid(directory)
        deadline = time.monotonic() + 30
        while not log.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        saved = os.environ.get("PATH", "")
        os.environ["PATH"] = f"{bin_dir}:{saved}"
        out = io.StringIO()
        try:
            with redirect_stdout(out):
                vm_kit.down(root, "late", wait=1)
        finally:
            os.environ["PATH"] = saved
            try:
                supervisor.wait(timeout=30)
            except subprocess.TimeoutExpired:
                supervisor.kill()
            if alive(qemu):
                os.kill(qemu, signal.SIGKILL)
        check("late: gone" in out.getvalue() and "lifetime reached, then stopped by SIGTERM" in out.getvalue(),
              f"down proves it gone and says why, the directory left to it: {out.getvalue()}")
        check(not directory.exists() and not alive(qemu), "and nothing of it is left")


FADING_SUPERVISOR = """import os, signal, sys, time
directory, record = sys.argv[1], sys.argv[2]
signal.signal(signal.SIGTERM, lambda *_: open(record, "a").write("SIGTERM\\n"))
while os.path.exists(directory):
    time.sleep(0.05)
time.sleep(3)  # still finishing its cleanup when `down` looks again
"""


def test_down_waits_when_the_directory_goes_just_before_its_mark() -> None:
    """A wrapper's signal ends the VM while `down` waits; its supervisor removes the directory and is still finishing
    when `down` would mark its own request. `down` signals nothing more, waits, and says it is gone."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        directory, info = fake_vm(root, "fading", lifetime=3600)
        bin_dir = fake_bin(root)
        record = root / "signals"
        fading = subprocess.Popen([sys.executable, "-c", FADING_SUPERVISOR, str(directory), str(record)], preexec_fn=fixture_processes.child_dies_with_this_process(),
                                  stdin=subprocess.DEVNULL)
        info["supervisor"] = fading.pid
        (directory / "vm.json").write_text(json.dumps(info))
        deadline = time.monotonic() + 15
        while not vm_kit.pid_runs(fading.pid, str(directory)) and time.monotonic() < deadline:
            time.sleep(0.05)
        saved_path, saved_qmp = os.environ.get("PATH", ""), vm_kit.qmp
        os.environ["PATH"] = f"{bin_dir}:{saved_path}"
        # The wrapper's signal lands as down presses the button: the supervisor kills qemu and removes the directory.
        vm_kit.qmp = lambda folder, _command: shutil.rmtree(folder, ignore_errors=True) or False
        out, error = io.StringIO(), ""
        try:
            with redirect_stdout(out):
                vm_kit.down(root, "fading", wait=1)
        except BaseException as exc:  # noqa: BLE001 -- a crash here is the defect this case is about
            error = repr(exc)
        finally:
            os.environ["PATH"], vm_kit.qmp = saved_path, saved_qmp
            try:
                fading.wait(timeout=30)
            except subprocess.TimeoutExpired:
                fading.kill()
                fading.wait()
        check(not error and "fading: gone" in out.getvalue(),
              f"down ends cleanly and says the VM is gone: {error or out.getvalue()}")
        check(not record.exists(), "and it signalled nothing to a supervisor already finishing on its own")


def run_boot(root: Path, bin_dir: Path, name: str) -> str:
    image = bin_dir.parent / "base.qcow2"
    if not image.exists():
        image.write_text("not an image")
    saved_path, saved_access = os.environ.get("PATH", ""), vm_kit.os.access
    os.environ["PATH"] = f"{bin_dir}:{saved_path}"
    vm_kit.os.access = lambda path, mode: True if str(path) == "/dev/kvm" else saved_access(path, mode)
    try:
        with redirect_stdout(io.StringIO()):
            vm_kit.boot(root, name, image=str(image), cpus=1, mem=64, lifetime=60, wait=5)
    except SystemExit as exc:
        return str(exc)
    finally:
        os.environ["PATH"], vm_kit.os.access = saved_path, saved_access
    return ""


def test_boot_refuses_a_state_dir_whose_socket_path_is_too_long() -> None:
    # The probe pads its state directory out to the limit, so it starts from a short one.
    with tempfile.TemporaryDirectory(dir="/tmp" if len(tempfile.gettempdir()) > 60 else None) as tmp:
        base = Path(tmp)
        ran = base / "qemu-ran"
        bin_dir = boot_stand_ins(base, qemu=f"#!/bin/sh\n: > {ran}\nexit 1\n")
        name = "sock"
        bare = len(os.fsencode(str(base / "vms" / name / "qmp.sock")))
        for length in (vm_kit.SOCKET_PATH_MAX + 1, vm_kit.SOCKET_PATH_MAX):
            root = base / ("d" * (length - bare - 1))  # "/" + the padding makes the socket path `length` bytes
            socket_path = root / "vms" / name / "qmp.sock"
            check(len(os.fsencode(str(socket_path))) == length, f"the probe's socket path is {length} bytes")
            error = run_boot(root, bin_dir, name)
            if length > vm_kit.SOCKET_PATH_MAX:
                check(str(socket_path) in error and f"{length} bytes" in error and "at most 107 bytes" in error,
                      f"a {length}-byte socket path is refused, naming the path, its length and the limit: {error}")
                check(not ran.exists() and not (root / "vms" / name).exists(),
                      "before anything: no qemu started, no VM directory made")
            else:
                check("socket" not in error and "qemu ended during boot" in error and ran.exists(),
                      f"a {length}-byte socket path is not refused: boot goes on to start qemu: {error}")
                with redirect_stdout(io.StringIO()):
                    vm_kit.down(root, name, wait=1)
        # Bytes, not characters: an `é` in the state dir is one character and two bytes (SYRD-914).
        bare_chars = len(str(base / "vms" / name / "qmp.sock"))
        for chars in (vm_kit.SOCKET_PATH_MAX, vm_kit.SOCKET_PATH_MAX - 1):
            ran.unlink(missing_ok=True)
            root = base / ("\u00e9" + "d" * (chars - bare_chars - 2))  # "/" + "é" + padding: `chars` characters
            socket_path = root / "vms" / name / "qmp.sock"
            length = len(os.fsencode(str(socket_path)))
            check(len(str(socket_path)) == chars and length == chars + 1,
                  f"the probe's socket path is {chars} characters and {chars + 1} bytes")
            error = run_boot(root, bin_dir, name)
            if length > vm_kit.SOCKET_PATH_MAX:
                check(f"{length} bytes" in error and "at most 107 bytes" in error and str(socket_path) in error,
                      f"{chars} characters but {length} bytes is refused, by its byte length: {error}")
                check(not ran.exists() and not (root / "vms" / name).exists(),
                      "before anything: no qemu started, no VM directory made")
            else:
                check("socket" not in error and "qemu ended during boot" in error and ran.exists(),
                      f"{chars} characters and {length} bytes is not refused: boot goes on to start qemu: {error}")
                with redirect_stdout(io.StringIO()):
                    vm_kit.down(root, name, wait=1)


#: A qemu that says what the guest's console said, then runs until something stops it.
CONSOLE_QEMU = """#!{python}
import sys, time
log = sys.argv[sys.argv.index("-serial") + 1].removeprefix("file:")
open(log, "w").write({console!r})
while True: time.sleep(1)
"""

#: An ssh nobody answers, except that `down`'s poweroff stops the VM's qemu, as a guest powering off would.
POWEROFF_SSH = """#!{python}
import os, signal, sys
from pathlib import Path
if "poweroff" in sys.argv[-1]:
    vm = Path(sys.argv[sys.argv.index("-i") + 1]).parent
    os.kill(int((vm / "qemu.pid").read_text()), signal.SIGTERM)
sys.exit(255)
"""


def boot_showing(root: Path, name: str, console: str, *, wait: int) -> tuple[int, str, float]:
    """`boot` of a VM whose console says `console` and whose ssh never answers: its status, error and seconds."""
    bin_dir = boot_stand_ins(root, qemu=CONSOLE_QEMU.format(python=sys.executable, console=console))
    (bin_dir / "ssh").write_text(POWEROFF_SSH.format(python=sys.executable))
    image = root / "base.qcow2"
    image.write_text("not an image")
    saved_path, saved_access = os.environ.get("PATH", ""), vm_kit.os.access
    os.environ["PATH"] = f"{bin_dir}:{saved_path}"
    vm_kit.os.access = lambda path, mode: True if str(path) == "/dev/kvm" else saved_access(path, mode)
    started = time.monotonic()
    try:
        with redirect_stdout(io.StringIO()):
            vm_kit.boot(root, name, image=str(image), cpus=1, mem=64, lifetime=300, wait=wait)
    except vm_kit.NotUp as exc:
        return exc.status, str(exc), time.monotonic() - started
    finally:
        os.environ["PATH"], vm_kit.os.access = saved_path, saved_access
    return 0, "", time.monotonic() - started


def test_a_guest_that_booted_without_its_seed_is_given_up_at_once() -> None:
    """SYRD-1269: a login prompt, and no word of cloud-init. The console is kept and named; nothing else is left."""
    console = "Starting OpenSSH Daemon...\nArch Linux 7.3 (ttyS0)\n\narchlinux login: "
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        status, error, seconds = boot_showing(root, "seedless", console, wait=200)
        kept = root / "consoles" / "seedless.serial.log"
        check("booted without its seed" in error and status == 75, f"boot says what happened: {status} {error}")
        check(seconds < 90, f"and says it long before the 200s wait is up: {seconds:.0f}s")
        check(str(kept) in error and kept.is_file() and kept.read_text() == console,
              f"the console log is kept and named: {error}")
        check(not (root / "vms" / "seedless").exists(), "and nothing else of the VM is left")


def test_a_guest_that_read_its_seed_is_waited_for() -> None:
    """A login prompt after cloud-init spoke is a seeded boot: only the wait ends it, and it keeps its console too."""
    console = "cloud-init[405]: Cloud-init v. 26.2 running 'init-local'\nseeded login: "
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        status, error, seconds = boot_showing(root, "seeded", console, wait=7)
        kept = root / "consoles" / "seeded.serial.log"
        check("no ssh within 7s" in error and "without its seed" not in error and status == 75 and seconds >= 7,
              f"it is waited for, and not called seedless: {status} {seconds:.0f}s {error}")
        check(str(kept) in error and kept.is_file(), f"the console log is kept and named: {error}")


def test_the_seed_is_a_disk_on_the_root_disks_driver() -> None:
    """SYRD-1269: as a CD its driver could load after cloud-init had looked for it."""
    directory = Path("/v/vms/x")
    argv = vm_kit.qemu_argv(directory, {"name": "x", "cpus": 1, "mem": 64, "port": 1})
    drives = [argv[i + 1] for i, word in enumerate(argv) if word == "-drive"]
    check(drives == [f"file={directory / 'overlay.qcow2'},if=virtio,discard=unmap",
                     f"file={directory / 'seed.iso'},if=virtio,format=raw,readonly=on"],
          f"the overlay, then the seed, both virtio disks: {drives}")


def main() -> int:
    for name, case in sorted(globals().items()):
        if name.startswith("test_") and callable(case):
            try:
                case()
            finally:
                os.chdir(ROOT)  # never left in a case's removed scratch directory
    print(f"vm_kit_refusals_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(fixture_processes.owned_main(main))  # SYRD-1270: nothing it starts outlives it
