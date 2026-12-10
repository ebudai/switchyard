#!/usr/bin/env python3
"""Tell each registered tenant's Director, once, that a new release is ready (SYRD-799).

The User, 2026-11-15: "what do you think about the ./install script automatically informing all active directors that
a new version is ready for them to upgrade to? I find its a lot going to each one and telling them by hand". Each
tenant stays pinned to the release it last deployed, so `sudo switchyard upgrade <tenant>` changes nothing; its
Director must run the pinned privileged actions with the new commit. ./install ends with this, as root.

For each tenant root's provision records name and root's registry registers (`database_auth_transition.root_tenants`,
which reads only files root owns):
* its current release is the one its board unit runs, as root proves it (`board_identity.effective_unit`): never a
  tenant-configured path or URL;
* a tenant already on the installed release is skipped, and so is one whose release already contains it, by ancestry
  in the installing checkout (SYRD-918: an older checkout installed is not news), and one whose board was already
  told of a release that contains it (SYRD-943: an older checkout installed after a newer one was announced would
  otherwise supersede the newer one's held notice, and the Director would hear of the older one alone; a history
  that cannot say tells as before, and the board's own order rule decides); one whose board cannot be proved is
  listed as not told, with the reason, and nothing about the install fails;
* any other is told through its own board: `ticket_board.note_release_available`, the one write root makes, which only
  the database superuser may run, on the database root's provision record names (`runuser -u postgres`). The board
  records each release it was told and queues one Director notice, delivered as any Director notice is; a rerun sends
  nothing.

The notice names both commits, the commit subjects between them (capped), the three privileged actions with
`commit=<new>`, and `switchyard release-status <tenant>`. Nothing is upgraded, restarted or deployed.

**After the install too (SYRD-940).** The User: "on start, the board checks the current version vs the latest
available, and if an upgrade is ready, a notification is sent to the director". A board that starts after the install
-- a reboot, a restart, one that was down or could not be proved then, a tenant made later -- is told by root's
`switchyard-release-notice.timer`, which runs this with `--pending` two minutes after boot and every five minutes:
* the installed release is read only through root's own `current` link to a root-owned `releases/<commit>`
  (`installed_release`), and the checkout whose history decides is the one that release's root-owned manifest names
  (`manifest_source`), read as its owner;
* a tenant is told only of **a real upgrade**: the installed release must contain the one its board runs, by the
  same ancestry as SYRD-918's skip (`contains`). Equal, older, diverged, or a history that cannot say: nothing;
* a board already told of that release is passed over before anything else is read (`already_told`), so a restart
  loop, or the timer coming round again, tells it nothing more.
./install lays the timer down (`ensure_timer`) as it tells; this run itself upgrades nothing.

It also names the tenant's own reports this release resolves (SYRD-868): a report closed done upstream on a commit its
reporter's release does not contain is not announced as a close (report_closure), because this notice follows it, so
this notice must say so. Root reads every tenant board on this host as the database superuser: each ticket in
`report_provenance` (the reporting project, recorded by the board at filing) that is done on a closing commit. One the
tenant filed whose closing commit is among the commits from the tenant's release to the new one, in the installing
checkout, is named -- above the subjects, so no cap drops it.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Sequence

# Run as root from the operator's checkout: it never writes that tree's bytecode (the release bytecode boundary).
sys.dont_write_bytecode = True

COMMIT = re.compile(r"^[0-9a-f]{40}$")
KNOWN_VM_TELL_OUTCOMES = frozenset({"told", "already", "already_running", "no_anchor"})
RUNNER_OWNER_UID = 0
SOCKET_DIR = "/var/run/postgresql"
SHARED_ROOT = Path("/opt/switchyard")
MAX_SUBJECTS = 20
MAX_REPORTS = 40
#: Every report this board closed as done on a commit: ticket, the project that filed it (as the board recorded it at
#: filing), closing commit. Only the database superuser runs it, as for note_release_available.
REPORTS_SQL = ("SELECT t.id || '|' || p.origin_project || '|' || t.commit_hash FROM ticket_board.report_provenance p "
               "JOIN ticket_board.tickets t ON t.id = p.ticket_id WHERE t.state = 'done' AND t.commit_hash <> ''")
SHORT_COMMIT = re.compile(r"^[0-9a-f]{7,40}$")
TICKET = re.compile(r"^([A-Z][A-Z0-9]*)-([0-9]+)$")
MAX_SUBJECT_CHARS = 140
MAX_MESSAGE_CHARS = 3800
TIMEOUT_SECONDS = 30
#: Root's timer for boards that start after an install (SYRD-940), and where root's units are.
UNIT_DIR = Path("/etc/systemd/system")
TIMER_UNIT = "switchyard-release-notice.timer"
SERVICE_UNIT = "switchyard-release-notice.service"
SERVICE_TEXT = """[Unit]
Description=Switchyard: tell each Director once when an installed release is a real upgrade for its tenant (SYRD-940)
After=postgresql.service

[Service]
Type=oneshot
# SYRD-952: a release older than SYRD-940 made current (a rollback) has no --pending: the run is skipped, not failed.
ExecCondition=/usr/bin/grep -q -F -e --pending /opt/switchyard/current/scripts/release_notice.py
ExecStart=/usr/bin/python3 -I -B /opt/switchyard/current/scripts/release_notice.py --pending
TimeoutStartSec=600
"""
TIMER_TEXT = """[Unit]
Description=Switchyard: look for boards behind the installed release, after boot and every five minutes (SYRD-940)

[Timer]
OnBootSec=2min
OnUnitActiveSec=5min

[Install]
WantedBy=timers.target
"""
#: The manifest root writes into each release it installs: its commit and the checkout it came from.
MANIFEST = ".switchyard-release.json"
ALREADY_SQL = "SELECT EXISTS (SELECT FROM ticket_board.release_notices WHERE commit = :'commit');\n"
#: The releases a board was told of, newest first (SYRD-943): one that contains the release installed makes it no news.
ANNOUNCED_SQL = "SELECT commit FROM ticket_board.release_notices ORDER BY noticed_at DESC LIMIT 20;"


def _root_only(path: Path, what: str, *, owner_uid: int, directory: bool) -> os.stat_result:
    """`path`, not followed, as root keeps it: its owner, the kind asked for, and nobody else may write it."""
    info = os.lstat(path)
    import stat as stat_module

    kind = stat_module.S_ISDIR(info.st_mode) if directory else stat_module.S_ISREG(info.st_mode)
    if not kind or info.st_uid != owner_uid or info.st_mode & 0o022:
        raise ValueError(f"{path} is not {what} only root may change")
    return info


def installed_release(shared_root: Path = SHARED_ROOT, *, owner_uid: int = 0) -> str:
    """The release installed on this host: the commit root's `current` link names (SYRD-799). Read only as root keeps
    it (SYRD-940): the shared root a root-owned directory nobody else writes, `current` a root-owned link to its own
    `releases/<commit>`, that a root-owned directory nobody else writes, whose root-owned manifest names that commit."""
    _root_only(shared_root, "a directory", owner_uid=owner_uid, directory=True)
    link = shared_root / "current"
    info = os.lstat(link)
    import stat as stat_module

    if not stat_module.S_ISLNK(info.st_mode) or info.st_uid != owner_uid:
        raise ValueError(f"{link} is not a link only root may change")
    target = Path(os.readlink(link))
    name = target.name
    if not COMMIT.fullmatch(name):
        raise ValueError(f"{link} names {name!r}, not an exact release")
    if target.is_absolute() and target.parent != shared_root / "releases" or not target.is_absolute() \
            and target.parent not in (Path("releases"),):
        raise ValueError(f"{link} names {target}, not one of {shared_root / 'releases'}")
    _root_only(shared_root / "releases", "a directory", owner_uid=owner_uid, directory=True)
    release = shared_root / "releases" / name
    _root_only(release, "a directory", owner_uid=owner_uid, directory=True)
    manifest = _root_only(release / MANIFEST, "a file", owner_uid=owner_uid, directory=False)
    del manifest
    try:
        said = json.loads((release / MANIFEST).read_text(encoding="utf-8")).get("commit")
    except (OSError, ValueError, AttributeError):
        said = None
    if said != name:
        raise ValueError(f"{release / MANIFEST} does not name {name}")
    return name


def manifest_source(shared_root: Path, commit: str) -> tuple[Path, str]:
    """(the checkout that release came from, its owner): from the release's own root-owned manifest, which root wrote
    when it installed it; git there is read as that owner, as ./install reads it as the person who ran it."""
    import pwd

    try:
        repo = json.loads((shared_root / "releases" / commit / MANIFEST).read_text(encoding="utf-8")).get("source_repo")
    except (OSError, ValueError, AttributeError):
        repo = None
    if not isinstance(repo, str) or not repo.startswith("/"):
        raise ValueError(f"release {commit[:12]}'s manifest names no checkout")
    try:
        user = pwd.getpwuid(os.stat(repo).st_uid).pw_name
    except (OSError, KeyError):
        raise ValueError(f"release {commit[:12]}'s checkout {repo} is not there to read its history from") from None
    return Path(repo), user


def already_told(database: str, new: str, *, runner: Callable[..., Any] = subprocess.run) -> bool:
    """Whether `database`'s board already recorded release `new` (SYRD-799's per-commit record), read as the database
    superuser; False when it cannot say, which leaves the decision to the board's own once-only write."""
    command = ["runuser", "-u", "postgres", "--", "env", "-i", "PATH=/usr/bin:/bin", "LANG=C.UTF-8",
               "PGPASSFILE=/dev/null", "PGSERVICEFILE=/dev/null", "psql", "-X", "-w", "-At", "-v", "ON_ERROR_STOP=1",
               "-v", f"commit={new}", f"host={SOCKET_DIR} dbname={database}", "-f", "-"]
    try:
        done = runner(command, input=ALREADY_SQL, capture_output=True, text=True, timeout=TIMEOUT_SECONDS, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0 and str(done.stdout).strip() == "t"


def announced(database: str, *, runner: Callable[..., Any] = subprocess.run) -> list[str]:
    """The releases `database`'s board recorded being told of, newest first, read as the database superuser; [] when
    it cannot say, which tells as before (SYRD-943)."""
    command = ["runuser", "-u", "postgres", "--", "env", "-i", "PATH=/usr/bin:/bin", "LANG=C.UTF-8",
               "PGPASSFILE=/dev/null", "PGSERVICEFILE=/dev/null", "psql", "-X", "-w", "-At", "-v", "ON_ERROR_STOP=1",
               f"host={SOCKET_DIR} dbname={database}", "-c", ANNOUNCED_SQL]
    try:
        done = runner(command, capture_output=True, text=True, timeout=TIMEOUT_SECONDS, check=False)
    except (OSError, subprocess.SubprocessError):
        return []
    return [line.strip() for line in str(done.stdout).splitlines() if COMMIT.fullmatch(line.strip())] \
        if done.returncode == 0 else []


def ensure_timer(*, unit_dir: Path | None = None, runner: Callable[..., Any] = subprocess.run) -> str:
    """As root at install: root's timer for boards that start later laid down, written only where it differs, and
    started. '' or why not; nothing here fails the install."""
    directory = unit_dir or UNIT_DIR
    changed = False
    try:
        for name, text in ((SERVICE_UNIT, SERVICE_TEXT), (TIMER_UNIT, TIMER_TEXT)):
            path = directory / name
            try:
                if path.read_text(encoding="utf-8") == text:
                    continue
            except OSError:
                pass
            staged = path.with_name(f".{name}.tmp")
            staged.write_text(text, encoding="utf-8")
            os.chmod(staged, 0o644)
            os.replace(staged, path)
            changed = True
        for argv in ([["systemctl", "daemon-reload"]] if changed else []) + [["systemctl", "enable", "--now", TIMER_UNIT]]:
            done = runner(argv, capture_output=True, text=True, timeout=TIMEOUT_SECONDS, check=False)
            if done.returncode != 0:
                return f"{' '.join(argv)} failed: {str(done.stderr).strip()[-200:]}"
    except OSError as exc:
        return f"{directory}: {exc.strerror or exc}"
    return ""


def changes(repo: Path, current: str, new: str, *, user: str = "",
            runner: Callable[..., Any] = subprocess.run) -> list[str]:
    """The subjects of the commits from `current` to `new` in the operator's checkout, newest first; [] when that
    history is not there. Read as the checkout's owner, so root never runs git over a tree it does not own."""
    command = ["git", "-C", str(repo), "log", "--no-merges", "--format=%s", f"{current}..{new}"]
    if user and user != "root" and os.geteuid() == 0:
        command = ["runuser", "-u", user, "--", *command]
    try:
        done = runner(command, capture_output=True, text=True, timeout=TIMEOUT_SECONDS, check=False)
    except (OSError, subprocess.SubprocessError):
        return []
    if done.returncode != 0:
        return []
    return [line.strip() for line in str(done.stdout).splitlines() if line.strip()]


def commits(repo: Path, current: str, new: str, *, user: str = "",
            runner: Callable[..., Any] = subprocess.run) -> list[str]:
    """Every commit from `current` to `new` in the operator's checkout, merges too (a report may close on one); []
    when that history is not there. Read as the checkout's owner, as `changes` is."""
    command = ["git", "-C", str(repo), "log", "--format=%H", f"{current}..{new}"]
    if user and user != "root" and os.geteuid() == 0:
        command = ["runuser", "-u", user, "--", *command]
    try:
        done = runner(command, capture_output=True, text=True, timeout=TIMEOUT_SECONDS, check=False)
    except (OSError, subprocess.SubprocessError):
        return []
    return [line.strip() for line in str(done.stdout).splitlines() if COMMIT.fullmatch(line.strip())] \
        if done.returncode == 0 else []


def contains(repo: Path, newer: str, older: str, *, user: str = "",
             runner: Callable[..., Any] = subprocess.run) -> bool | None:
    """Whether release `newer` already contains `older`, by ancestry in the operator's checkout; None when that history
    is not there to say. Read as the checkout's owner, as `changes` is (SYRD-918)."""
    command = ["git", "-C", str(repo), "merge-base", "--is-ancestor", older, newer]
    if user and user != "root" and os.geteuid() == 0:
        command = ["runuser", "-u", user, "--", *command]
    try:
        done = runner(command, capture_output=True, text=True, timeout=TIMEOUT_SECONDS, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return {0: True, 1: False}.get(done.returncode)


def closed_reports(database: str, *, runner: Callable[..., Any] = subprocess.run) -> list[tuple[str, str, str]]:
    """(ticket, reporting project, closing commit) for each report `database`'s board closed done on a commit, read
    as the database superuser; [] when it cannot say (a board from before report provenance, or unreachable)."""
    command = ["runuser", "-u", "postgres", "--", "env", "-i", "PATH=/usr/bin:/bin", "LANG=C.UTF-8",
               "PGPASSFILE=/dev/null", "PGSERVICEFILE=/dev/null", "psql", "-X", "-w", "-At", "-v", "ON_ERROR_STOP=1",
               f"host={SOCKET_DIR} dbname={database}", "-c", REPORTS_SQL]
    try:
        done = runner(command, capture_output=True, text=True, timeout=TIMEOUT_SECONDS, check=False)
    except (OSError, subprocess.SubprocessError):
        return []
    rows = [tuple(line.strip().split("|")) for line in str(done.stdout).splitlines()] if done.returncode == 0 else []
    return [row for row in rows if len(row) == 3]  # type: ignore[misc]


def resolved(project: str, closed: Sequence[tuple[str, str, str, str]], between: Sequence[str]) -> dict[str, list[str]]:
    """`project`'s reports, by the board that closed them, whose closing commit is among `between`."""
    found: dict[str, list[str]] = {}
    for board, ticket, origin, commit in closed:
        if origin == project and TICKET.fullmatch(ticket) and SHORT_COMMIT.fullmatch(commit) \
                and any(full.startswith(commit) for full in between):
            found.setdefault(board, []).append(ticket)
    order = lambda ticket: (TICKET.fullmatch(ticket).group(1), int(TICKET.fullmatch(ticket).group(2)))  # noqa: E731
    return {board: sorted(set(tickets), key=order) for board, tickets in sorted(found.items())}


def message(project: str, current: str, new: str, subjects: Sequence[str],
            resolves: dict[str, list[str]] | None = None, *, in_vm: bool = False) -> str:
    """The Director's notice: self-contained, so it can be acted on without asking anyone."""
    shown = [f"- {subject[:MAX_SUBJECT_CHARS]}" for subject in subjects[:MAX_SUBJECTS]]
    if len(subjects) > MAX_SUBJECTS:
        shown.append(f"- ... and {len(subjects) - MAX_SUBJECTS} more")
    what = (f"What changed ({len(subjects)} commit{'s' if len(subjects) != 1 else ''}):\n" + "\n".join(shown)
            if subjects else "What changed: the commits between them are not in the installing checkout.")
    commands = "\n".join(f"  switchyard privileged-action {project} {action} commit={new}"
                         for action in ("preview-upgrade", "upgrade-tenant-release", "deploy-release"))
    if in_vm:
        text = (f"Release {new} is installed on the host and ready for {project}, which runs {current}. Nothing has "
                "been upgraded. This project runs in a VM, so the User first installs that release into the VM from "
                f"the host:\n  switchyard vm-install-release {project} {new}\n"
                "Once it is installed in this VM, preview, upgrade and deploy it here:\n"
                f"{commands}\nthen check with `switchyard release-status {project}`.\n")
    else:
        text = (f"Release {new} is installed on this host and ready for {project}, which runs {current}. Nothing has been "
                "upgraded: when you choose, preview, upgrade and deploy it:\n"
                f"{commands}\nthen check with `switchyard release-status {project}`.\n")
    for board, tickets in (resolves or {}).items():  # above the subjects: no cap drops it (SYRD-868)
        shown_reports = ", ".join(tickets[:MAX_REPORTS]) + (f" and {len(tickets) - MAX_REPORTS} more"
                                                            if len(tickets) > MAX_REPORTS else "")
        plural = "s" if len(tickets) > 1 else ""
        text += f"This release resolves your report{plural} {shown_reports} on {board}'s board.\n"
    text += what
    return text if len(text) <= MAX_MESSAGE_CHARS else text[:MAX_MESSAGE_CHARS - 3] + "..."


def tell(database: str, new: str, current: str, text: str, *, runner: Callable[..., Any] = subprocess.run) -> str:
    """`note_release_available` on `database`, as the database superuser; its answer. The values go in as psql
    variables (`:'name'`), quoted by psql, never spliced into the statement."""
    command = ["runuser", "-u", "postgres", "--", "env", "-i", "PATH=/usr/bin:/bin", "LANG=C.UTF-8",
               "PGPASSFILE=/dev/null", "PGSERVICEFILE=/dev/null", "psql", "-X", "-w", "-At", "-v", "ON_ERROR_STOP=1",
               "-v", f"commit={new}", "-v", f"current={current}", "-v", f"notice={text}",
               f"host={SOCKET_DIR} dbname={database}", "-f", "-"]
    done = runner(command, input="SELECT ticket_board.note_release_available(:'commit', :'current', :'notice');\n",
                  capture_output=True, text=True, timeout=TIMEOUT_SECONDS, check=False)
    if done.returncode != 0:
        error = str(done.stderr or "")
        if "note_release_available" in error and "does not exist" in error:
            # Its release predates pgu1046, which arrives with its next deploy: this release is the one to relay.
            raise RuntimeError("its board predates release notices: tell it of this release yourself; once it deploys "
                               "it, later releases are announced to its Director")
        raise RuntimeError(error.strip()[-300:] or "psql failed")
    return str(done.stdout).strip()


def _printable(value: object) -> str:
    """Make guest- or runner-derived text safe for a host terminal (SYRD-919/SYRD-1014)."""
    try:
        from scripts import project_vm_status as status
    except ImportError:
        here = str(Path(__file__).resolve().parent)
        if here not in sys.path:
            sys.path.append(here)
        import project_vm_status as status  # type: ignore[no-redef]
    return status.printable(value)


def _trusted_runner_file(shared_root: Path, release_dir: Path, owner_uid: int) -> Path | None:
    """`release_dir/scripts/switchyard-project-vm` only when every step from `shared_root` is owned by `owner_uid`
    and writable by nobody else (no symlinks on any directory or the script)."""
    releases_dir = shared_root / "releases"
    scripts_dir = release_dir / "scripts"
    runner_file = scripts_dir / "switchyard-project-vm"
    for directory in (shared_root, releases_dir, release_dir, scripts_dir):
        try:
            info = os.lstat(directory)
        except OSError:
            return None
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != owner_uid or (info.st_mode & 0o022):
            return None
    try:
        info = os.lstat(runner_file)
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_uid != owner_uid or (info.st_mode & 0o022):
        return None
    return runner_file


def _vm_runner_path(shared_root: Path = SHARED_ROOT, release: str = "", *, owner_uid: int | None = None) -> Path:
    """Root-owned `switchyard-project-vm` for `release`, readable by the VM account.

    During `./install`, `release_notice.py` runs from the operator's checkout (whose home directory is typically 0700,
    unreadable by `switchyard-vm`, and writable by the installing account). Refuses to fall back to the checkout:
    only a root-owned, non-writable runner installed under `shared_root` may be run as the VM account.
    """
    uid = RUNNER_OWNER_UID if owner_uid is None else owner_uid
    if release and COMMIT.fullmatch(release):
        found = _trusted_runner_file(shared_root, shared_root / "releases" / release, uid)
        if found is not None:
            return found
    try:
        cur_link = shared_root / "current"
        cur_info = os.lstat(cur_link)
        if stat.S_ISLNK(cur_info.st_mode) and cur_info.st_uid == uid:
            resolved = cur_link.resolve(strict=True)
            if resolved.parent == (shared_root / "releases").resolve(strict=True) and COMMIT.fullmatch(resolved.name):
                found = _trusted_runner_file(shared_root, shared_root / "releases" / resolved.name, uid)
                if found is not None:
                    return found
    except OSError:
        pass
    raise RuntimeError(f"no root-owned switchyard-project-vm installed under {shared_root}")


def _run_vm_runner(account: str, args: Sequence[str], *, input_text: str = "",
                   runner_path: Path | None = None, runner: Callable[..., Any] = subprocess.run,
                   timeout: float = 90.0) -> dict[str, Any]:
    """Run the project VM runner as `account` (the VM account), returning its JSON answer or raising RuntimeError."""
    program = str(runner_path or _vm_runner_path())
    command = ["runuser", "-u", account, "--", "env", "-i", "PATH=/usr/local/bin:/usr/bin:/bin", "LANG=C.UTF-8",
               program, *args]
    done = runner(command, input=input_text, capture_output=True, text=True, timeout=timeout, check=False)
    if done.returncode != 0:
        err_lines = [line.strip() for line in str(done.stderr or "").splitlines() if line.strip()]
        detail = _printable(err_lines[-1][:240]) if err_lines else f"switchyard-project-vm exited {done.returncode}"
        raise RuntimeError(detail)
    try:
        parsed = json.loads(str(done.stdout or ""))
    except ValueError:
        raise RuntimeError("switchyard-project-vm returned invalid JSON") from None
    if not isinstance(parsed, dict):
        raise RuntimeError("switchyard-project-vm returned a non-object answer")
    return parsed


def vm_inspect_via_runner(target: Any, new: str, *, runner_path: Path | None = None,
                          runner: Callable[..., Any] = subprocess.run) -> dict[str, Any]:
    return _run_vm_runner(target.account, ["release-notice", target.slug, "inspect", "--commit", new],
                          runner_path=runner_path, runner=runner)


def vm_tell_via_runner(target: Any, new: str, current: str, text: str, *, runner_path: Path | None = None,
                       runner: Callable[..., Any] = subprocess.run) -> str:
    payload = json.dumps({"new": new, "current": current, "message": text}, sort_keys=True)
    answer = _run_vm_runner(target.account, ["release-notice", target.slug, "tell"], input_text=payload,
                            runner_path=runner_path, runner=runner)
    outcome = str(answer.get("outcome") or "").strip()
    if outcome not in KNOWN_VM_TELL_OUTCOMES:
        raise RuntimeError("the guest answered an unknown outcome")
    return outcome


def run(*, new: str, repo: Path, user: str, tenants: Callable[[], tuple[list[Any], list[str]]],
        registered: Callable[[str], bool], current_release: Callable[[str], str],
        tell_board: Callable[[str, str, str, str], str] = tell,
        subjects_for: Callable[[str, str], list[str]] | None = None,
        commits_for: Callable[[str, str], list[str]] | None = None,
        reports_on: Callable[[str], list[tuple[str, str, str]]] = closed_reports,
        contained_for: Callable[[str, str], bool | None] | None = None,
        upgrade_only: bool = False, told_before: Callable[[str, str], bool] | None = None,
        announced_on: Callable[[str], list[str]] = announced,
        vm_tenants: Callable[[], tuple[list[Any], list[str]]] | None = None,
        vm_inspect: Callable[[Any, str], dict[str, Any]] | None = None,
        vm_tell: Callable[[Any, str, str, str], str] | None = None,
        archived_to_vm: Callable[[str], bool] | None = None) -> str:
    """Tell every registered tenant behind `new`; the one line ./install ends with. `upgrade_only` (the timer's run,
    SYRD-940): only a tenant `new` is a real upgrade for, its release contained in `new`, and not one already told.
    Also tells project VM tenants through the VM runner and the guest's own root release-notice helper (SYRD-1014)."""
    told, skipped, not_told = [], [], []
    found, problems = tenants()
    closed: list[tuple[str, str, str, str]] | None = None  # every board's closed reports, read once when needed
    not_told += [problem for problem in problems]
    for tenant in found:
        project, database = tenant.project, tenant.database
        if not registered(project):
            continue
        if archived_to_vm is not None and archived_to_vm(project):
            continue  # archived after a move to its VM: handled as a VM tenant below (SYRD-1014)
        try:
            current = current_release(project)
        except Exception as exc:  # each tenant on its own: one unreachable board stops nothing
            not_told.append(f"{project} ({str(exc).splitlines()[0][:200] if str(exc) else type(exc).__name__})")
            continue
        if current == new:
            skipped.append(project)
            continue
        if not COMMIT.fullmatch(current or ""):
            not_told.append(f"{project} (its board runs no exact release: {current!r})")
            continue
        if upgrade_only and (told_before or already_told)(database, new):  # SYRD-940: before anything is read
            skipped.append(f"{project} (already told)")
            continue
        contained = contained_for or (lambda running, fresh: contains(repo, running, fresh, user=user))
        # SYRD-918: a release its own already contains is not news, whatever order the installs came in.
        if contained(current, new):
            skipped.append(f"{project} (runs {current[:12]}, which already contains it)")
            continue
        if upgrade_only:  # SYRD-940: and, after the install, only a release that contains its own
            upgrade = contained(new, current)
            if upgrade is not True:
                (skipped if upgrade is False else not_told).append(
                    f"{project} (runs {current[:12]}, which {new[:12]} does not contain)" if upgrade is False
                    else f"{project} (cannot prove {new[:12]} is newer than its {current[:12]}: no history to say)")
                continue
        # SYRD-943: nor one its board was told of a release that contains (an older checkout installed after a newer one
        # was announced); the same ancestry, and a history that cannot say tells as before.
        covering = next((later for later in announced_on(database) if later != new and contained(later, new) is True),
                        None)
        if covering:
            skipped.append(f"{project} (told of {covering[:12]}, which already contains it)")
            continue
        subjects = (subjects_for or (lambda old, fresh: changes(repo, old, fresh, user=user)))(current, new)
        if closed is None:
            closed = []
            for board in found:
                try:
                    closed += [(board.project, *row) for row in reports_on(board.database)]
                except Exception:  # noqa: BLE001 - a board that cannot say resolves nothing; the notice still goes
                    continue
        between = (commits_for or (lambda old, fresh: commits(repo, old, fresh, user=user)))(current, new)
        try:
            answer = tell_board(database, new, current,
                                message(project, current, new, subjects, resolved(project, closed, between)))
        except Exception as exc:
            not_told.append(f"{project} ({str(exc).splitlines()[0][:200] if str(exc) else type(exc).__name__})")
            continue
        if answer == "told":
            told.append(project)
        elif answer == "already":
            skipped.append(f"{project} (already told)")
        else:
            not_told.append(f"{project} ({'no ticket to carry a Director notice' if answer == 'no_anchor' else answer})")
    if vm_tenants is not None:
        vms, vm_problems = vm_tenants()
        not_told += [problem for problem in vm_problems]
        for target in vms:
            project = target.slug
            if registered(project) and not (archived_to_vm is not None and archived_to_vm(project)):
                continue  # a host tenant of this slug runs here and wins over any VM of the same slug
            if not target.up:
                detail = f"its VM is {_printable(target.state)}" + (f" ({_printable(target.why)})" if target.why else "")
                not_told.append(f"{project} ({detail})")
                continue
            try:
                guest = (vm_inspect or vm_inspect_via_runner)(target, new)
                current = str(guest.get("current") or "")
            except Exception as exc:
                detail = _printable(str(exc).splitlines()[0][:200]) if str(exc) else type(exc).__name__
                not_told.append(f"{project} ({detail})")
                continue
            if current == new:
                skipped.append(project)
                continue
            if not COMMIT.fullmatch(current):
                not_told.append(f"{project} (its VM board runs no exact release: {_printable(current)!r})")
                continue
            if upgrade_only and bool(guest.get("already_told")):
                skipped.append(f"{project} (already told)")
                continue
            contained = contained_for or (lambda running, fresh: contains(repo, running, fresh, user=user))
            if contained(current, new):
                skipped.append(f"{project} (runs {current[:12]}, which already contains it)")
                continue
            if upgrade_only:
                upgrade = contained(new, current)
                if upgrade is not True:
                    (skipped if upgrade is False else not_told).append(
                        f"{project} (runs {current[:12]}, which {new[:12]} does not contain)" if upgrade is False
                        else f"{project} (cannot prove {new[:12]} is newer than its {current[:12]}: no history to say)")
                    continue
            prior = [str(c) for c in (guest.get("announced") or []) if COMMIT.fullmatch(str(c))]
            covering = next((later for later in prior if later != new and contained(later, new) is True), None)
            if covering:
                skipped.append(f"{project} (told of {covering[:12]}, which already contains it)")
                continue
            subjects = (subjects_for or (lambda old, fresh: changes(repo, old, fresh, user=user)))(current, new)
            if closed is None:
                closed = []
                for board in found:
                    try:
                        closed += [(board.project, *row) for row in reports_on(board.database)]
                    except Exception:  # noqa: BLE001
                        continue
            between = (commits_for or (lambda old, fresh: commits(repo, old, fresh, user=user)))(current, new)
            try:
                answer = (vm_tell or vm_tell_via_runner)(
                    target, new, current,
                    message(project, current, new, subjects, resolved(project, closed, between), in_vm=True),
                )
            except Exception as exc:
                detail = _printable(str(exc).splitlines()[0][:200]) if str(exc) else type(exc).__name__
                not_told.append(f"{project} ({detail})")
                continue
            if answer == "told":
                told.append(project)
            elif answer == "already":
                skipped.append(f"{project} (already told)")
            elif answer == "already_running":
                skipped.append(project)
            elif answer == "no_anchor":
                not_told.append(f"{project} (no ticket to carry a Director notice)")
            else:
                not_told.append(f"{project} (the guest answered an unknown outcome)")
    line = f"switchyard: told {len(told)} Director{'s' if len(told) != 1 else ''} release {new[:12]} is ready"
    line += f": {', '.join(told)}" if told else ""
    line += f"; skipped {', '.join(skipped)} (already on it, past it, or told)" if skipped else ""
    line += f"; not told: {'; '.join(not_told)}" if not_told else ""
    return line


def main(argv: Sequence[str] | None = None) -> int:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--source-repo", type=Path)
    parser.add_argument("--source-user", default="")
    parser.add_argument("--shared-root", default=str(SHARED_ROOT), type=Path)
    parser.add_argument("--pending", action="store_true",
                        help="root's timer (SYRD-940): tell boards behind the installed release of a real upgrade")
    args = parser.parse_args(argv)
    if not args.pending and args.source_repo is None:
        parser.error("--source-repo is required (or --pending)")
    if os.geteuid() != 0:
        print("switchyard: no Director told of the new release: only root can tell them (rerun ./install with sudo)")
        return 0
    from scripts import database_auth_transition as transition
    from scripts import project_vm_release as vm_release
    from scripts import tenant_placement
    from scripts.privileged_provision_records import switchyard_privileged_provision_root
    from scripts.ticket_board.board_identity import effective_unit

    try:
        new = installed_release(args.shared_root)
        repo, user = manifest_source(args.shared_root, new) if args.pending else (args.source_repo, args.source_user)
    except (OSError, ValueError) as exc:
        print(f"switchyard: no Director told of the new release: {exc}")
        return 0
    registry = transition.REGISTRY
    prov_root = switchyard_privileged_provision_root()
    vm_runner: Path | None = None
    vm_runner_error = ""
    try:
        vm_runner = _vm_runner_path(args.shared_root, new)
    except RuntimeError as exc:
        vm_runner_error = str(exc)

    def _require_vm_runner() -> Path:
        if vm_runner is None:
            raise RuntimeError(vm_runner_error or "no root-owned switchyard-project-vm installed")
        return vm_runner

    line = run(new=new, repo=repo, user=user,
               tenants=lambda: (transition.root_tenants(provision_root=prov_root, registry=registry)
                                if prov_root.exists() else ([], [])),
               registered=lambda project: (registry / f"{project}.json").is_file(),
               current_release=lambda project: effective_unit(project).release_commit, upgrade_only=args.pending,
               vm_tenants=vm_release.discover_vms,
               vm_inspect=lambda target, commit: vm_inspect_via_runner(target, commit, runner_path=_require_vm_runner()),
               vm_tell=lambda target, commit, current, text: vm_tell_via_runner(
                   target, commit, current, text, runner_path=_require_vm_runner()),
               archived_to_vm=lambda project: tenant_placement.moved_to(project, registry) == "vm")
    if not args.pending:
        print(line)
        why = ensure_timer()  # SYRD-940: boards that start after this install are told by root's timer
        if why:
            print(f"switchyard: boards that start later will not be told of new releases: {why}")
    elif " told 0 Directors" not in line or "; not told: " in line:  # the timer's run: what it told, or could not
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
