#!/usr/bin/python3 -I
"""The PATH sudo gives the programs a Switchyard grant names, on every host (SYRD-1143).

A project's grants let its account, or the person who made it, run one named program with no password. Those programs
name their interpreter by its full path and set their own PATH, and each grant says which PATH sudo gives them. The
copies and grants a project already has are replaced only when that project is upgraded, so whatever puts a release in
place -- `install-switchyard` and `switchyard install-shared-release` -- first writes one rule of root's for all of
them, `/etc/sudoers.d/40-switchyard-secure-path`: sudo gives every program a Switchyard grant can name a PATH of
root's, whatever the host's own configuration says.

- `install` writes that rule, once `visudo -c` accepts it and only if it differs; root only.
- `check` says whether sudo sets a `secure_path` of its own, and what to do when it does not. `switchyard status`
  says the same to root. A host without one is not refused: with the rule in place the programs above do not need it,
  and everything else an operator runs with sudo does. A host with neither is told how to write the rule.

Standard library only: both run it from the release that is about to be put in place.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Callable

SECURE_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
SUDO = "sudo"
DIRECTORY = Path("/etc/sudoers.d")
RULE_NAME = "40-switchyard-secure-path"
HELPERS = "/usr/local/lib/switchyard/*"
#: Every program a grant of Switchyard's names, now or in an earlier release; `*` is a project and matches no slash.
PROGRAMS = (
    f"{HELPERS}/switchyard-tenant-control",
    f"{HELPERS}/switchyard-display-attach",
    f"{HELPERS}/switchyard-publish-ref",
    f"{HELPERS}/switchyard-integrate-main",
    "/opt/switchyard/current/scripts/switchyard-project-vm",
)
Runner = Callable[..., "subprocess.CompletedProcess[str]"]


def defaults_line(*programs: str) -> str:
    """The sudoers line that gives `programs`, and nothing else, root's PATH."""
    return f'Defaults!{", ".join(programs)} secure_path="{SECURE_PATH}"'


def rule() -> str:
    return ("# Switchyard: sudo gives the programs its grants name this PATH, whatever the host's secure_path is.\n"
            f"{defaults_line(*PROGRAMS)}\n")


def _run(argv: list[str], runner: Runner) -> "subprocess.CompletedProcess[str]":
    return runner(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                  env={"PATH": SECURE_PATH, "LANG": "C.UTF-8"})


def install(directory: Path, *, runner: Runner = subprocess.run) -> str:
    """Put the rule in `directory`; why it could not be, or "". A rule visudo refuses is never given its name."""
    target, body = directory / RULE_NAME, rule().encode()
    if not directory.is_dir():
        return f"{directory} is not there"
    try:
        if not target.is_symlink() and target.is_file() and target.read_bytes() == body \
                and target.stat().st_mode & 0o7777 == 0o440:
            return ""
        staged = directory / f".{RULE_NAME}.new"  # sudo reads no name with a dot in it
        staged.unlink(missing_ok=True)
        descriptor = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o440)
        try:
            os.write(descriptor, body)
            os.fchmod(descriptor, 0o440)
        finally:
            os.close(descriptor)
        try:
            checked = _run(["visudo", "-c", "-f", str(staged)], runner)
            if checked.returncode != 0:
                return f"visudo refuses it: {(checked.stdout or 'no output').strip()[-300:]}"
            os.replace(staged, target)
        finally:
            staged.unlink(missing_ok=True)
    except OSError as exc:
        return str(exc)
    return ""


def host_secure_path(*, runner: Runner = subprocess.run) -> str | None:
    """The `secure_path` sudo sets for every command, "" when it sets none, None when that cannot be told.

    Only root is shown sudo's defaults, so for anybody else the answer is None.
    """
    if os.geteuid() != 0:
        return None
    try:
        shown = _run([SUDO, "-V"], runner)
    except OSError:
        return None
    if shown.returncode != 0:
        return None
    found = re.search(r"^Value to override user's \$PATH with:[ \t]*(\S.*)$", shown.stdout or "", re.M)
    if found:
        return found.group(1).strip()
    return "" if re.search(r"^(Sudoers path|Authentication methods|Environment variables)", shown.stdout or "",
                           re.M) else None


def warning(secure_path: str | None) -> list[str]:
    """What to say about a host whose sudo sets no `secure_path`; nothing when it sets one or cannot be asked."""
    if secure_path != "":
        return []
    own = ("Switchyard's own granted programs do not depend on it. Everything else run with sudo here does."
           if (DIRECTORY / RULE_NAME).is_file() else
           f"That includes the programs Switchyard's grants name, for each project not upgraded yet: {DIRECTORY / RULE_NAME} "
           f"is missing. To write it, run `sudo /usr/bin/python3 -I -B {Path(__file__).resolve()} install`.")
    return [
        "sudo on this host sets no secure_path, so a command run with sudo keeps the PATH of whoever runs it, and "
        "root can start a program from a directory of theirs.",
        own,
        f"To set it, run `sudo visudo` and add this line:  Defaults secure_path=\"{SECURE_PATH}\"",
    ]


def install_from(release_root: str, *, runner: Runner = subprocess.run) -> None:
    """As root, before `release_root` becomes current: write the rule that release carries, or this one if it has none.

    Never fatal, as in the installer: a rule that cannot be written is a warning, and the release still goes in.
    """
    carried = Path(release_root) / "scripts" / "ticket_board" / "sudo_secure_path.py"
    program = carried if carried.is_file() else Path(__file__).resolve()
    try:
        runner(["/usr/bin/python3", "-I", "-B", str(program), "install"], stdin=subprocess.DEVNULL)
    except OSError as exc:
        print(f"switchyard: WARNING: {DIRECTORY / RULE_NAME} was not installed: {exc}", file=sys.stderr)


def main(argv: list[str]) -> int:
    if len(argv) != 1 or argv[0] not in ("install", "check"):
        print("usage: sudo_secure_path.py install|check", file=sys.stderr)
        return 2
    if os.geteuid() != 0 or shutil.which("sudo", path=SECURE_PATH) is None:
        return 0  # not a system install, or a host with no sudo and so no grants
    problem = ""
    if argv[0] == "install":
        problem = install(DIRECTORY)
        if problem:
            print(f"switchyard: WARNING: {DIRECTORY / RULE_NAME} was not installed: {problem}. The programs of "
                  "projects not upgraded to this release get their PATH from the host's sudo configuration alone.",
                  file=sys.stderr)
    for line in warning(host_secure_path()):
        print(f"switchyard: WARNING: {line}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
