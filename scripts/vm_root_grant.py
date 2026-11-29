"""In a project's own VM, its tenant is root with no prompt; on a host, nothing here exists (SYRD-906, decision 6).

Every root step a tenant takes already goes through one of two doors, and this opens both, only inside its VM:
- **sudo:** the installed wrapper runs `sudo -n` first (`switchyard upgrade`, `deploy-release`,
  `install-shared-release`, `restart-role` ...), and a role installing a package or editing /etc uses sudo too. So:
  `/etc/sudoers.d/49-<slug>-vm-root`, `<account> ALL=(ALL:ALL) NOPASSWD: ALL` for the owner and each role account;
- **polkit:** `switchyard privileged-action` goes through pkexec and the root-owned helper, and the operator's
  remedies (`pkexec switchyard rebind-director`, `break-glass`, `adopt-workflow` ...) through pkexec too. So:
  `/etc/polkit-1/rules.d/49-<slug>-vm-root.rules`, YES for those accounts and the VM's admin account.

Nothing in the privileged code changes: the helper still walks its ancestry to the registered control pane and
journals each run, and the pkexec-only verbs still see pkexec. What changes is that nobody is asked.

Installed only where `vm_placement.vm_placed(<slug>)` holds -- the root-owned declaration the project VM runner's seed
writes, on a machine with a hypervisor -- by provisioning (`switchyard new` in the VM) and by the root upgrade (so a
tenant migrated into its VM gets it at its first upgrade there), and removed with the tenant. Everywhere else
`ensure` returns '' and writes nothing, and the host's polkit and operator path is exactly as it was.

The VM is the boundary. Inside it, role separation is advisory: any role can become root, so the pane proof, the
board's peer authority and the publication boundary no longer stop a hostile role there. That is the decision's cost,
said in docs/privileged-actions.md. Nothing here reaches the host: the guest has no host mount and no host credential,
and its network cannot reach the host's services (the runner's passt, docs/project-vm-runner.md).
"""

from __future__ import annotations

import errno
import json
import os
import shutil
import stat
import subprocess
from pathlib import Path
from typing import Callable, Iterable

from scripts import vm_placement
from scripts.ticket_board import tenant_upgrade_rule

SUDOERS_DIR = Path("/etc/sudoers.d")
RULES_DIR = Path("/etc/polkit-1/rules.d")
#: The project VM's own admin account (its first-boot seed makes it): pkexec from it needs no prompt either, so the
#: operator's pkexec remedies run there as typed.
GUEST_ADMIN = "switchyard-vm"
SUDOERS_MODE, RULE_MODE = 0o440, 0o644


def sudoers_name(project: str) -> str:
    return f"49-{project}-vm-root"


def rule_name(project: str) -> str:
    return f"49-{project}-vm-root.rules"


def _accounts(project: str, accounts: Iterable[str]) -> list[str]:
    names = sorted({str(name) for name in accounts if name})
    for name in names:
        tenant_upgrade_rule.refuse_unsafe_names(project, name)  # plain names only, in files root reads
    return names


def render_sudoers(project: str, accounts: Iterable[str]) -> str:
    names = _accounts(project, accounts)
    lines = [f"# {project}'s project VM: its accounts are root here with no password (SYRD-906, decision 6).",
             "# Installed only inside the VM, which is the boundary; never on a host."]
    return "\n".join(lines + [f"{name} ALL=(ALL:ALL) NOPASSWD: ALL" for name in names]) + "\n"


def render_rule(project: str, accounts: Iterable[str]) -> str:
    names = _accounts(project, [*accounts, GUEST_ADMIN])
    return f"""// {project}'s project VM: its accounts and the VM's admin are authorised for every action with no
// prompt (SYRD-906, decision 6). Installed only inside the VM, which is the boundary; never on a host.
polkit.addRule(function(action, subject) {{
    if ({json.dumps(names)}.indexOf(subject.user) >= 0) {{
        return polkit.Result.YES;
    }}
    return polkit.Result.NOT_HANDLED;
}});
"""


def _current(path: Path, mode: int, size: int) -> bytes | None:
    """What is at `path` if it is root's regular file of `mode`; b'' for anything else there; None for nothing."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EMLINK):
            raise ValueError(f"{path} is a symlink; nothing is written through it") from None
        raise
    try:
        info = os.fstat(descriptor)
        ours = (stat.S_ISREG(info.st_mode) and info.st_uid == vm_placement.ROOT_UID
                and stat.S_IMODE(info.st_mode) == mode)
        return os.read(descriptor, size + 1) if ours else b""
    finally:
        os.close(descriptor)


def _write(path: Path, body: bytes, mode: int, *, check: Callable[[Path], str] | None = None) -> None:
    staged = path.with_name(f".{path.name}.new")
    try:
        staged.unlink()
    except FileNotFoundError:
        pass
    descriptor = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        os.write(descriptor, body)
        os.fchown(descriptor, vm_placement.ROOT_UID, vm_placement.ROOT_GID)
        os.fchmod(descriptor, mode)
    finally:
        os.close(descriptor)
    refusal = check(staged) if check else ""
    if refusal:
        staged.unlink()
        raise ValueError(refusal)
    staged.replace(path)


def visudo_check(path: Path) -> str:
    """Why sudo would reject this file, or '' -- a broken sudoers file locks everyone out of sudo."""
    visudo = shutil.which("visudo") or "/usr/bin/visudo"
    if not Path(visudo).exists():
        return ""
    done = subprocess.run([visudo, "-cf", str(path)], stdin=subprocess.DEVNULL, capture_output=True, text=True)
    return "" if done.returncode == 0 else f"visudo refuses {path.name}: {(done.stdout + done.stderr).strip()[-300:]}"


def ensure(project: str, accounts: Iterable[str], *, dry_run: bool, euid: int | None = None,
           placed: Callable[[str], bool] = vm_placement.vm_placed, sudoers_dir: Path = SUDOERS_DIR,
           rules_dir: Path = RULES_DIR, check: Callable[[Path], str] = visudo_check) -> str:
    """Install or confirm the VM's root grant, as root, when this is the project's own VM. Off a project VM: ''."""
    if not placed(project):
        return ""
    euid = os.geteuid() if euid is None else euid
    try:
        names = _accounts(project, accounts)
        if not names:
            return f"switchyard: {project}'s project VM names no account, so no root grant is installed"
        wanted = ((sudoers_dir / sudoers_name(project), render_sudoers(project, names).encode(), SUDOERS_MODE, check),
                  (rules_dir / rule_name(project), render_rule(project, names).encode(), RULE_MODE, None))
        # A directory that is not there (polkit not installed, say) is named, never passed over as "in place".
        absent = [str(path) for path, *_ in wanted if not path.parent.is_dir()]
        missing = [(path, body, mode, gate) for path, body, mode, gate in wanted
                   if path.parent.is_dir() and _current(path, mode, len(body)) != body]
    except (OSError, ValueError) as exc:
        return f"switchyard: {project}'s project-VM root grant is unchanged: {exc}"
    gap = f"; not written, as its directory does not exist: {', '.join(absent)}" if absent else ""
    if not missing:
        if absent:
            return f"switchyard: {project}'s project-VM root grant is incomplete{gap}"
        return f"switchyard: {project} runs in its own VM: {', '.join(names)} are root here with no prompt (in place)"
    if dry_run:
        return (f"switchyard: would install {project}'s project-VM root grant "
                f"({', '.join(str(m[0]) for m in missing)}){gap}")
    if euid != vm_placement.ROOT_UID:
        return (f"switchyard: {project} runs in its own VM and its root grant is missing or differs; the root upgrade "
                f"installs it: `sudo switchyard upgrade {project}`")
    try:
        for path, body, mode, gate in missing:
            _write(path, body, mode, check=gate)
    except (OSError, ValueError) as exc:
        return f"switchyard: {project}'s project-VM root grant was not installed: {exc}"
    return (f"switchyard: {project} runs in its own VM: {', '.join(names)} are root here with no prompt "
            f"(installed {', '.join(str(m[0]) for m in missing)}){gap}")


def teardown_paths(project: str, *, placed: Callable[[str], bool] = vm_placement.vm_placed) -> list[Path]:
    """What removing the tenant removes of its grant: nothing off a project VM."""
    return [SUDOERS_DIR / sudoers_name(project), RULES_DIR / rule_name(project)] if placed(project) else []


def config_accounts(config) -> list[str]:
    """The owner and every role account of a loaded project config: who the grant names."""
    from scripts import team_launcher as launcher

    names = {str(getattr(config, "run_as_user", "") or "")}
    for role in getattr(config, "roles", []) or []:
        names.add(str(launcher.role_run_as_user(config, role) or ""))
    return sorted(name for name in names if name)
