#!/usr/bin/env python3
"""SYRD-1153: `folder_removal` removes a folder of ours that nobody uses, and touches nothing else.

Real folders and real processes. What needs a second account or a mount runs in a user namespace of its own.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import fixture_processes  # SYRD-1252: the stand-ins are started through it
import sys
import tempfile
import time
import uuid
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.ticket_board import folder_removal as fr  # noqa: E402

MIB = 1024 * 1024
WORD = str(uuid.uuid4())
CHECKS = 0


def check(cond: object, detail: object) -> None:
    global CHECKS
    assert cond, detail
    CHECKS += 1


def folder(base: Path, name: str = "work") -> Path:
    made = base / name / "scratchpad"
    (made / "clone" / "deep").mkdir(parents=True)
    (made / "clone" / "big").write_bytes(b"x" * 2 * MIB)
    (made / "clone" / "deep" / "f").write_text("f")
    return made


def whole(path: Path) -> bool:
    return (path / "clone" / "big").exists() and (path / "clone" / "deep" / "f").exists()


def removes(base: Path) -> None:
    one = folder(base)
    (one / "clone" / "deep").chmod(0o500)  # as a cache, or a test's own fixture, leaves them
    (one / "clone").chmod(0o000)
    outside = base / "outside"
    outside.mkdir()
    (outside / "kept").write_text("kept")
    (one / "link").symlink_to(outside)
    (one / "file-link").symlink_to(outside / "kept")
    done = fr.remove(one)
    check(done.outcome == fr.REMOVED and 2 * MIB <= done.bytes < 3 * MIB and not one.exists(), done)
    check((outside / "kept").read_text() == "kept", "a link in it is removed, not followed")
    check(one.parent.is_dir(), "its parent only when asked")
    check(fr.remove(one).outcome == fr.GONE, "nothing is there now")
    check(fr.remove(folder(base), with_empty_parent=True).outcome == fr.REMOVED and not one.parent.exists(), "asked")
    one = folder(base)
    (one.parent / "other").write_text("")
    check(fr.remove(one, with_empty_parent=True).outcome == fr.REMOVED and (one.parent / "other").exists(), "but it is not empty")

    one.chmod(0o000) if one.exists() else folder(base).chmod(0o000)
    check(fr.remove(one).outcome == fr.REMOVED and not one.exists(), "one that is closed itself")

    asked = [folder(base, "a"), base / "nothing", folder(base, "b")]
    ran = subprocess.run([sys.executable, "-I", "-B", fr.__file__], input=json.dumps([{"path": str(path)} for path in asked]),
                         capture_output=True, text=True, cwd="/", timeout=60)
    check([json.loads(line)["outcome"] for line in ran.stdout.splitlines()] == [fr.REMOVED, fr.GONE, fr.REMOVED], ran)


def in_use(base: Path) -> None:
    one = folder(base, "used")
    big = one / "clone" / "big"

    def used(what: str, said: str, **how: object) -> None:
        argv = how.pop("argv", ["sleep", "600"])
        child = fixture_processes.standin(argv, **{"cwd": "/", "env": {"PATH": "/usr/bin:/bin"}, "stdin": subprocess.DEVNULL, **how})
        try:
            deadline = time.monotonic() + 20
            while said not in (use := fr.users(one, [WORD])) and time.monotonic() < deadline:
                time.sleep(0.05)
            check(said in use and str(child.pid) in use, f"{what}: {use!r}")
            done = fr.remove(one, [WORD])
            check(done.outcome == fr.IN_USE and done.why and whole(one), f"{what}: {done}")
        finally:
            child.kill()
            child.wait()
        check(fr.users(one, [WORD]) == "", f"{what}: not any more")

    code = [sys.executable, "-c"]
    used("a working directory", "has its cwd in it", cwd=one / "clone")
    with big.open("rb") as handle:
        used("an open file", "has a file in it open", stdin=handle)
    used("its command line", "command line", argv=[*code, "import time; time.sleep(600)", str(big)])
    used("its environment", "environment", env={"PATH": "/usr/bin:/bin", "TMPDIR": str(one)})
    used("the session's name", "environment", env={"PATH": "/usr/bin:/bin", "CLAUDE_CODE_SESSION_ID": WORD})
    program = one / "clone" / "sleep"
    shutil.copy(shutil.which("sleep") or "/usr/bin/sleep", program)
    used("a program", "has its exe in it", argv=["renamed", "600"], executable=str(program))
    library = next(line.split()[-1] for line in Path("/proc/self/maps").read_text().splitlines() if "/libc.so" in line)
    shutil.copy(library, one / "clone" / "lib.so")
    with tempfile.TemporaryFile("w+") as told:  # its path comes on standard input, so nothing else names it
        told.write(f"{one}/clone/lib.so\n")
        told.seek(0)
        used("a mapped file", "mapped", argv=[*code, "import ctypes, time\nctypes.CDLL(input())\ntime.sleep(600)"], stdin=told)
    with socket.socket(socket.AF_UNIX) as listening:
        listening.bind(str(one / "s"))
        listening.listen()
        check("socket" in fr.users(one), fr.users(one))
    check(fr.users(one) == "", "nothing uses it now")
    steers = "import time\nopen('/proc/self/comm', 'wb').write(b'\\x1b]0;x\\x07\\ny\\xe9')\ntime.sleep(600)"
    child = fixture_processes.standin([*code, steers, str(one)], cwd="/")
    try:
        deadline = time.monotonic() + 20
        while "0;x" not in (use := fr.users(one)) and time.monotonic() < deadline:
            time.sleep(0.05)
        check("0;x" in use and use.isascii() and use.isprintable(), f"a program's name is shown escaped: {use!r}")
    finally:
        child.kill()
        child.wait()
    beside = folder(base, "beside")
    (longer := beside.with_name("scratchpad-2")).mkdir()
    neighbour = fixture_processes.standin(["sleep", "600"], cwd=longer)
    try:
        check(fr.remove(beside).outcome == fr.REMOVED, "the use of one whose name only begins alike is not its own")
    finally:
        neighbour.kill()
        neighbour.wait()


def swapped(base: Path) -> None:
    """The name is another folder, or a link to one, by the time the folder is emptied."""
    for link in (True, False):
        one, theirs = folder(base, f"swap-{link}"), folder(base, f"theirs-{link}")
        aside = one.with_name("aside")

        def swap(_path: object, _words: object = ()) -> str:
            one.rename(aside)
            one.symlink_to(theirs) if link else theirs.rename(one)
            return ""

        with mock.patch.object(fr, "users", swap):
            done = fr.remove(one)
        check(whole(one) and one.is_symlink() == link, f"what took its place is whole: {done}")
        check(not (aside / "clone").exists(), "the folder that was checked is the one that was emptied")


def refused(base: Path) -> None:
    precious = folder(base, "precious")
    (base / "link").symlink_to(precious)
    (base / "way").symlink_to(precious.parent)
    for path in (base / "link", base / "way" / "scratchpad", precious / "clone" / "big"):
        done = fr.remove(path)
        check(done.outcome == fr.REFUSED and "link" in done.why, done)
    for path in ("scratchpad", "/tmp", "/", f"{precious}/", f"{precious}/../scratchpad", f"{base}//precious/scratchpad"):
        check(fr.remove(path).outcome == fr.REFUSED, path)
    check(os.geteuid() != 0, "never run as root")
    done = fr.remove("/usr/share")  # root's: this account could not empty it even if it were tried
    check(done.outcome == fr.REFUSED and "another account" in done.why, done)
    with mock.patch.object(fr.os, "geteuid", return_value=os.geteuid() + 1):
        done = fr.remove(precious)
    check(done.outcome == fr.REFUSED and "another account" in done.why, done)
    check(whole(precious), "and it is whole")


IN_NAMESPACE = """
import os, subprocess, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from scripts.ticket_board import folder_removal as fr
one, two = Path(sys.argv[2]), Path(sys.argv[3])
(one / "mnt").mkdir()
subprocess.run(["mount", "-t", "tmpfs", "none", str(one / "mnt")], check=True)
(one / "mnt" / "file").write_text("on another filesystem")
done = fr.remove(one)
assert done.outcome == fr.REFUSED and "mounted" in done.why and (one / "mnt" / "file").exists() and (one / "clone" / "big").exists(), done
subprocess.run(["mount", "--bind", str(two / "clone"), "/mnt"], check=True)
print("mounted", flush=True)
sys.stdin.read()
"""


def named(base: Path) -> None:
    """The folder as its filesystem names it, from what the kernel says of the mounts."""
    proc = base / "proc"
    (proc / "self").mkdir(parents=True)
    (proc / "self" / "mountinfo").write_text(
        "1 0 0:1 / / rw - ext4 a rw\n2 1 0:2 / /tmp rw - tmpfs b rw\n3 2 0:3 / /tmp rw - tmpfs c rw\n"
        "4 3 0:4 /part\\040of /tmp/bound rw - ext4 a rw\n")
    for path, place in ((b"/tmp/x/y", (b"0:3", b"/x/y")), (b"/tmp/bound/x", (b"0:4", b"/part of/x")), (b"/home/x", (b"0:1", b"/home/x"))):
        check(fr._place(path, proc) == place, (path, fr._place(path, proc)))


def mounted(base: Path) -> str:
    probe = subprocess.run(["unshare", "-rm", "mount", "-t", "tmpfs", "none", "/mnt"], capture_output=True, text=True)
    if probe.returncode:
        return f"; mounts not checked: {probe.stderr.strip()}"
    one, two = folder(base, "mounted-in"), folder(base, "mounted-elsewhere")
    code = base / "in_namespace.py"
    code.write_text(IN_NAMESPACE)
    # Its arguments and working directory do not name the second folder once it is a sandbox of its own: only the mount does.
    child = subprocess.Popen(["unshare", "-rm", sys.executable, "-B", str(code), str(ROOT), str(one), str(two)],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        check(child.stdout.readline() == "mounted\n", "the namespace's own checks")
        with mock.patch.object(fr, "_read", lambda path, real=fr._read: b"" if path.name in ("cmdline", "environ") else real(path)):
            check("has it mounted" in fr.users(two), "a sandbox has a part of it mounted")
        check(fr.remove(two).outcome == fr.IN_USE and whole(two), "so it stays")
    finally:
        child.stdin.close()
        child.wait(timeout=30)
        child.stdout.close()
    check(fr.remove(two).outcome == fr.REMOVED, "and goes once the sandbox is gone")
    return ""


def main() -> int:
    note = ""
    for part in (removes, in_use, swapped, refused, named, mounted):
        with tempfile.TemporaryDirectory(prefix="s1153fr-") as raw:
            note += part(Path(raw)) or ""
    print(f"folder_removal_test: ok ({CHECKS} checks{note})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
