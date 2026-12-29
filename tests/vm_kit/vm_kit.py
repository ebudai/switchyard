#!/usr/bin/env python3
"""A disposable KVM VM for reviewing a candidate release the way production runs it (SYRD-857).

    tests/vm_kit/vm_kit.py fetch-image
    tests/vm_kit/vm_kit.py prepare outer|guest [--rebuild]
    tests/vm_kit/vm_kit.py images
    tests/vm_kit/vm_kit.py remove-image NAME... | --stale | --all
    tests/vm_kit/vm_kit.py boot NAME [--lifetime SECONDS] [--cpus N] [--mem MB] [--image PATH | --prepared KIND]
    tests/vm_kit/vm_kit.py install NAME [--repo DIR] [--commit REV]
    tests/vm_kit/vm_kit.py tenant NAME SLUG
    tests/vm_kit/vm_kit.py run NAME [--role SLUG/ROLE | --as USER | --root] [--timeout SECONDS] -- COMMAND...
    tests/vm_kit/vm_kit.py deliveries NAME SLUG
    tests/vm_kit/vm_kit.py logs NAME DEST
    tests/vm_kit/vm_kit.py down NAME
    tests/vm_kit/vm_kit.py list
    tests/vm_kit/vm_kit.py check [--repo DIR] [--commit REV] [--keep-logs DEST] [--slug SLUG] [--lifetime SECONDS]
                                 [--prepared KIND]
    tests/vm_kit/vm_kit.py check-move [--repo DIR] [--commit REV] [--keep-logs DEST] [--slug SLUG] [--lifetime SECONDS]

Everything runs as the invoking account, never root, and nothing on the host is changed but the kit's own directory
(`$XDG_CACHE_HOME/switchyard-test-vm`, or `--state-dir`). Inside the VM the kit is root, so `./install` and
`switchyard new` run for real with nothing live to reach.

**Every VM is bounded.** `boot` starts a supervisor in its own session, which runs qemu as its child (qemu dies with
it). The supervisor powers the VM off at its lifetime (one hour by default) and, however qemu ends, removes the
overlay, the seed and the VM's keys. `down` asks the guest to power off, waits for the supervisor, then checks that
neither process it started (the supervisor and qemu) still runs and that the overlay is gone, and says so. `check`
always ends with `down` for a VM it created. The kit looks at no other process on the host. ssh and scp believe only
the guest host key the kit made and seeded, pinned in the VM's own known_hosts.

**Test tenants get past sign-in with stand-in CLIs, not a flag** (`tests/vm_kit/standins/`). Each stand-in refuses
to run unless the machine carries the marker only this kit's first-boot seed writes, so a stand-in copied anywhere
else does nothing. `switchyard new` is unchanged. `run --role` types the command into that role's live pane
(role_run.py), because the board takes a role's writes only from its pane. See docs/syrd-857-test-vm.md.

**Prepared images skip what doesn't depend on the commit** (SYRD-927, prepared.py): `boot --prepared outer` starts
from the base image plus the packages and the host's agent CLIs, built once and cached under a key of its inputs, and
rebuilt when any of them changes. `guest` is the same for a project VM (`switchyard-project-vm create --image`). The
release is still installed from the commit and the tenant still made fresh on every run.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

import prepared  # tests/vm_kit/prepared.py, beside this file (SYRD-927); it imports nothing of the kit
import project_move  # `check-move` (SYRD-1145), beside this file; it is handed the kit, and imports nothing of it

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
STANDINS = HERE / "standins"
IMAGE_URL = "https://geo.mirror.pkgbuild.com/images/latest/Arch-Linux-x86_64-cloudimg.qcow2"
IMAGE_NAME = "Arch-Linux-x86_64-cloudimg.qcow2"
#: What only this kit's first-boot seed writes. The stand-ins refuse to run without it.
MARKER = "/etc/switchyard-test-vm"
MARKER_TEXT = "switchyard-test-vm: a disposable review VM; stand-in agent CLIs are allowed here\n"
DEFAULT_LIFETIME = 3600
MOVE_LIFETIME = 3 * 3600  # check-move: two VMs and four moves, and a loaded host makes each many times longer
#: A fresh Arch image's packages before ./install: scripts/install-switchyard-prereqs's own pacman list (it asks
#: before installing a missing one), and bc for the kit's timing.
PACKAGES = ("python", "postgresql", "tmux", "git", "curl", "python-pillow", "python-psycopg", "acl", "polkit", "bc")
USER = "operator"
HOST_KEY = "host_ed25519"  # the guest's ssh host key, made on the host and seeded, so it can be pinned
NAME_CHARS = set("abcdefghijklmnopqrstuvwxyz0123456789-")
# The longest QMP socket path the whole kit can use, in bytes. qemu (11.1.3, measured) binds up to 108, sun_path's
# full size; the kit's own QMP client is Python's socket module, which refuses a path with no room left for the NUL
# ("AF_UNIX path too long" from 108 on). So a VM whose socket path the kit could not reach is refused before boot.
SOCKET_PATH_MAX = 107
DOWN_ASKED = "down.asked"  # `down` signals the supervisor: the directory stays, for down to prove and report


class KitError(SystemExit):
    def __init__(self, message: str) -> None:
        super().__init__(f"vm_kit: {message}")


class NameTaken(KitError):
    """A VM of that name already exists: someone else's to keep or take down."""


class NotUp(KitError):
    """The VM did not boot: nothing was learned of the commit. Exit status 75, "came to no result" (SYRD-1230)."""

    status = 75


class NoKvm(KitError):
    """This host cannot run a VM at all. Exit status 125, "cannot be run here"."""

    status = 125


def say(message: str) -> None:
    print(f"vm_kit: {message}", flush=True)


# --- where things live -------------------------------------------------------------------------------------------


def state_root(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit).resolve()
    cache = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(cache) / "switchyard-test-vm"


def vm_dir(root: Path, name: str) -> Path:
    if not name or not set(name) <= NAME_CHARS or name.startswith("-") or len(name) > 32:
        raise KitError(f"a VM name is 1-32 of a-z, 0-9 and '-': {name!r}")
    return root / "vms" / name


def read_info(directory: Path) -> dict:
    try:
        return json.loads((directory / "vm.json").read_text())
    except (OSError, ValueError):
        raise KitError(f"no VM at {directory} (boot it first)") from None


def pid_runs(pid: int, needle: str) -> bool:
    """True when `pid` is alive and its command line names `needle`, so a reused pid is never mistaken for ours."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)  # gone: say so without reading anything of it
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    try:
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8", "replace")
    except OSError:
        return False
    return needle in cmdline


def survivors(directory: Path) -> list[int]:
    """Which of the two processes the kit started for this VM still run: its supervisor, and its qemu (by the pid
    the supervisor recorded, still running this VM's overlay). Nothing else on the host is looked at."""
    try:
        supervisor = int(json.loads((directory / "vm.json").read_text()).get("supervisor", 0))
    except (OSError, ValueError):
        supervisor = 0
    try:
        qemu = int((directory / "qemu.pid").read_text().strip())
    except (OSError, ValueError):
        qemu = 0
    return [pid for pid, needle in ((supervisor, str(directory)), (qemu, str(directory / "overlay.qcow2")))
            if pid > 0 and pid_runs(pid, needle)]


# --- the image ---------------------------------------------------------------------------------------------------


def fetch_image(root: Path, *, url: str = IMAGE_URL) -> Path:
    """The Arch cloud image, verified against the mirror's published SHA-256, downloaded once."""
    images = root / "images"
    images.mkdir(parents=True, exist_ok=True)
    target = images / IMAGE_NAME
    if target.exists() and (images / f"{IMAGE_NAME}.verified").exists():
        return target
    with urllib.request.urlopen(url + ".SHA256", timeout=60) as response:
        expected = response.read().decode().split()[0].lower()
    partial = images / f"{IMAGE_NAME}.part"
    digest = hashlib.sha256()
    say(f"downloading {url}")
    with urllib.request.urlopen(url, timeout=60) as response, partial.open("wb") as out:
        while chunk := response.read(1 << 20):
            digest.update(chunk)
            out.write(chunk)
    if digest.hexdigest() != expected:
        partial.unlink(missing_ok=True)
        raise KitError(f"{url}: SHA-256 {digest.hexdigest()} is not the published {expected}")
    partial.rename(target)
    (images / f"{IMAGE_NAME}.verified").write_text(expected + "\n")
    say(f"verified {target} ({expected})")
    return target


def base_image(root: Path, explicit: str | None) -> Path:
    if explicit:
        path = Path(explicit).resolve()
        if not path.is_file():
            raise KitError(f"no image at {path}")
        return path
    cached = root / "images" / IMAGE_NAME
    if cached.exists() and (root / "images" / f"{IMAGE_NAME}.verified").exists():
        return cached
    return fetch_image(root)


# --- boot --------------------------------------------------------------------------------------------------------


def tool(argv: list[str], what: str) -> None:
    """A host tool boot needs, its own words kept when it fails, so the real cause is the error."""
    done = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True)
    if done.returncode != 0:
        raise KitError(f"{what}: `{argv[0]}` exited {done.returncode}: {(done.stderr or done.stdout).strip()[-1500:]}")


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def cloud_config(directory: Path, name: str, public_key: str) -> dict:
    """The first-boot cloud-config: the operator account with this VM's key, the guest's ssh host key and nothing
    else (made on the host, so the host can pin it), and the root-owned marker the stand-ins require."""
    return {
        "hostname": name,
        "users": [{"name": USER, "groups": ["wheel"], "sudo": "ALL=(ALL) NOPASSWD:ALL", "shell": "/bin/bash",
                   "lock_passwd": True, "ssh_authorized_keys": [public_key]}],
        "write_files": [{"path": MARKER, "permissions": "0644", "owner": "root:root", "content": MARKER_TEXT}],
        "growpart": {"mode": "auto", "devices": ["/"]},
        # The guest's sshd answers with this key and no other; generated keys would be ones the host never saw.
        "ssh_deletekeys": True,
        "ssh_genkeytypes": [],
        "ssh_keys": {"ed25519_private": (directory / HOST_KEY).read_text(),
                     "ed25519_public": (directory / f"{HOST_KEY}.pub").read_text().strip()},
    }


def seed_iso(directory: Path, name: str, public_key: str) -> Path:
    """The NoCloud seed: the operator account with this VM's key, the guest's own ssh host key (made here, so the
    host can pin it), and the marker the stand-ins require."""
    seed = directory / "seed"
    seed.mkdir()
    (seed / "meta-data").write_text(f"instance-id: {name}-{int(time.time())}\nlocal-hostname: {name}\n")
    user_data = cloud_config(directory, name, public_key)
    (seed / "user-data").write_text("#cloud-config\n" + json.dumps(user_data, indent=1) + "\n")
    tool = next((t for t in ("xorriso", "mkisofs", "genisoimage") if shutil.which(t)), None)
    if tool is None:
        raise KitError("building the seed needs xorriso, mkisofs or genisoimage")
    argv = [tool, *(["-as", "mkisofs"] if tool == "xorriso" else []), "-quiet", "-V", "cidata", "-J", "-r",
            "-o", str(directory / "seed.iso"), str(seed)]
    built = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True)
    if built.returncode != 0:
        raise KitError(f"{tool} could not build the seed: {built.stderr.strip()[-1000:]}")
    shutil.rmtree(seed)
    return directory / "seed.iso"


def qemu_argv(directory: Path, info: dict) -> list[str]:
    return ["qemu-system-x86_64", "-enable-kvm", "-cpu", "host", "-smp", str(info["cpus"]), "-m", str(info["mem"]),
            "-name", f"switchyard-test-vm-{info['name']}",
            # discard: a trim in the guest frees the overlay's blocks, so a prepared image keeps no deleted file
            "-drive", f"file={directory / 'overlay.qcow2'},if=virtio,discard=unmap",
            # The seed is a disk on the root disk's own driver, so it is there whenever the root is (SYRD-1269). As a
            # CD its driver could load after cloud-init had looked for it, and cloud-init then switched itself off.
            "-drive", f"file={directory / 'seed.iso'},if=virtio,format=raw,readonly=on",
            "-netdev", f"user,id=n0,hostfwd=tcp:127.0.0.1:{info['port']}-:22", "-device", "virtio-net-pci,netdev=n0",
            "-display", "none", "-serial", f"file:{directory / 'serial.log'}",
            "-qmp", f"unix:{directory / 'qmp.sock'},server=on,wait=off"]


def without_seed(directory: Path) -> bool:
    """The console shows a login prompt and cloud-init never said a word: the guest finished booting without its seed,
    so it has neither the operator account nor the host key, and no wait will bring them (SYRD-1269)."""
    try:
        console = (directory / "serial.log").read_bytes()
    except OSError:
        return False
    return b" login: " in console and b"Cloud-init v." not in console


def give_up(root: Path, directory: Path, name: str, why: str) -> NotUp:
    """Power off a VM that did not come up, its console log kept first (`down` removes its directory)."""
    kept = root / "consoles" / f"{name}.serial.log"
    try:
        kept.parent.mkdir(exist_ok=True)
        shutil.copy(directory / "serial.log", kept)
        console = f"its console is in {kept}"
    except OSError as exc:
        console = f"its console could not be kept ({exc})"
    down(root, name)
    return NotUp(f"{name}: {why}; {console}; powered off")


def boot(root: Path, name: str, *, image: str | None, cpus: int, mem: int, lifetime: int, wait: int = 300,
         prepared_kind: str | None = None, disk_gib: int = 20) -> dict:
    if lifetime <= 0:
        raise KitError("a VM needs a lifetime: every VM is bounded")
    if os.geteuid() == 0:
        raise KitError("refusing to run as root: the kit needs nothing of root on the host")
    if not os.access("/dev/kvm", os.R_OK | os.W_OK):
        raise NoKvm("/dev/kvm is not usable by this account")
    directory = vm_dir(root, name)
    socket_path = directory / "qmp.sock"
    if len(os.fsencode(str(socket_path))) > SOCKET_PATH_MAX:  # qemu would refuse it, saying only that it ended
        raise KitError(f"{name}: its QMP socket would be {socket_path}, {len(os.fsencode(str(socket_path)))} bytes, "
                       f"and a UNIX socket path may be at most {SOCKET_PATH_MAX} bytes: use a shorter --state-dir")
    taken = NameTaken(f"{name} already exists at {directory}: `down {name}` first, or pick another name")
    if directory.exists():
        raise taken
    # A prepared image is the current one for its kind, built first if there is none (SYRD-927).
    try:
        backing = prepared_image(prepared_kind) if prepared_kind else base_image(root, image)
    except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
        raise NotUp(f"{name}: its image could not be fetched: {exc}") from exc
    directory.parent.mkdir(parents=True, exist_ok=True)
    try:
        directory.mkdir()  # atomically ours, or someone else's
    except FileExistsError:
        raise taken from None
    supervisor: subprocess.Popen | None = None
    try:
        directory.chmod(0o700)
        for key, comment in (("key", f"switchyard-test-vm-{name}"), (HOST_KEY, f"switchyard-test-vm-{name}-host")):
            tool(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", comment, "-f", str(directory / key)],
                 f"{name}: making its ssh keys")
        pin_host_key(directory, name)
        seed_iso(directory, name, (directory / "key.pub").read_text().strip())
        tool(["qemu-img", "create", "-q", "-f", "qcow2", "-F", "qcow2", "-b", str(backing),
              str(directory / "overlay.qcow2"), f"{disk_gib}G"], f"{name}: making its overlay on {backing}")
        info = {"name": name, "port": free_port(), "cpus": cpus, "mem": mem, "image": str(backing),
                "lifetime": lifetime, "deadline": time.time() + lifetime, "booted_at": time.time()}
        (directory / "vm.json").write_text(json.dumps(info, indent=1) + "\n")
        with (directory / "supervisor.log").open("ab") as log:
            # -s, not -I: no user site, and a suite's host-state guard still follows it (the supervisor runs as this
            # account, so -I guarded no boundary).
            supervisor = subprocess.Popen([sys.executable, "-s", "-B", str(Path(__file__).resolve()), "_supervise",
                                           str(directory)], stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                          start_new_session=True, close_fds=True)
        info["supervisor"] = supervisor.pid
        (directory / "vm.json").write_text(json.dumps(info, indent=1) + "\n")
    except BaseException:
        # The directory is wholly this boot's. A supervisor it started is stopped first (it powers off and cleans
        # up after itself); then nothing of the VM runs, and nothing of it is left for anyone to remove by hand.
        if supervisor is not None:
            supervisor.terminate()
            try:
                supervisor.wait(timeout=150)
            except subprocess.TimeoutExpired:
                supervisor.kill()  # its qemu dies with it (PR_SET_PDEATHSIG)
                supervisor.wait()
        shutil.rmtree(directory, ignore_errors=True)
        raise
    say(f"{name}: booting (ssh 127.0.0.1:{info['port']}, powered off by {time.ctime(info['deadline'])} at the latest)")
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        if supervisor.poll() is not None:
            raise NotUp(f"{name}: qemu ended during boot; see {directory / 'supervisor.log'}")
        if ssh(directory, info, ["true"], timeout=15, check=False, quiet=True).returncode == 0:
            ssh(directory, info, ["cloud-init", "status", "--wait"], timeout=wait, check=False, quiet=True)
            say(f"{name}: up")
            return info
        if without_seed(directory):
            raise give_up(root, directory, name, "the guest booted without its seed (a login prompt, and cloud-init "
                                                 "never ran)")
        time.sleep(3)
    raise give_up(root, directory, name,
                  f"no ssh within {wait}s (or the guest never showed the host key the kit seeded)")


def supervise(directory: Path) -> int:
    """Run qemu until it ends or the lifetime passes, then remove what only this VM used. Runs detached."""
    info = json.loads((directory / "vm.json").read_text())
    ended = {"reason": "", "at": 0.0, "qemu_exit": None}
    stop = {"signal": 0}

    def asked(signum, _frame):
        stop["signal"] = stop["signal"] or signum

    # SIGTERM from `down`, or either from a wrapper ending: switchyard-bounded sends SIGINT, SIGTERM and SIGKILL to
    # every process it started, five seconds apart. Either one ends the VM at once, while there is time to clean up.
    signal.signal(signal.SIGTERM, asked)
    signal.signal(signal.SIGINT, asked)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)

    def die_with_supervisor() -> None:  # qemu never outlives its supervisor
        import ctypes
        ctypes.CDLL(None, use_errno=True).prctl(1, signal.SIGKILL)  # PR_SET_PDEATHSIG

    qemu = subprocess.Popen(qemu_argv(directory, info), stdin=subprocess.DEVNULL, preexec_fn=die_with_supervisor)
    (directory / "qemu.pid").write_text(f"{qemu.pid}\n")
    print(f"{time.ctime()} qemu {qemu.pid} started", flush=True)
    while qemu.poll() is None and not stop["signal"] and time.time() < info["deadline"]:
        time.sleep(0.2)
    by_down = (directory / DOWN_ASKED).exists()
    if qemu.poll() is None and stop["signal"]:
        # Asked to stop: `down` has already given the guest its chance to power off, and a wrapper may follow with
        # SIGKILL within seconds. qemu is stopped now; the overlay is thrown away either way.
        ended["reason"] = "stopped by request" if by_down else f"stopped by {signal.Signals(stop['signal']).name}"
        print(f"{time.ctime()} {ended['reason']}: stopping qemu", flush=True)
        qemu.kill()
        qemu.wait()
    elif qemu.poll() is None:
        ended["reason"] = "lifetime reached"
        print(f"{time.ctime()} {ended['reason']}: powering off", flush=True)
        # A guest asked to power off gets 90 seconds; with nobody to ask (no monitor), it is stopped at once. A signal
        # in that wait (a wrapper ending, which may SIGKILL within seconds) cuts it short, as it does above.
        until = time.monotonic() + (90 if qmp(directory, "system_powerdown") else 0.1)
        while qemu.poll() is None and not stop["signal"] and time.monotonic() < until:
            time.sleep(0.2)
        if qemu.poll() is None and stop["signal"]:
            ended["reason"] = f"lifetime reached, then stopped by {signal.Signals(stop['signal']).name}"
            qemu.kill()
            qemu.wait()
        elif qemu.poll() is None:
            qemu.terminate()
            try:
                qemu.wait(timeout=15)
            except subprocess.TimeoutExpired:
                qemu.kill()
                qemu.wait()
        by_down = by_down or (directory / DOWN_ASKED).exists()
    else:
        ended["reason"] = "the guest powered off"
    ended["qemu_exit"] = qemu.returncode
    for leftover in ("overlay.qcow2", "seed.iso", "key", "key.pub", HOST_KEY, f"{HOST_KEY}.pub", "qmp.sock"):
        (directory / leftover).unlink(missing_ok=True)
    ended["at"] = time.time()
    (directory / "ended.json").write_text(json.dumps(ended) + "\n")
    print(f"{time.ctime()} qemu exited {qemu.returncode}; overlay, seed and keys removed ({ended['reason']})", flush=True)
    if stop["signal"] and not by_down:  # nobody is coming to `down` it: leave nothing for `list` to show
        shutil.rmtree(directory, ignore_errors=True)
    return 0


def qmp(directory: Path, command: str) -> bool:
    try:
        with socket.socket(socket.AF_UNIX) as conn:
            conn.settimeout(5)
            conn.connect(str(directory / "qmp.sock"))
            conn.recv(4096)
            for message in ({"execute": "qmp_capabilities"}, {"execute": command}):
                conn.sendall(json.dumps(message).encode() + b"\n")
                conn.recv(4096)
        return True
    except OSError:
        return False


# --- talking to it -----------------------------------------------------------------------------------------------


def pin_host_key(directory: Path, name: str) -> None:
    """The per-VM known_hosts: the guest's host key under the VM's own alias, so ssh trusts that key alone."""
    kind, key = (directory / f"{HOST_KEY}.pub").read_text().split()[:2]
    (directory / "known_hosts").write_text(f"switchyard-test-vm-{name} {kind} {key}\n")


def ssh_options(directory: Path, info: dict) -> list[str]:
    """For ssh and scp alike. The port was free when boot picked it, but another account could bind it first: the
    guest is believed only when it shows the host key the kit seeded, never one met for the first time. No ssh
    config is read, the system's or the account's, so nothing there can loosen these options."""
    return ["-F", "/dev/null", "-i", str(directory / "key"), "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={directory / 'known_hosts'}",
            "-o", f"HostKeyAlias=switchyard-test-vm-{info['name']}", "-o", "HostKeyAlgorithms=ssh-ed25519",
            "-o", "GlobalKnownHostsFile=/dev/null", "-o", "LogLevel=ERROR", "-o", "ConnectTimeout=5",
            "-o", "ServerAliveInterval=30"]


def ssh_base(directory: Path, info: dict) -> list[str]:
    return ["ssh", *ssh_options(directory, info), "-p", str(info["port"]), f"{USER}@127.0.0.1"]


def ssh(directory: Path, info: dict, argv: list[str], *, timeout: float, check: bool = True, quiet: bool = False,
        stdin=subprocess.DEVNULL, capture: bool = False) -> subprocess.CompletedProcess:
    """One command in the VM, as argv: each word is quoted for the remote shell, so nothing is expanded twice."""
    try:
        done = subprocess.run([*ssh_base(directory, info), shlex.join(argv)], stdin=stdin, timeout=timeout,
                              text=True, capture_output=capture or quiet)
    except subprocess.TimeoutExpired:
        raise KitError(f"{info['name']}: `{shlex.join(argv)[:120]}` passed its {timeout:.0f}s bound") from None
    if check and done.returncode != 0:
        detail = (done.stderr or "").strip()[-2000:] if (capture or quiet) else ""
        raise KitError(f"{info['name']}: `{shlex.join(argv)[:160]}` exited {done.returncode}" +
                       (f"\n{detail}" if detail else ""))
    return done


def push(directory: Path, info: dict, sources: list[Path], dest: str) -> None:
    subprocess.run(["scp", "-q", *ssh_options(directory, info), "-P", str(info["port"]),
                    *map(str, sources), f"{USER}@127.0.0.1:{dest}"], check=True, stdin=subprocess.DEVNULL,
                   timeout=600)


def remote_script(directory: Path, info: dict, script: str, *, timeout: float, check: bool = True,
                  capture: bool = False) -> subprocess.CompletedProcess:
    """A bash script run in the VM from stdin, so the host shell never sees its words."""
    return subprocess.run([*ssh_base(directory, info), "bash", "-s"], input=script, text=True, timeout=timeout,
                          check=check, capture_output=capture)


def live(root: Path, name: str) -> tuple[Path, dict]:
    directory = vm_dir(root, name)
    info = read_info(directory)
    if (directory / "ended.json").exists() or not pid_runs(info.get("supervisor", 0), str(directory)):
        raise KitError(f"{name} is not running")
    return directory, info


# --- prepared images (SYRD-927) ----------------------------------------------------------------------------------


def cache_root() -> Path:
    """Prepared images live in the kit's cache whatever --state-dir a run uses, so a short state dir still has them."""
    return state_root(None)


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as image:
        while chunk := image.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def prepared_inputs(kind: str, cache: Path) -> tuple[dict, list[dict], Path]:
    """What the current image of `kind` is made from (its key's inputs), the CLIs as this host has them, the base."""
    if kind not in prepared.KINDS:
        raise KitError(f"a prepared image is one of {', '.join(prepared.KINDS)}: {kind!r}")
    base = base_image(cache, None)
    sources = prepared.cli_sources()
    return prepared.inputs(kind, base_sha256=file_sha256(base), base=PACKAGES, sources=sources), sources, base


def prepared_image(kind: str, *, rebuild: bool = False) -> Path:
    """The current prepared image of `kind`: the cached one when none of its inputs changed, otherwise built now. An
    image made from other inputs is never used: a run on a stale key builds the current one."""
    cache = cache_root()
    made_from, sources, base = prepared_inputs(kind, cache)
    with prepared.building(cache, kind):
        found = None if rebuild else prepared.ready(cache, made_from)
        if found is not None:
            say(f"prepared {kind} image: {found.name} (its inputs are unchanged)")
            return found
        return build_prepared(cache, made_from, sources, base)


PUBLIC = ", public"  # the label's end for a public key: searched for in files, not in the raw disk


def seed_needles(directory: Path) -> dict[str, bytes]:
    """The build VM's own keys, which nothing of the finished image may keep."""
    found = {}
    for label, name in (("the build VM's ssh host key", HOST_KEY), ("the build VM's login key", "key")):
        for number, token in enumerate(prepared.TOKEN.findall((directory / name).read_bytes())):
            found[f"{label} ({number})"] = token  # the private key's encoded body, line by line
        found[f"{label}{PUBLIC}"] = (directory / f"{name}.pub").read_text().split()[1].encode()  # not its comment
    return prepared.drop_format(found)


def build_prepared(cache: Path, made_from: dict, sources: list[dict], base: Path) -> Path:
    """Boot the base image, install the packages and the CLIs, clean out what made it that VM and let it power itself
    off. Its disk is flattened into the image, which is then booted afresh and checked (check_prepared) before it is
    kept. Only a VM that powered itself off gives its disk; either VM is always taken down."""
    kind, target = made_from["kind"], prepared.image_path(cache, made_from)
    part, overlay = target.with_name(target.name + ".part"), target.with_name(target.name + ".overlay")
    for leftover in (target.with_suffix(".json"), target, part, overlay):
        leftover.unlink(missing_ok=True)
    missing = [f"{s['cli']} ({s['missing']})" for s in sources if "missing" in s]
    say(f"building the prepared {kind} image {target.name}" + (f"; not on this host, so not in it: "
                                                              f"{', '.join(missing)}" if missing else ""))
    started, name = time.monotonic(), f"prepare-{kind}-{os.getpid()}"
    try:
        boot(cache, name, image=str(base), cpus=4, mem=8192, lifetime=7200, disk_gib=prepared.DISK_GIB[kind])
        try:
            directory, info = live(cache, name)
            seeded = seed_needles(directory)
            with tempfile.TemporaryDirectory(dir=directory) as scratch:
                push(directory, info, [prepared.pack(sources, Path(scratch) / "clis.tar.zst")], "/tmp/")
            commands = [s["cli"] for s in sources if "files" in s]
            done = remote_script(directory, info, prepared.recipe_script(kind, PACKAGES, commands) +
                                 f"printf %s {shlex.quote(prepared.stamp_text(made_from))} | sudo tee {prepared.STAMP} "
                                 f">/dev/null\nsudo chmod 0644 {prepared.STAMP}\n",
                                 timeout=3600, check=False, capture=True)
            sys.stdout.write(done.stdout)
            if done.returncode != 0:
                raise KitError(f"{name}: preparing the {kind} image failed ({done.returncode})\n{done.stderr[-1500:]}")
            os.link(directory / "overlay.qcow2", overlay)  # the supervisor unlinks its name; this one stays ours
            remote_script(directory, info, f"sudo bash -s <<'FINAL'\n{prepared.FINALIZE}FINAL\n", timeout=300,
                          check=False, capture=True)  # ends with its own poweroff, so the session's status says nothing
            deadline = time.monotonic() + 300
            while pid_runs(info["supervisor"], str(directory)) and time.monotonic() < deadline:
                time.sleep(1)
            try:
                ended = json.loads((directory / "ended.json").read_text())
            except (OSError, ValueError):
                ended = {}
            if ended.get("reason") != "the guest powered off":
                raise KitError(f"{name}: the build VM did not power itself off ({ended.get('reason') or 'still up'}); "
                               "its disk is not kept")
        finally:
            down(cache, name)
        tool(["qemu-img", "convert", "-q", "-c", "-O", "qcow2", str(overlay), str(part)],
             f"flattening the {kind} image")
        overlay.unlink()
        checked = check_prepared(cache, made_from, part, seeded)
        record = {**made_from, "key": prepared.key_of(made_from), "built_at": time.time(),
                  "build_seconds": round(time.monotonic() - started), "checked": checked}
        part.rename(target)
        target.with_suffix(".json").write_text(json.dumps(record, indent=1, sort_keys=True) + "\n")  # last: ready
    finally:
        part.unlink(missing_ok=True)
        overlay.unlink(missing_ok=True)
    say(f"prepared {kind} image: {target.name} ({target.stat().st_size / 2**30:.1f} GiB, built in "
        f"{record['build_seconds']}s, checked: {checked['members']} files searched, nothing of the host found)")
    return target


def guest_tar(directory: Path, info: dict) -> subprocess.Popen:
    """Everything on the guest's disk as a tar stream, through its own filesystem (so every subvolume is in it);
    what is not on the disk (proc, sys, dev, run, tmp) is not."""
    return subprocess.Popen([*ssh_base(directory, info), "sudo tar -cf - --numeric-owner --exclude=./proc "
                             "--exclude=./sys --exclude=./dev --exclude=./run --exclude=./tmp -C / ."],
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def check_prepared(cache: Path, made_from: dict, image: Path, seeded: dict[str, bytes]) -> dict:
    """Boot the new image with a fresh seed: it must come up, carry its stamp, its packages and every packed CLI
    answering --version. Then every file on it (names and contents) and its raw disk (what deleted files left) are
    searched for this account's credentials, every host home and the build VM's keys. Any hit refuses the image;
    only labels are said, never what was found."""
    kind, name = made_from["kind"], f"verify-{made_from['kind']}-{os.getpid()}"
    needles = prepared.host_needles(extra=seeded)
    commands = [cli for cli, version in made_from["clis"].items() if not version.startswith("missing")]
    boot(cache, name, image=str(image), cpus=2, mem=4096, lifetime=3600, disk_gib=prepared.DISK_GIB[kind])
    try:
        directory, info = live(cache, name)
        stamp = ssh(directory, info, ["cat", prepared.STAMP], timeout=60, check=False, capture=True).stdout
        try:
            stamped = json.loads(stamp).get("key")
        except ValueError:
            stamped = None
        if stamped != prepared.key_of(made_from):
            raise KitError(f"{name}: the image's {prepared.STAMP} says {stamp[:200]!r}, not key "
                           f"{prepared.key_of(made_from)}")
        # The image's next boot is a first boot: a journal is this boot's own, never one carried from its build.
        journals = ssh(directory, info, ["sh", "-c", "cat /etc/machine-id; ls -1 /var/log/journal"], timeout=60,
                       check=False, capture=True).stdout.split()
        carried = [entry for entry in journals[1:] if entry != journals[0]] if journals else ["(none read)"]
        if carried:
            raise KitError(f"{name}: the image keeps a journal from another boot (its build's): "
                           f"/var/log/journal/{', '.join(carried)}")
        ssh(directory, info, ["pacman", "-Q", *made_from["packages"]], timeout=60, capture=True)
        answers = {}
        for cli in commands:
            said = ssh(directory, info, ["sh", "-c", f"{cli} --version </dev/null 2>&1 | grep -v -i warning | head -1"],
                       timeout=120, check=False, capture=True).stdout.strip()
            answers[cli] = said
            if not said or "not found" in said:
                raise KitError(f"{name}: {cli} --version answered {said!r} in the prepared {kind} image")
        stream = guest_tar(directory, info)
        members, hits = prepared.scan_tar(stream.stdout, needles)
        stream.stdout.close()
        tar_errors = stream.stderr.read().decode(errors="replace")
        if stream.wait() not in (0, 1) or members < 1000:  # 1: a file changed as it was read (a log), not an error
            raise KitError(f"{name}: reading the image's files failed ({stream.returncode}, {members} files): "
                           f"{tar_errors[-800:]}")
    finally:
        down(cache, name)
    raw = image.with_name(image.name + ".raw")
    try:
        tool(["qemu-img", "convert", "-q", "-O", "raw", str(image), str(raw)], f"reading the {kind} image's raw disk")
        # A public key is no secret: in a file it means the clean-up missed something, but in a freed block of the
        # raw disk it is only what a deleted file left (the build VM's authorized_keys). Everything else, the
        # private keys' material included, is searched for there too.
        raw_hits = prepared.scan_raw(raw, [(label, value) for label, value in needles if not label.endswith(PUBLIC)])
    finally:
        raw.unlink(missing_ok=True)
    if hits or raw_hits:
        raise KitError(f"the prepared {kind} image has what it must never have, so it is not kept: "
                       + "; ".join((hits + raw_hits)[:40]))
    return {"members": members, "needles": len(needles), "clis": answers, "at": time.time()}


# --- install, tenant ---------------------------------------------------------------------------------------------


def commit_pack(repo: Path, commit: str, out: Path) -> str:
    """The commit and its history as one pack, read from the repository without writing to it."""
    sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", f"{commit}^{{commit}}"], check=True,
                         capture_output=True, text=True).stdout.strip()
    objects = subprocess.run(["git", "-C", str(repo), "rev-list", "--objects", sha], check=True,
                             capture_output=True).stdout
    with out.open("wb") as pack:
        subprocess.run(["git", "-C", str(repo), "pack-objects", "--stdout", "-q"], input=objects, stdout=pack,
                       check=True)
    return sha


def standin_files() -> list[Path]:
    """The stand-in CLIs: each executable file in standins/, named for the CLI it stands in for."""
    return [path for path in sorted(STANDINS.iterdir()) if path.is_file() and os.access(path, os.X_OK)]


def install_script(sha: str, standins: list[str]) -> str:
    """What runs in the VM to install `sha`: packages, the stand-ins, the commit checked out, then ./install, any
    question it asks answered yes, and ./install's own exit status."""
    standins_words = " ".join(shlex.quote(name) for name in standins)
    return f"""set -euo pipefail
if [ -e {prepared.STAMP} ]; then  # a prepared image (SYRD-927): its packages are in, as of the day it was built
  sudo pacman -S --noconfirm --needed {' '.join(PACKAGES)} >~/pacman.log 2>&1
else
  sudo pacman -Syu --noconfirm --needed {' '.join(PACKAGES)} >~/pacman.log 2>&1
fi
for cli in {standins_words}; do sudo install -m 0755 ~/"$cli" /usr/local/bin/"$cli"; done
rm -rf ~/switchyard && git init -q ~/switchyard && cd ~/switchyard
git index-pack --stdin <~/release.pack >/dev/null
git update-ref refs/heads/candidate {sha}
git -c advice.detachedHead=false checkout -q {sha}
start=$EPOCHREALTIME
set +e +o pipefail
{{ yes || true; }} | sudo ./install --yes >~/install.log 2>&1; rc=${{PIPESTATUS[1]}}  # any question it asks: yes
echo "install rc=$rc in $(echo "$EPOCHREALTIME - $start" | bc)s; current -> $(readlink /opt/switchyard/current)"
exit $rc
"""


def install(root: Path, name: str, *, repo: Path, commit: str) -> str:
    directory, info = live(root, name)
    with tempfile.TemporaryDirectory(dir=directory) as scratch:
        pack = Path(scratch) / "release.pack"
        sha = commit_pack(repo, commit, pack)
        push(directory, info, [pack, HERE / "role_run.py", *standin_files()], "")
    say(f"{name}: installing {sha[:12]} (packages, then ./install)")
    script = install_script(sha, [p.name for p in standin_files()])
    done = remote_script(directory, info, script, timeout=1800, check=False, capture=True)
    sys.stdout.write(done.stdout)
    if done.returncode != 0:
        tail = ssh(directory, info, ["tail", "-40", "install.log"], timeout=30, check=False, capture=True).stdout
        raise KitError(f"{name}: install of {sha[:12]} failed\n{done.stderr}{tail}")
    return sha


def tenant_workflow(repo: Path, slug: str) -> dict:
    """The shipped example workflow, declared for this slug, every role that runs on the stand-in Codex.

    The source of the artifact's roles. The tenant is made without `--workflow-config`, as a production tenant is:
    since SYRD-860 `switchyard new` declares the workflow its plan describes, so `check` proves that default."""
    document = json.loads((repo / "examples" / "workflows" / "inspection.json").read_text())
    document["project"] = slug
    for role in document["roles"]:
        if role.get("runtime"):
            role["runtime"] = "codex"
            role.pop("model", None)
            role.pop("effort", None)
        if (role.get("target") or "").startswith("cerulean-"):
            role["target"] = slug + role["target"][len("cerulean"):]
    return document


def tenant_artifact(slug: str, workflow: dict) -> dict:
    """A design artifact, as a design session emits one, naming the workflow's own roles, all on the stand-in Codex.

    It settles every question `switchyard new` would otherwise ask, so the run needs no terminal."""
    active = [r for r in workflow["roles"] if r.get("active") and r.get("target")]
    implementers = [r["name"] for r in active if r.get("kind") == "implementer"]
    reviewers = [r["name"] for r in active if r.get("kind") == "reviewer"]
    return {
        "schema": "switchyard.project.v1",
        "design_document": f"/home/{USER}/{slug}-DESIGN.md",
        "project": {
            "slug": slug, "name": f"{slug} review tenant", "ticket_prefix": slug.upper()[:6],
            "owner_user": f"{slug}-agent", "repository": f"/srv/{slug}", "roles": implementers,
            "audit_roles": reviewers, "role_clis": {r["name"]: "codex" for r in active},
            "include_designer": False, "include_audit": bool(reviewers),
            # A stand-in CLI is signed in to no account anybody could confirm training is off for (SYRD-1097).
            "commercial": False,
        },
    }


def tenant_script(slug: str, argv: list[str]) -> str:
    """What runs in the VM to create the tenant: `switchyard new` with no terminal, its status and its log's tail."""
    return f"""set -uo pipefail
sudo install -d -m 0755 /srv
{shlex.join(argv)} </dev/null >~/new-{slug}.log 2>&1; rc=$?
echo "switchyard new rc=$rc"; tail -25 ~/new-{slug}.log
exit $rc
"""


def grant_realtime(root: Path, name: str) -> None:
    """The kit's user gets what the review host's User has, from the same kind of rule: `@audio - rtprio 99` and
    `nice -11` in limits.d, through the audio group (SYRD-895). Every later ssh session takes it, so `switchyard new`
    runs with it, as a tenant launched from that desktop does. Refused unless a fresh session really has it: a check
    against a user without it would prove nothing."""
    directory, info = live(root, name)
    script = f"""set -euo pipefail
sudo install -d -m 0755 /etc/security/limits.d
printf '%s\\n' '@audio - rtprio 99' '@audio - nice -11' | sudo tee /etc/security/limits.d/20-audio.conf >/dev/null
getent group audio >/dev/null || sudo groupadd -r audio
sudo usermod -aG audio {USER}
"""
    granted = remote_script(directory, info, script, timeout=60, check=False, capture=True)
    if granted.returncode != 0:
        raise KitError(f"{name}: granting {USER} rtprio 99 failed ({granted.returncode}): "
                       f"{granted.stdout[-500:]}{granted.stderr[-500:]}")
    fresh = ssh(directory, info, ["sh", "-c", "ulimit -r"], timeout=60, check=False, capture=True)
    if fresh.stdout.strip() != "99":
        raise KitError(f"{name}: {USER} did not get rtprio 99 from limits.d (ulimit -r says {fresh.stdout.strip()!r}"
                       f"{fresh.stderr[-300:]})")
    say(f"{name}: {USER} has rtprio 99 and nice -11 through @audio, as the review host's User does")


def tenant(root: Path, name: str, slug: str, *, repo: Path) -> None:
    if not (slug.isascii() and slug.isalnum() and slug.islower() and slug[0].isalpha()):
        raise KitError(f"a test tenant's slug is lower-case letters and digits, starting with a letter: {slug!r}")
    directory, info = live(root, name)
    with tempfile.TemporaryDirectory(dir=directory) as scratch:
        document = tenant_workflow(repo, slug)
        artifact = Path(scratch) / f"{slug}-project.json"
        artifact.write_text(json.dumps(tenant_artifact(slug, document), indent=1) + "\n")
        design = Path(scratch) / f"{slug}-DESIGN.md"
        design.write_text(f"# {slug}\n\nA disposable review tenant (tests/vm_kit).\n")
        push(directory, info, [artifact, design], "")
    say(f"{name}: switchyard new {slug} (stand-in CLIs; no sign-in to wait for)")
    # No --workflow-config: the default declaration is what a production tenant gets (SYRD-860).
    argv = ["sudo", "switchyard", "new", "--from", f"/home/{USER}/{slug}-project.json", "--yes", "--headless",
            "--layout", "viewer", "--agent-cli-policy", "require-host-wide", "--no-upstream-report"]
    script = tenant_script(slug, argv)
    done = remote_script(directory, info, script, timeout=1500, check=False, capture=True)
    sys.stdout.write(done.stdout)
    if done.returncode != 0:
        raise KitError(f"{name}: switchyard new {slug} exited {done.returncode}\n{done.stderr}")


def logs(root: Path, name: str, dest: Path) -> Path:
    directory, info = live(root, name)
    dest.mkdir(parents=True, exist_ok=True)
    script = """set -u
out=$(mktemp -d); cd ~
cp -f pacman.log install.log new-*.log "$out"/ 2>/dev/null
sudo journalctl -b --no-pager >"$out/journal.log" 2>&1
for home in /home/*-agent; do
  [ -d "$home" ] || continue; who=${home##*/}
  sudo find "$home/.local/state" -name '*.log' -size -20M -print0 2>/dev/null |
    while IFS= read -r -d '' f; do d="$out/$who${f#$home}"; mkdir -p "${d%/*}"; sudo cat "$f" >"$d"; done
done
tar -C "$out" -czf - . ; rm -rf "$out"
"""
    with (dest / "vm-logs.tgz").open("wb") as archive:
        subprocess.run([*ssh_base(directory, info), "bash", "-s"], input=script.encode(), stdout=archive,
                       check=True, timeout=600)
    subprocess.run(["tar", "-C", str(dest), "-xzf", str(dest / "vm-logs.tgz")], check=True)
    (dest / "vm-logs.tgz").unlink()
    shutil.copy(directory / "serial.log", dest / "serial.log")
    say(f"{name}: logs in {dest}")
    return dest


# --- down --------------------------------------------------------------------------------------------------------


def down(root: Path, name: str, *, wait: int = 150) -> None:
    """Power the VM off, then prove it: neither its supervisor nor its qemu runs, and the overlay is gone."""
    directory = vm_dir(root, name)
    if not directory.exists():
        raise KitError(f"no VM named {name} in {root}")
    try:
        info = read_info(directory)
    except SystemExit:  # a boot that stopped before recording anything: no process of it was ever started
        info = {"name": name}
    supervisor = int(info.get("supervisor", 0))
    if pid_runs(supervisor, str(directory)):
        # The guest's own poweroff first (ssh ends 255 when the guest drops it, so its status says nothing), then
        # the virtual power button a third of the way through the wait, then the supervisor's own stop.
        if (directory / "key").exists():
            ssh(directory, info, ["sudo", "systemctl", "poweroff"], timeout=20, check=False, quiet=True)
        started, pressed = time.monotonic(), False
        while pid_runs(supervisor, str(directory)) and time.monotonic() < started + wait:
            if not pressed and time.monotonic() > started + wait / 3:
                pressed = qmp(directory, "system_powerdown") or True
            time.sleep(0.5)
        if pid_runs(supervisor, str(directory)):
            try:
                (directory / DOWN_ASKED).write_text(f"{os.getpid()}\n")  # so it leaves the directory for us to prove
            except FileNotFoundError:
                pass  # a wrapper's signal ended it meanwhile and its supervisor removed the directory: just wait
            else:
                os.kill(supervisor, signal.SIGTERM)  # it kills qemu, then removes the overlay, seed and keys
            deadline = time.monotonic() + 120
            while pid_runs(supervisor, str(directory)) and time.monotonic() < deadline:
                time.sleep(1)
        if pid_runs(supervisor, str(directory)):
            os.kill(supervisor, signal.SIGKILL)  # qemu dies with it (PR_SET_PDEATHSIG)
            time.sleep(2)
    if not directory.exists():
        # Someone else signalled its supervisor meanwhile (a wrapper ending). The supervisor has ended -- the wait
        # above saw to that -- and it removes the directory only after its qemu has ended.
        say(f"{name}: gone (its supervisor and qemu have ended, and its supervisor removed everything)")
        return
    running = survivors(directory)
    if running:
        raise KitError(f"{name}: still running as {running}; nothing removed")
    for leftover in ("overlay.qcow2", "seed.iso", "key", "key.pub", HOST_KEY, f"{HOST_KEY}.pub", "qmp.sock",
                     "qemu.pid"):
        (directory / leftover).unlink(missing_ok=True)
    if (directory / "overlay.qcow2").exists():
        raise KitError(f"{name}: {directory / 'overlay.qcow2'} is still there")
    ended = {}
    try:
        ended = json.loads((directory / "ended.json").read_text())
    except (OSError, ValueError):
        pass
    shutil.rmtree(directory)
    say(f"{name}: gone (its supervisor and qemu have ended; overlay, seed and keys removed"
        + (f"; {ended['reason']}" if ended.get("reason") else "") + ")")


def list_vms(root: Path) -> None:
    for directory in sorted((root / "vms").glob("*")):
        try:
            info = read_info(directory)
        except SystemExit:
            print(f"{directory.name}\tincomplete: never started (run `down {directory.name}` to remove it)")
            continue
        running = pid_runs(int(info.get("supervisor", 0)), str(directory))
        left = max(0, int(info["deadline"] - time.time()))
        print(f"{info['name']}\t{'running' if running else 'stopped'}\tport {info['port']}\t"
              f"{left}s left" if running else f"{info['name']}\tstopped (run `down {info['name']}` to remove it)")


# --- the whole review --------------------------------------------------------------------------------------------


def as_role(directory: Path, info: dict, project: str, role: str, words: list[str], *,
            timeout: float = 600) -> subprocess.CompletedProcess:
    """`words` typed in that role's live pane (role_run.py), its output and status captured."""
    return ssh(directory, info, ["sudo", "python3", "-I", f"/home/{USER}/role_run.py", project, role,
                                 "--timeout", str(int(timeout)), "--", *words],
               timeout=timeout + 60, check=False, capture=True)


def listener_log(slug: str) -> str:
    return f"/home/{slug}-agent/.local/state/{slug}-ticket-board-notify-listener.log"


def deliveries(directory: Path, info: dict, slug: str) -> list[str]:
    """The listener's own lines for notifications it delivered into a pane."""
    log = ssh(directory, info, ["sudo", "cat", listener_log(slug)], timeout=60, check=False, capture=True).stdout
    return [line for line in log.splitlines() if " Delivered queued notification " in line]


def delivery_probe(directory: Path, info: dict, slug: str, *, wait: float = 180) -> str:
    """As the Director: a ticket routed to main. Proven only by the listener's line delivering it to main's pane."""
    created = as_role(directory, info, slug, "director",
                      ["ticket-board-write", "create-ticket", "--title", "vm_kit delivery probe", "--body",
                       "Routed to main so the listener delivers a real notification (tests/vm_kit).",
                       "--state", "analysis"])
    try:
        ticket = json.loads(created.stdout.strip().splitlines()[-1])["id"]
    except (IndexError, ValueError, KeyError):
        raise KitError(f"{info['name']}: the Director could not create the probe ticket\n{created.stdout}"
                       f"{created.stderr}") from None
    routed = as_role(directory, info, slug, "director",
                     ["ticket-board-write", "route", ticket, "--state", "in_progress", "--assignee", "main"])
    if routed.returncode != 0:
        raise KitError(f"{info['name']}: the Director could not route {ticket} to main\n{routed.stdout}")
    wanted = f" for {ticket} to {slug}-main:0.0"
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        found = [line for line in deliveries(directory, info, slug) if wanted in line]
        if found:
            return found[0]
        time.sleep(3)
    raise KitError(f"{info['name']}: no delivery of {ticket} to main's pane within {wait:.0f}s ({listener_log(slug)})")


def boot_to_check(root: Path, name: str, **how) -> None:
    """`boot` for a check: whatever it had made is taken down when it fails, and a VM of that name that was there
    before is left exactly as it was."""
    directory = vm_dir(root, name)
    try:
        boot(root, name, **how)
    except NameTaken:
        raise  # not ours: left exactly as it was
    except BaseException:
        if directory.exists():  # ours, half booted (qemu ended, or no ssh): taken down like any other
            try:
                down(root, name)
            except BaseException as cleanup:  # said as well as the boot's own error, never instead of it
                print(f"vm_kit: {name}: and taking it down failed too: {cleanup}", file=sys.stderr, flush=True)
        raise


def check(root: Path, *, repo: Path, commit: str, name: str, slug: str, image: str | None, keep_logs: Path | None,
          lifetime: int, prepared_kind: str | None = None) -> int:
    """Boot, install the commit, create a tenant, then prove: an active declared workflow, `research-stage enable
    --dry-run` from the Director's pane, a notification the listener really delivered, and (SYRD-895) a Director pane
    with no real-time priority and no negative nice though the user who launched it had both. It always ends with
    `down` for a VM it created, however it ends -- qemu dying during boot included -- and never touches a VM of the
    same name that was there before it."""
    boot_to_check(root, name, image=image, cpus=4, mem=8192, lifetime=lifetime, prepared_kind=prepared_kind)
    try:
        sha = install(root, name, repo=repo, commit=commit)
        grant_realtime(root, name)
        tenant(root, name, slug, repo=repo)
        directory, info = live(root, name)
        workflow = as_role(directory, info, slug, "director",
                           ["sh", "-c", 'curl -sf "$TICKET_BOARD_URL/api/workflow"'])
        try:
            active = json.loads(workflow.stdout)
        except ValueError:
            active = {}
        if not active.get("document") or not active.get("revision"):
            raise KitError(f"{name}: {slug} has no active workflow: {workflow.stdout[:300]}{workflow.stderr[:300]}")
        say(f"{name}: {slug}'s board runs a declared workflow (revision {active['revision']})")
        dry_run = as_role(directory, info, slug, "director",
                          ["switchyard", "research-stage", "enable", "--dry-run", "--role", "main"])
        if dry_run.returncode != 0 or '"expected_revision"' not in dry_run.stdout:
            raise KitError(f"{name}: research-stage enable --dry-run exited {dry_run.returncode}\n"
                           f"{dry_run.stdout[-2000:]}{dry_run.stderr[-1000:]}")
        say(f"{name}: research-stage enable --dry-run passes from {slug}'s Director pane")
        say(f"{name}: listener: {delivery_probe(directory, info, slug).split(' INFO ', 1)[-1][:160]}")
        limits = as_role(directory, info, slug, "director",
                         ["sh", "-c", "grep -E '^Max (realtime|nice) priority' /proc/self/limits"])
        found = {" ".join(line.split()[:3]): line.split()[3:5] for line in limits.stdout.splitlines()
                 if line.startswith("Max ")}
        if found.get("Max realtime priority") != ["0", "0"] or found.get("Max nice priority") != ["0", "0"]:
            raise KitError(f"{name}: {slug}'s Director pane inherited the launching user's scheduling limits: "
                           f"{found or limits.stdout[-500:] + limits.stderr[-500:]}")
        say(f"{name}: {slug}'s Director pane has Max realtime priority 0 0 and Max nice priority 0 0, though "
            f"{USER} who launched it has rtprio 99")
        if keep_logs is not None:
            logs(root, name, keep_logs)
        say(f"{name}: {sha[:12]} passed: install, tenant, active workflow, research-stage dry run, real delivery, "
            "pane scheduling limits")
        return 0
    finally:
        down(root, name)


class HelpFormat(argparse.RawDescriptionHelpFormatter, argparse.ArgumentDefaultsHelpFormatter):
    """The synopsis as written, and every option's default said, where it has one."""

    def _get_help_string(self, action: argparse.Action) -> str:
        if action.default in (None, False) or action.default is argparse.SUPPRESS:
            return action.help or ""
        return super()._get_help_string(action)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="vm_kit.py", description=__doc__, formatter_class=HelpFormat)
    parser.add_argument("--state-dir", help="the kit's directory (default $XDG_CACHE_HOME/switchyard-test-vm); keep "
                        f"it short: each VM's QMP socket path in it may be at most {SOCKET_PATH_MAX} bytes")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def command(name: str, text: str, **extra) -> argparse.ArgumentParser:
        return sub.add_parser(name, help=text, description=text, formatter_class=HelpFormat, **extra)

    def commit_options(p: argparse.ArgumentParser) -> None:
        p.add_argument("--repo", type=Path, default=REPO, help="the git repository holding the commit")
        p.add_argument("--commit", default="HEAD", help="the commit to install: any revision --repo resolves")

    command("fetch-image", "download and verify the Arch cloud image once")
    p = command("prepare", "build the current prepared image of a kind, unless it is already cached; print its path")
    p.add_argument("kind", choices=prepared.KINDS, help="outer: a kit VM playing a nested proof's host; guest: the "
                   "project VM inside it")
    p.add_argument("--rebuild", action="store_true", help="build it again even if the current one is cached")
    command("images", "the cached prepared images: current or stale, size, when built, the CLIs in each")
    p = command("remove-image", "remove cached prepared images")
    p.add_argument("names", nargs="*", metavar="NAME", help="an image as `images` names it")
    p.add_argument("--stale", action="store_true", help="every image that is not its kind's current one, and any "
                   "build that never finished")
    p.add_argument("--all", action="store_true", help="every prepared image")
    p = command("boot", "boot a fresh VM from the image")
    p.add_argument("name", help="the VM's name: 1-32 of a-z, 0-9 and '-'")
    source = p.add_mutually_exclusive_group()
    source.add_argument("--image", help="a qcow2 base image to use instead of the verified cached one")
    source.add_argument("--prepared", choices=prepared.KINDS, help="boot the current prepared image of this kind, "
                        "building it first when there is none")
    p.add_argument("--cpus", type=int, default=4, help="virtual CPUs")
    p.add_argument("--mem", type=int, default=8192, help="memory, in MB")
    p.add_argument("--lifetime", type=int, default=DEFAULT_LIFETIME, help="seconds before it powers off regardless")
    p = command("install", "install a commit with the real ./install (default HEAD of --repo)")
    p.add_argument("name", help="a running VM")
    commit_options(p)
    p = command("tenant", "create a test tenant with the real switchyard new, roles on the stand-in CLI")
    p.add_argument("name", help="a running VM, with a release installed")
    p.add_argument("slug", help="the tenant's slug: lower-case letters and digits, starting with a letter")
    p.add_argument("--repo", type=Path, default=REPO, help="the checkout whose examples/workflows/inspection.json "
                                                            "the tenant's declared workflow comes from")
    p = command("run", "run one command in the VM", epilog="Everything after -- is the command.",
                usage="%(prog)s NAME [--role SLUG/ROLE | --as USER | --root] [--timeout SECONDS] -- COMMAND...")
    p.add_argument("name", help="a running VM")
    who = p.add_mutually_exclusive_group()
    who.add_argument("--as", dest="as_user", help="run as this account (sudo -u USER -H, a login shell in its home)")
    who.add_argument("--root", action="store_true", help="run as root (sudo)")
    who.add_argument("--role", metavar="SLUG/ROLE",
                     help="type it into that role's live pane: its account, directory, board socket and caller role")
    p.add_argument("--timeout", type=float, default=1800, help="seconds before the command is given up on")
    p = command("logs", "copy the install, journal, tenant and listener logs out of the VM")
    p.add_argument("name", help="a running VM")
    p.add_argument("dest", type=Path, help="the directory to copy them into")
    p = command("deliveries", "the listener's lines for notifications it delivered into a pane")
    p.add_argument("name", help="a running VM")
    p.add_argument("slug", help="the tenant")
    p = command("down", "power the VM off, then prove its supervisor and qemu gone and its overlay removed")
    p.add_argument("name", help="the VM")
    command("list", "the kit's VMs and how long each has left")
    p = command("check", "boot, install, create a tenant, check its workflow, a dry run and a delivery, power off")
    commit_options(p)
    p.add_argument("--name", help="the VM's name (default review-<pid>)")
    p.add_argument("--slug", default="vmt", help="the test tenant's slug")
    source = p.add_mutually_exclusive_group()
    source.add_argument("--image", help="a qcow2 base image to use instead of the verified cached one")
    source.add_argument("--prepared", choices=prepared.KINDS, help="boot the current prepared image of this kind")
    p.add_argument("--keep-logs", type=Path, help="copy the VM's logs into this directory before powering off")
    p.add_argument("--lifetime", type=int, default=DEFAULT_LIFETIME, help="seconds before it powers off regardless")
    p = command("check-move", "move a project into its own VM and back, its origin served from there, with two moves "
                "back that fail on the way; power off")
    commit_options(p)
    p.add_argument("--name", help="the VM's name (default move-<pid>)")
    p.add_argument("--slug", default="vmt", help="the test tenant's slug")
    p.add_argument("--keep-logs", type=Path, help="keep every move's output, each state read and both VMs' logs here, "
                   "passed or failed")
    p.add_argument("--lifetime", type=int, default=MOVE_LIFETIME, help="seconds before it powers off regardless")
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["_supervise"] and len(argv) == 2:  # boot's own detached supervisor: not a command for people
        if os.geteuid() == 0:
            raise KitError("refusing to run as root: the kit needs nothing of root on the host")
        return supervise(Path(argv[1]))
    # `run`'s command is everything after the first `--`, untouched by this parser.
    words = argv[argv.index("--") + 1:] if "--" in argv else []
    args = parser.parse_args(argv[:argv.index("--")] if "--" in argv else argv)
    if os.geteuid() == 0:
        raise KitError("refusing to run as root: the kit needs nothing of root on the host")
    root = state_root(args.state_dir)
    if args.command == "fetch-image":
        fetch_image(root)
    elif args.command == "prepare":
        print(prepared_image(args.kind, rebuild=args.rebuild))
    elif args.command in ("images", "remove-image"):
        cache = cache_root()
        current = {kind: prepared.key_of(prepared_inputs(kind, cache)[0]) for kind in prepared.KINDS}
        if args.command == "images":
            print("\n".join(prepared.describe(cache, current)) or "vm_kit: no prepared images")
        elif not (args.names or args.stale or args.all):
            raise KitError("remove-image: name the images, or say --stale or --all")
        else:
            removed, skipped = prepared.remove(cache, args.names, stale=args.stale, every=args.all, current=current)
            for name in removed:
                say(f"removed {name}")
            for why in skipped:
                say(f"skipped {why}")
    elif args.command == "boot":
        boot(root, args.name, image=args.image, cpus=args.cpus, mem=args.mem, lifetime=args.lifetime,
             prepared_kind=args.prepared)
    elif args.command == "install":
        install(root, args.name, repo=args.repo.resolve(), commit=args.commit)
    elif args.command == "tenant":
        tenant(root, args.name, args.slug, repo=args.repo.resolve())
    elif args.command == "run":
        directory, info = live(root, args.name)
        if not words:
            raise KitError("run: give the command after --")
        if args.as_user:
            words = ["sudo", "-u", args.as_user, "-H", "bash", "-lc", 'cd ~ && exec "$@"', "run", *words]
        elif args.root:
            words = ["sudo", *words]
        elif args.role:
            project, _, role = args.role.partition("/")
            if not project or not role:
                raise KitError("--role is PROJECT/ROLE, e.g. vmt/director")
            words = ["sudo", "python3", "-I", f"/home/{USER}/role_run.py", project, role,
                     "--timeout", str(int(args.timeout)), "--", *words]
        return ssh(directory, info, words, timeout=args.timeout, check=False, stdin=None).returncode
    elif args.command == "logs":
        logs(root, args.name, args.dest.resolve())
    elif args.command == "deliveries":
        directory, info = live(root, args.name)
        found = deliveries(directory, info, args.slug)
        print("\n".join(found) if found else f"vm_kit: no delivery in {listener_log(args.slug)}")
        return 0 if found else 1
    elif args.command == "down":
        down(root, args.name)
    elif args.command == "list":
        list_vms(root)
    elif args.command == "check":
        return check(root, repo=args.repo.resolve(), commit=args.commit, name=args.name or f"review-{os.getpid()}",
                     slug=args.slug,
                     image=args.image, keep_logs=args.keep_logs.resolve() if args.keep_logs else None,
                     lifetime=args.lifetime, prepared_kind=args.prepared)
    elif args.command == "check-move":
        return project_move.check_move(sys.modules[__name__], root, repo=args.repo.resolve(), commit=args.commit,
                                       name=args.name or f"move-{os.getpid()}", slug=args.slug,
                                       keep_logs=args.keep_logs.resolve() if args.keep_logs else None,
                                       lifetime=args.lifetime)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (NotUp, NoKvm) as nothing_learned:
        print(nothing_learned, file=sys.stderr)
        sys.exit(nothing_learned.status)
