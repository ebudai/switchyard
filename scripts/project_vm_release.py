"""Host-side release notices and release installation for project VMs (SYRD-1014).

Two host-to-guest operations, both initiated on the host through the VM runner's pinned ssh as the guest's admin
account (`switchyard-vm`), with zero direct host access to a guest database and zero widening of the guest's network
or reports relay:

- **Release notices** (`discover_vms`, `inspect_in_guest`, `tell_in_guest`): host root (`scripts/release_notice.py`,
  at `./install` and `switchyard-release-notice.timer --pending`) discovers project VMs from trusted status records in
  `/var/lib/switchyard-vm-status`, then runs `switchyard-project-vm release-notice SLUG inspect|tell` as the VM
  account. In the guest, `scripts/vm_release_notice.py` (as root) proves the guest board's release via its own
  `effective_unit`, looks up the guest database from guest root's own records, and records one Director notice via
  `note_release_available`. On a guest still running a release older than `vm_release_notice.py`, the runner runs that
  module against the guest's own `/opt/switchyard/current` modules.
- **Installing a host release into a VM** (`verified_host_release`, `guest_install_script`,
  `install_release_in_guest`): `switchyard vm-install-release SLUG [COMMIT]`, run by the User through root's existing
  `pane *` sudoers rule (`pane SLUG install-release COMMIT`). It verifies `/opt/switchyard/releases/<commit>` on the
  host, streams it into the guest, verifies `vm_placement` before writing `/opt/switchyard`, unpacks atomically as
  root with exact modes, and activates it via `install-switchyard --activate-release <commit>`. Nothing of the tenant
  is upgraded or restarted: the tenant stays pinned until its Director runs its privileged upgrade actions.
"""

from __future__ import annotations

import json
import os
import pwd
import re
import shlex
import stat
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

SHARED_ROOT = Path("/opt/switchyard")
MANIFEST = ".switchyard-release.json"
GUEST_NOTICE_SCRIPT = "/opt/switchyard/current/scripts/vm_release_notice.py"
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_]{0,39}$")
COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
KNOWN_TELL_OUTCOMES = frozenset({"told", "already", "already_running", "no_anchor"})
MAX_MESSAGE_CHARS = 4000
NOTICE_TIMEOUT = 60.0
INSTALL_TIMEOUT = 300.0


class VmReleaseError(Exception):
    """Why a VM release notice or host-release install into a VM did not complete."""


@dataclass(frozen=True)
class VmTarget:
    slug: str
    account: str
    up: bool
    state: str
    why: str


def _ensure_scripts_path() -> None:
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.append(here)


def _board_identity():
    try:
        from scripts.ticket_board import board_identity
    except ImportError:
        _ensure_scripts_path()
        from ticket_board import board_identity  # type: ignore[no-redef]
    return board_identity


def _vm_status():
    try:
        from scripts import project_vm_status as status
    except ImportError:
        _ensure_scripts_path()
        import project_vm_status as status  # type: ignore[no-redef]
    return status


def _supervisor():
    _ensure_scripts_path()
    import project_vm_supervisor as supervisor
    return supervisor


def _attach():
    _ensure_scripts_path()
    import project_vm_attach as attach
    return attach


def _root_only(path: Path, what: str, *, owner_uid: int, directory: bool) -> os.stat_result:
    try:
        info = os.lstat(path)
    except OSError as exc:
        raise VmReleaseError(f"{path} cannot be inspected ({exc.strerror or exc})") from None
    kind = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    if not kind or info.st_uid != owner_uid or info.st_mode & 0o022:
        raise VmReleaseError(f"{path} is not {what} only uid {owner_uid} may change")
    return info


def verified_host_release(commit: str, *, shared_root: Path = SHARED_ROOT, owner_uid: int = 0) -> Path:
    """`/opt/switchyard/releases/<commit>` on the host, verified root-owned, non-writable and matching its manifest."""
    if not COMMIT_RE.fullmatch(commit or ""):
        raise VmReleaseError(f"commit must be a 40-character commit hash, not {commit!r}")
    _root_only(shared_root, "a directory", owner_uid=owner_uid, directory=True)
    _root_only(shared_root / "releases", "a directory", owner_uid=owner_uid, directory=True)
    release = shared_root / "releases" / commit
    _root_only(release, "a directory", owner_uid=owner_uid, directory=True)
    _root_only(release / MANIFEST, "a file", owner_uid=owner_uid, directory=False)
    try:
        said = json.loads((release / MANIFEST).read_text(encoding="utf-8")).get("commit")
    except (OSError, ValueError, AttributeError):
        said = None
    if said != commit:
        raise VmReleaseError(f"{release / MANIFEST} does not name {commit}")
    entry = _root_only(release / "switchyard", "a file", owner_uid=owner_uid, directory=False)
    if not (entry.st_mode & 0o111):
        raise VmReleaseError(f"{release / 'switchyard'} is not executable")
    return release


def discover_vms(
    *,
    status_dir: Path | None = None,
    owner_uid: int | None = None,
    anchor: Path | None = None,
    judge_fn: Callable[[dict], dict] | None = None,
) -> tuple[list[VmTarget], list[str]]:
    """Every project VM whose host-side status record is trusted (`board_identity._read_vm_record`), and problems."""
    bi = _board_identity()
    directory = status_dir if status_dir is not None else bi.VM_STATUS_DIR
    uid = bi.TRUSTED_OWNER_UID if owner_uid is None else owner_uid
    root_anchor = anchor if anchor is not None else bi.ANCHOR
    if not os.path.lexists(directory):
        return [], []
    try:
        entries = sorted(p for p in directory.iterdir() if p.name.endswith(".json") and not p.name.startswith("."))
    except OSError as exc:
        return [], [f"VM status records cannot be listed ({exc.strerror or exc})"]
    if not entries:
        return [], []
    try:
        holder_uid = os.lstat(directory).st_uid
        account = pwd.getpwuid(holder_uid).pw_name
    except (OSError, KeyError) as exc:
        return [], [f"VM status directory {directory} has no usable owner ({exc})"]
    judge = judge_fn or _vm_status().judge
    targets: list[VmTarget] = []
    problems: list[str] = []
    for path in entries:
        slug = path.stem
        if not SLUG_RE.fullmatch(slug):
            problems.append(f"{path.name}: not a project VM slug")
            continue
        try:
            bi.unit_name(slug)
            text = bi._read_vm_record(path, owner_uid=uid, anchor=root_anchor)
            record = json.loads(text)
        except (bi.BoardIdentityError, OSError, ValueError) as exc:
            problems.append(f"{slug} (untrusted VM status record: {exc})")
            continue
        if not isinstance(record, dict) or record.get("schema") != bi.VM_STATUS_SCHEMA or record.get("slug") != slug:
            problems.append(f"{slug} (not a valid project VM status record)")
            continue
        verdict = judge(record)
        targets.append(VmTarget(slug=slug, account=account, up=bool(verdict.get("up")),
                                state=str(verdict.get("state") or "unknown"), why=str(verdict.get("why") or "")))
    return targets, problems


_COMPAT_LOADER = (
    "import json,sys;"
    "d=json.load(sys.stdin);"
    "ns={'__name__':'vm_release_notice','__file__':'/opt/switchyard/current/scripts/vm_release_notice.py'};"
    "exec(compile(d['script'],ns['__file__'],'exec'),ns);"
    "raise SystemExit(ns['run_payload'](sys.argv[1],sys.argv[2],d['payload']))"
)


def guest_notice_argv(directory: Path, info: dict, action: str, slug: str) -> list[str]:
    """Fixed ssh argv for `inspect` or `tell` in the guest; payload travels on stdin, never in argv."""
    if action not in ("inspect", "tell"):
        raise VmReleaseError(f"unsupported guest release-notice action: {action!r}")
    if not SLUG_RE.fullmatch(slug or ""):
        raise VmReleaseError(f"not a project slug: {slug!r}")
    sup = _supervisor()
    remote = (
        f"if [ -f {shlex.quote(GUEST_NOTICE_SCRIPT)} ]; then "
        f"exec sudo -n python3 -I -B {shlex.quote(GUEST_NOTICE_SCRIPT)} \"$1\" \"$2\"; "
        f"else exec sudo -n python3 -I -B -c {shlex.quote(_COMPAT_LOADER)} \"$1\" \"$2\"; fi"
    )
    return [
        "ssh", *sup.ssh_options(directory, info["slug"]), "-T", "-p", str(info["ssh_port"]), "--",
        f"{sup.GUEST_USER}@127.0.0.1",
        f"bash -c {shlex.quote(remote)} _ {shlex.quote(action)} {shlex.quote(slug)}",
    ]


def notice_envelope(payload: dict[str, Any]) -> bytes:
    """JSON envelope carrying the payload and compatibility guest script on stdin."""
    script_path = Path(__file__).resolve().with_name("vm_release_notice.py")
    return json.dumps({"script": script_path.read_text(encoding="utf-8"), "payload": payload},
                      sort_keys=True).encode("utf-8")


def _run_guest_notice(
    directory: Path,
    info: dict,
    action: str,
    payload: dict[str, Any],
    *,
    run: Callable[..., Any] | None = None,
    timeout: float = NOTICE_TIMEOUT,
) -> dict[str, Any]:
    slug = str(info.get("slug") or "")
    argv = guest_notice_argv(directory, info, action, slug)
    runner = run or subprocess.run
    try:
        done = runner(argv, input=notice_envelope(payload), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                      timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise VmReleaseError(f"guest {action} failed: {_vm_status().printable(exc)}") from None
    out_text = (done.stdout or b"").decode("utf-8", "replace") if isinstance(done.stdout, (bytes, bytearray)) else str(done.stdout or "")
    err_text = (done.stderr or b"").decode("utf-8", "replace") if isinstance(done.stderr, (bytes, bytearray)) else str(done.stderr or "")
    if done.returncode != 0:
        lines = [line.strip() for line in err_text.splitlines() if line.strip()]
        detail = _vm_status().printable(lines[-1][:240]) if lines else (
            f"its VM does not answer (ssh exit {done.returncode})"
            if done.returncode == 255 else f"guest {action} exited {done.returncode}"
        )
        raise VmReleaseError(detail)
    try:
        parsed = json.loads(out_text)
    except ValueError:
        raise VmReleaseError(f"guest {action} returned invalid JSON") from None
    if not isinstance(parsed, dict):
        raise VmReleaseError(f"guest {action} returned a non-object answer")
    return parsed


def inspect_in_guest(
    directory: Path,
    info: dict,
    new: str = "",
    *,
    run: Callable[..., Any] | None = None,
    timeout: float = NOTICE_TIMEOUT,
) -> dict[str, Any]:
    """Read `current`, `already_told`, and `announced` from the guest's own root-proved board and DB."""
    if new and not COMMIT_RE.fullmatch(new):
        raise VmReleaseError(f"not a full commit hash: {new!r}")
    data = _run_guest_notice(directory, info, "inspect", {"new": new}, run=run, timeout=timeout)
    current = _vm_status().printable(data.get("current") or "")
    announced = [str(c) for c in (data.get("announced") or []) if COMMIT_RE.fullmatch(str(c))]
    return {"current": current, "already_told": bool(data.get("already_told")), "announced": announced}


def tell_in_guest(
    directory: Path,
    info: dict,
    new: str,
    current: str,
    text: str,
    *,
    run: Callable[..., Any] | None = None,
    timeout: float = NOTICE_TIMEOUT,
) -> str:
    """Deliver one release notice to the guest's `vm_release_notice.py tell`, returning its outcome."""
    if not COMMIT_RE.fullmatch(new or "") or not COMMIT_RE.fullmatch(current or ""):
        raise VmReleaseError("a release notice names two full commit hashes")
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_MESSAGE_CHARS:
        raise VmReleaseError(f"a release notice carries a message of 1 to {MAX_MESSAGE_CHARS} characters")
    data = _run_guest_notice(directory, info, "tell", {"new": new, "current": current, "message": text},
                             run=run, timeout=timeout)
    outcome = str(data.get("outcome") or "").strip()
    if not outcome:
        raise VmReleaseError("guest tell returned no outcome")
    if outcome not in KNOWN_TELL_OUTCOMES:
        raise VmReleaseError("the guest answered an unknown outcome")
    return outcome


# --- installing a host release into a VM --------------------------------------------------------------------------


_GUEST_PLACEMENT_CHECK = r"""
import json, os, stat, sys
from pathlib import Path
slug = sys.argv[1]
marker = Path(os.environ.get("SWITCHYARD_PROJECT_VM_MARKER", "/etc/switchyard/project-vm.json"))
cpuinfo = Path(os.environ.get("SWITCHYARD_CPUINFO_PATH", "/proc/cpuinfo"))
uid = int(os.environ.get("SWITCHYARD_VM_CHECK_UID", "0"))
def root_dir(p):
    try:
        st = os.lstat(p)
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode) and st.st_uid == uid and not (stat.S_IMODE(st.st_mode) & 0o022)
if not all(root_dir(d) for d in (marker.parent, marker.parent.parent)):
    sys.exit(f"switchyard: {marker} parent directories are not trusted root directories")
try:
    fd = os.open(marker, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
except OSError as exc:
    sys.exit(f"switchyard: {marker} cannot be opened ({exc.strerror or exc})")
try:
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or st.st_uid != uid or (stat.S_IMODE(st.st_mode) & 0o022):
        sys.exit(f"switchyard: {marker} is not a trusted root file")
    doc = json.loads(os.read(fd, 4096))
finally:
    os.close(fd)
if not isinstance(doc, dict) or doc.get("schema") != "switchyard.project-vm.v1" or doc.get("slug") != slug:
    sys.exit(f"switchyard: this machine is not {slug}'s own project VM ({marker})")
try:
    cpu = cpuinfo.read_text(encoding="utf-8", errors="replace")
except OSError:
    cpu = ""
if not any(line.startswith("flags") and "hypervisor" in line.split(":", 1)[-1].split() for line in cpu.splitlines()):
    sys.exit(f"switchyard: refusing to install into non-VM host for {slug}")
"""


def guest_install_script(
    slug: str,
    commit: str,
    *,
    shared_root: str = "/opt/switchyard",
    install_path: str = "/usr/local/bin/switchyard",
) -> str:
    """In the guest, as root: verify this is SLUG's VM, unpack the tar on stdin into an immutable release, and
    activate `/opt/switchyard/current` + trampoline without upgrading or restarting the tenant."""
    if not SLUG_RE.fullmatch(slug or ""):
        raise VmReleaseError(f"not a project slug: {slug!r}")
    if not COMMIT_RE.fullmatch(commit or ""):
        raise VmReleaseError(f"not a full commit hash: {commit!r}")
    marker_json = json.dumps({"commit": commit, "source_ref": commit, "source_repo": ""}, sort_keys=True)
    return "\n".join([
        "set -euo pipefail",
        "umask 022",
        f"SLUG={shlex.quote(slug)}",
        f"COMMIT={shlex.quote(commit)}",
        f"SHARED_ROOT={shlex.quote(shared_root)}",
        f"INSTALL_PATH={shlex.quote(install_path)}",
        f"python3 -I -B -c {shlex.quote(_GUEST_PLACEMENT_CHECK.strip())} \"$SLUG\"",
        'RELEASES_DIR="$SHARED_ROOT/releases"',
        'RELEASE_DIR="$RELEASES_DIR/$COMMIT"',
        'install -d -m 0755 "$SHARED_ROOT" "$RELEASES_DIR"',
        'if [ -d "$RELEASE_DIR" ]; then',
        "  cat >/dev/null",
        "else",
        '  TMP_DIR="$(mktemp -d "$RELEASES_DIR/.tmp.$COMMIT.XXXXXX")"',
        '  trap \'rm -rf "$TMP_DIR"\' EXIT',
        '  tar -C "$TMP_DIR" --no-same-owner -x',
        f'  printf \'%s\\n\' {shlex.quote(marker_json)} >"$TMP_DIR/{MANIFEST}"',
        '  find "$TMP_DIR" -type d -exec chmod 0755 {} +',
        '  find "$TMP_DIR" -type f -exec chmod go=u-w {} +',
        f'  chmod 0644 "$TMP_DIR/{MANIFEST}"',
        '  chmod 0755 "$TMP_DIR/switchyard" "$TMP_DIR/scripts/team-launcher" '
        '"$TMP_DIR/scripts/install-switchyard" "$TMP_DIR/scripts/switchyard-pane-window"',
        '  if [ "$(id -u)" -eq 0 ]; then chown -R 0:0 "$TMP_DIR"; fi',
        '  mv "$TMP_DIR" "$RELEASE_DIR"',
        "  trap - EXIT",
        "fi",
        'if grep -q -F -e --activate-release "$RELEASE_DIR/scripts/install-switchyard"; then',
        '  SWITCHYARD_SHARED_INSTALL_ROOT="$SHARED_ROOT" SWITCHYARD_INSTALL_PATH="$INSTALL_PATH" '
        '"$RELEASE_DIR/scripts/install-switchyard" --activate-release "$COMMIT"',
        "else",
        '  "$RELEASE_DIR/switchyard" --version >/dev/null',
        '  ln -sfn "$RELEASE_DIR" "$SHARED_ROOT/current"',
        '  printf \'activated switchyard current: %s -> %s\\n\' "$SHARED_ROOT/current" "$RELEASE_DIR"',
        "fi",
        'printf \'switchyard: release %s is installed in %s\\x27s VM (%s). Nothing of %s was upgraded or restarted.\\n\' '
        '"$COMMIT" "$SLUG" "$RELEASE_DIR" "$SLUG"',
        'printf \'In %s\\x27s VM, its Director can now preview, upgrade and deploy it:\\n\' "$SLUG"',
        'printf \'  switchyard privileged-action %s preview-upgrade commit=%s\\n\' "$SLUG" "$COMMIT"',
        'printf \'  switchyard privileged-action %s upgrade-tenant-release commit=%s\\n\' "$SLUG" "$COMMIT"',
        'printf \'  switchyard privileged-action %s deploy-release commit=%s\\n\' "$SLUG" "$COMMIT"',
        'printf \'then check with `switchyard release-status %s`.\\n\' "$SLUG"',
    ]) + "\n"


def install_release_in_guest(
    directory: Path,
    info: dict,
    commit: str,
    *,
    shared_root: Path = SHARED_ROOT,
    owner_uid: int = 0,
    run: Callable[..., Any] | None = None,
    popen: Callable[..., Any] | None = None,
    timeout: float = INSTALL_TIMEOUT,
) -> int:
    """Stream the host's verified `/opt/switchyard/releases/<commit>` into `info['slug']`'s VM and activate it."""
    attach = _attach()
    sup = _supervisor()
    slug = str(info.get("slug") or "")
    try:
        release_dir = verified_host_release(commit, shared_root=shared_root, owner_uid=owner_uid)
    except VmReleaseError as exc:
        print(f"switchyard-project-vm: {exc}", file=sys.stderr)
        return 1
    if attach.vm_down(directory, info, run=run or subprocess.run):
        return attach.VM_DOWN
    script = guest_install_script(slug, commit)
    ssh_argv = [
        "ssh", *sup.ssh_options(directory, slug), "-T", "-p", str(info["ssh_port"]), "--",
        f"{sup.GUEST_USER}@127.0.0.1", f"sudo -n bash -c {shlex.quote(script)}",
    ]
    tar_argv = ["tar", "-C", str(release_dir), f"--exclude=./{MANIFEST}", "-cf", "-", "."]
    spawn = popen or subprocess.Popen
    tar_proc = spawn(tar_argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    ssh_proc = spawn(ssh_argv, stdin=tar_proc.stdout)
    if tar_proc.stdout is not None:
        tar_proc.stdout.close()
    try:
        ssh_code = ssh_proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        ssh_proc.kill()
        ssh_proc.wait()
        tar_proc.terminate()
        tar_proc.wait(timeout=10)
        print(f"switchyard-project-vm: installing {commit[:12]} into {slug}'s VM timed out after {timeout:.0f}s",
              file=sys.stderr)
        return 1
    if ssh_code != 0 and tar_proc.poll() is None:
        tar_proc.terminate()
    try:
        tar_code = tar_proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        tar_proc.kill()
        tar_code = tar_proc.wait()
    if ssh_code != 0:
        return ssh_code
    if tar_code != 0:
        err = (tar_proc.stderr.read() or b"").decode("utf-8", "replace").strip() if tar_proc.stderr else ""
        print(f"switchyard-project-vm: reading host release {release_dir} failed (tar exit {tar_code}): {err[-300:]}",
              file=sys.stderr)
        return 1
    return 0
