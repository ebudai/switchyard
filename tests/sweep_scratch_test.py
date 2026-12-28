#!/usr/bin/env python3
"""SYRD-1153: a sweep that is stopped or killed leaves no `/tmp/sweep.*` and no base checkout behind after the next one.

Real sweeps of a small tree, killed for real.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import fixture_processes  # SYRD-1252: the stand-ins are started through it
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import sweep  # noqa: E402
import sweep_scratch  # noqa: E402

CHECKS = 0
WAITS = "import pathlib, time\npathlib.Path('started').write_text('')\ntime.sleep(600)\n"


def check(cond: object, detail: object) -> None:
    global CHECKS
    assert cond, detail
    CHECKS += 1


def until(what: str, answer) -> object:
    deadline = time.monotonic() + 60
    while not (found := answer()):
        assert time.monotonic() < deadline, f"never: {what}"
        time.sleep(0.05)
    return found


def sweeping(tree: Path, suite: str, out: Path) -> tuple[subprocess.Popen, Path]:
    """A sweep that is in the middle of the suite, and the folder it runs it in."""
    (tree / "started").unlink(missing_ok=True)
    env = {**os.environ, "HOME": str(tree / "home"), "XDG_CACHE_HOME": str(tree / "cache")}
    run = subprocess.Popen([sys.executable, "-B", str(HERE / "sweep.py"), "--root", str(tree), "--out", str(out), "--no-sandbox",
                            "--jobs", "1", suite], stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT, env=env)
    until("the suite started", (tree / "started").exists)
    return run, folder_of(out, suite)


def folder_of(out: Path, suite: str) -> Path:
    log = (out / f"{suite}.log").read_text()
    return Path(json.loads(re.search(r"folders (\[.*\])", log)[1])[0])


def next_sweep(tree: Path, out: Path) -> None:
    env = {**os.environ, "HOME": str(tree / "home"), "XDG_CACHE_HOME": str(tree / "cache")}
    done = subprocess.run([sys.executable, "-B", str(HERE / "sweep.py"), "--root", str(tree), "--out", str(out), "--no-sandbox",
                           "--jobs", "1", "quick_test"], capture_output=True, text=True, env=env, timeout=120)
    check(done.returncode == 0, done.stdout + done.stderr)
    check(not folder_of(out, "quick_test").exists(), "and it left nothing itself")


def suites(tmp: Path) -> None:
    tree, out = tmp / "tree", tmp / "out"
    (tree / "tests").mkdir(parents=True)
    (tree / "tests" / "waits_test.py").write_text(WAITS)
    (tree / "tests" / "quick_test.py").write_text("pass\n")

    stopped, folder = sweeping(tree, "waits_test", out)
    check((folder / sweep_scratch.LOCK).is_file(), "it holds its folder")
    next_sweep(tree, out)
    check((folder / "home").is_dir(), "another sweep leaves a running one's folder alone")
    stopped.send_signal(signal.SIGTERM)
    stopped.wait(timeout=60)
    until("a stopped sweep's own folder is gone", lambda: not folder.exists())

    killed, folder = sweeping(tree, "waits_test", out)
    suite = int(subprocess.run(["pgrep", "-P", str(killed.pid), "-f", "waits_test"], capture_output=True, text=True).stdout.split()[0])
    (folder / "tmp" / "left").write_text("left")
    killed.kill()
    killed.wait()
    try:
        next_sweep(tree, out)
        check((folder / "tmp" / "left").exists(), "its suite still runs in it")
    finally:
        os.kill(suite, signal.SIGKILL)
    until("the suite ended", lambda: not sweep_scratch.folder_removal.users(folder))
    next_sweep(tree, out)
    check(not folder.exists(), "the next sweep removed the killed one's")


def killed_while_removing(tmp: Path) -> None:
    """A real sweep, killed while it clears up after a suite that left many files."""
    tree, out = tmp / "tree", tmp / "out"
    (tree / "tests").mkdir(parents=True)
    (tree / "tests" / "quick_test.py").write_text("pass\n")
    for many in (30_000, 60_000, 120_000):  # more when the machine was too fast to be caught at it
        (tree / "tests" / "many_test.py").write_text(
            f"import os, pathlib\nhome = pathlib.Path(os.environ['HOME'])\nfor n in range({many}): (home / str(n)).touch()\n"
            "pathlib.Path('started').write_text('')\n")
        sweeper, folder = sweeping(tree, "many_test", out)
        while sweeper.poll() is None and (folder / "home").is_dir() and len(os.listdir(folder / "home")) >= many:
            time.sleep(0.001)
        sweeper.kill()
        sweeper.wait()
        left = sum(len(files) for _path, _folders, files in os.walk(folder))
        if 1 < left < many:
            break
    check(1 < left < many and (folder / sweep_scratch.LOCK).exists(), f"killed in the middle, and still marked: {left} of {many}")
    next_sweep(tree, out)
    check(not folder.exists(), "the next sweep removed the rest")


CUT = """
import os, signal, sys
from pathlib import Path
sys.path[:0] = [sys.argv[1], str(Path(sys.argv[1]).parent)]
import sweep_scratch
parent, whose, calls = Path(sys.argv[2]), sys.argv[3], int(sys.argv[4])
folder = sweep_scratch.make(sweep_scratch.SUITE, parent)
for name in ("home/a", "home/b", "home/deep/c", "tmp/d", "file"):
    (folder / name).parent.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(name)
def counted(real):
    def call(*args, **more):
        global calls
        if calls == 0:
            os.kill(os.getpid(), signal.SIGKILL)
        calls -= 1
        return real(*args, **more)
    return call
os.unlink, os.rmdir = counted(os.unlink), counted(os.rmdir)
listed = os.listdir
os.listdir = lambda where: sorted(listed(where))  # the lock file first: filesystems differ, and tmpfs has it last
if whose == "its own":
    sweep_scratch.discard(folder)
else:
    os.close(sweep_scratch._held.pop(str(folder)))  # as if the sweep that made it had been killed
    sweep_scratch.remove_left_behind(sweep_scratch.SUITE, parent)
"""


def cut_short(tmp: Path) -> None:
    """Killed before each single deletion in turn, a removal leaves a folder that is still marked, or an empty one."""
    for whose in ("its own", "another's"):
        states = []
        for calls in range(100):
            parent = tmp / f"{whose[:3]}{calls}"
            parent.mkdir()
            done = subprocess.run([sys.executable, "-B", "-c", CUT, str(HERE), str(parent), whose, str(calls)], timeout=60)
            if done.returncode == 0:
                break
            check(done.returncode == -signal.SIGKILL, done)
            [folder] = parent.iterdir()
            states.append(sorted(os.listdir(folder)))
            if states[-1]:
                check(sweep_scratch.LOCK in states[-1], f"{whose}, cut before deletion {calls + 1}: {states[-1]}")
                sweep_scratch.remove_left_behind(sweep_scratch.SUITE, parent)
                check(not folder.exists(), f"{whose}, cut before deletion {calls + 1}: the next sweep removed it")
        check(not list(parent.iterdir()), f"{whose}: nothing is left when it is not cut short")
        check(len(states) == 10 and states.count([]) == 1 and states[-1] == [], f"{whose}: {states}")


def unfinished(tmp: Path) -> None:
    """A removal that cannot finish, with no kill."""
    real = os.unlink

    def stuck(name, *args, **more) -> None:
        if name == "stuck":
            raise PermissionError(1, "not permitted", name)
        real(name, *args, **more)

    def raced(name, *args, **more) -> None:
        real(name, *args, **more)
        if name == sweep_scratch.LOCK:
            (folder / "late").write_text("written by a process of the suite")

    folder = sweep_scratch.make(sweep_scratch.SUITE, tmp)
    child = fixture_processes.standin(["sleep", "600"], cwd=folder)
    try:
        sweep_scratch.discard(folder)
        check(not folder.exists(), "a sweep's own folder goes although a suite left a process in it")
    finally:
        child.kill()
        child.wait()

    for unlink, stays in ((stuck, "home"), (raced, "late")):
        folder = sweep_scratch.make(sweep_scratch.SUITE, tmp)
        (folder / "home").mkdir()
        (folder / "home" / "stuck").write_text("")
        with mock.patch.object(os, "unlink", unlink):
            sweep_scratch.discard(folder)
        check(sorted(os.listdir(folder)) == [sweep_scratch.LOCK, stays] and str(folder) not in sweep_scratch._held,
              f"what stays is marked, and free for the next sweep: {os.listdir(folder)}")
        check(sweep_scratch.remove_left_behind(sweep_scratch.SUITE, tmp) == [folder] and not folder.exists(), "which removes it")


def checkouts(tmp: Path) -> None:
    repo = tmp / "beside" / "repo"
    repo.mkdir(parents=True)
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    for argv in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "base"]):
        subprocess.run([*git, *argv], check=True)
    code = ("import sys, time\nfrom pathlib import Path\nsys.path.insert(0, sys.argv[1])\nimport sweep\n"
            "with sweep._clean_checkout(Path(sys.argv[2]), 'HEAD') as tree:\n    print(tree, flush=True)\n    time.sleep(600)\n")
    held = subprocess.Popen([sys.executable, "-B", "-c", code, str(HERE), str(repo)], stdout=subprocess.PIPE, text=True)
    left = Path(held.stdout.readline().strip()).parent
    check(left.parent == repo.parent and (left / "tree" / ".git").exists(), left)
    sweep_scratch.clean_up(repo)
    check((left / "tree" / ".git").exists(), "a running sweep's checkout stays")
    with mock.patch.object(sweep_scratch.folder_removal, "users", return_value=""):
        sweep_scratch.clean_up(repo)
    check((left / "tree" / ".git").exists(), "its lock alone keeps it")
    held.kill()
    held.wait()
    held.stdout.close()
    sweep_scratch.clean_up(repo)
    known = subprocess.run([*git, "worktree", "list", "--porcelain"], capture_output=True, text=True).stdout
    check(not left.exists() and known.count("worktree ") == 1, f"a killed one's is gone, and git no longer lists it: {known}")


def others(tmp: Path) -> None:
    """What is not certainly a dead sweep's stays."""
    precious = tmp / "precious"
    precious.mkdir()
    (precious / sweep_scratch.LOCK).write_text("")
    older = tmp / "sweep.older"
    older.mkdir()
    (tmp / "sweep.link").symlink_to(precious)
    (tmp / "sweep.file").write_text("")
    linked = tmp / "sweep.linked-lock"
    linked.mkdir()
    (linked / sweep_scratch.LOCK).symlink_to(precious / sweep_scratch.LOCK)
    rename, taken = Path.rename, []

    def named(path: Path, target: Path) -> Path:
        with path.open("r+") as again:
            try:
                fcntl.flock(again, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                taken.append(target.name)
        return rename(path, target)

    with mock.patch.object(Path, "rename", named):
        mine = sweep_scratch.make(sweep_scratch.SUITE, tmp)
    check(taken == [sweep_scratch.LOCK], "the lock is held before it has its name")
    dead = tmp / "sweep.dead"
    dead.mkdir()
    (dead / sweep_scratch.LOCK).write_text("")
    used = tmp / "sweep.used"
    used.mkdir()
    (used / sweep_scratch.LOCK).write_text("")
    looked_at: list[Path] = []
    child = fixture_processes.standin(["sleep", "600"], cwd=used)
    try:
        removed = sweep_scratch.remove_left_behind(sweep_scratch.SUITE, tmp, before=looked_at.append)
    finally:
        child.kill()
        child.wait()
    check(removed == looked_at == [dead], f"only the dead one's, and nothing was done to the others first: {removed} {looked_at}")
    check(used.exists(), "a process works in it")
    check(older.exists() and precious.exists() and (tmp / "sweep.link").is_symlink() and linked.exists() and mine.exists(),
          sorted(tmp.iterdir()))
    sweep_scratch.discard(mine)
    check(not mine.exists() and str(mine) not in sweep_scratch._held, "one's own goes when it is discarded")


def main() -> int:
    check("sweep_scratch.py" in sweep.TOOL_FILES, "a base result made with another version of it is not reused")
    for part in (suites, killed_while_removing, cut_short, unfinished, checkouts, others):
        tmp = Path(tempfile.mkdtemp(prefix="s1153sw."))
        try:
            part(tmp)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    print(f"sweep_scratch_test: ok ({CHECKS} checks)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
