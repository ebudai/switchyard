#!/usr/bin/env python3
"""SYRD-926: `switchyard-bounded` passes a redirected output through byte for byte, and a cut is loud.

sapi redirected a tar written by a wrapped command to a file and got 65,569 bytes of an 8,478,720-byte tar, with
exit 0: every output was cut to 64 KiB, head and tail, and decoded as UTF-8 with replacement, so binary output was
altered even under the limit, and nothing but the marker inside the output said so. Now:

- **A redirected output is the command's own.** To a file or a pipe, stdout and stderr each arrive byte for byte,
  unlimited, with no flag, and while the command runs (it writes there directly).
- **Nothing the command writes is decoded**, on any path: a redirected one, or a terminal's kept head and tail.
- **A terminal's output is still bounded**, at 1 MiB now (was 64 KiB), each stream on its own: a redirected stdout
  is whole while a terminal stderr is cut.
- **A cut is loud:** a stderr line names the stream and the bytes omitted, and a command that exited 0 exits 123.
  A command's own failure keeps its status. An explicit `--output-limit` bounds a redirected output too, loudly.

SYRD-938 pins what SYRD-926's Audit found unpinned:
- **An odd limit:** the omitted count is the size less the bytes kept (twice half the limit).
- **A negative limit** is refused before anything runs.
- **Exactly the limit** is complete and silent; one byte more is cut and loud.
- **Cut with processes left over:** 125 wins (the more serious), and the verdict names both. The wrapper's own run is
  stood in for here: no process an unprivileged test can start survives SIGKILL.
- **stdin** is /dev/null, even when the caller's is a pipe with data in it.

Main (BEFORE) runs first, from a git archive, and shows each defect; then this tree. Real processes throughout: the
entry script with its output to a file, to a pipe, and to pseudo-terminals in raw mode, so the bytes read are the
bytes written.
"""

from __future__ import annotations

import io
import json
import os
import random
import re
import select
import subprocess
import sys
import tarfile
import tempfile
import tty
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BEFORE = "abf2d686482fa4dc4b875c4f70cc016007f28873"
CHECKS = 0
MIB = 1024 * 1024
VERDICT = re.compile(rb"switchyard-bounded: exit 0 after [0-9.]+s\n")


def check(condition: object, detail: str) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(detail)
    CHECKS += 1


def tree_at(commit: str, into: Path) -> Path:
    archive = subprocess.run(["git", "-C", str(ROOT), "archive", commit, "scripts"], check=True,
                             capture_output=True).stdout
    into.mkdir(parents=True)
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(into, filter="data")
    return into


def running(marker: str) -> bool:
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            argv = (entry / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
            state = (entry / "stat").read_text().rsplit(")", 1)[1].split()[0]
        except (OSError, IndexError):
            continue
        if marker in argv and state != "Z" and "bounded_exec_output_test" not in argv:
            return True
    return False


class Runner:
    """The entry script of one tree, run as a role runs it: in a session of its own, with a pane-state directory."""

    def __init__(self, root: Path, work: Path) -> None:
        self.wrapper = root / "scripts" / "switchyard-bounded"
        self.work = work
        state = work / "pane-state"
        state.mkdir(parents=True)
        home = work / "home"
        home.mkdir()
        self.env = {"PATH": "/usr/bin:/bin", "HOME": str(home), "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1",
                    "TICKET_BOARD_PANE_STATE_DIR": str(state)}

    def argv(self, args: list[str]) -> list[str]:
        return [sys.executable, str(self.wrapper), *args]

    def to_file(self, args: list[str]) -> tuple[int, bytes, bytes]:
        """stdout to a file, stderr to a pipe."""
        target = self.work / "out.bin"
        with target.open("wb") as handle:
            done = subprocess.run(self.argv(args), stdin=subprocess.DEVNULL, stdout=handle, stderr=subprocess.PIPE,
                                  env=self.env, cwd=self.work, start_new_session=True, check=False)
        return done.returncode, target.read_bytes(), done.stderr

    def with_stdin(self, args: list[str], data: bytes) -> tuple[int, bytes, bytes]:
        """The caller's stdin a pipe holding `data`."""
        done = subprocess.run(self.argv(args), input=data, capture_output=True, env=self.env, cwd=self.work,
                              start_new_session=True, check=False)
        return done.returncode, done.stdout, done.stderr

    def to_pipes(self, args: list[str]) -> tuple[int, bytes, bytes]:
        done = subprocess.run(self.argv(args), stdin=subprocess.DEVNULL, capture_output=True, env=self.env,
                              cwd=self.work, start_new_session=True, check=False)
        return done.returncode, done.stdout, done.stderr

    def live(self) -> tuple[int, bytes]:
        """A command that says `early`, then waits for this test to have read it; under a deadline."""
        gate = self.work / "gate"
        proc = subprocess.Popen(self.argv(["--deadline", "15s", "--grace", "1", "--", "bash", "-c",
                                           f"echo early; until [ -e {gate} ]; do sleep 0.05; done; echo late"]),
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                env=self.env, cwd=self.work, start_new_session=True)
        first = proc.stdout.readline()
        gate.touch()
        rest = proc.stdout.read()
        proc.wait()
        gate.unlink()
        return proc.returncode, first + rest

    def to_terminals(self, args: list[str], *, stdout_terminal: bool = True) -> tuple[int, bytes, bytes]:
        """stderr to a pseudo-terminal, and stdout to another (or to a file); raw, so nothing is translated."""
        masters, slaves = {}, {}
        for name in ("stdout", "stderr") if stdout_terminal else ("stderr",):
            masters[name], slaves[name] = os.openpty()
            tty.setraw(slaves[name])
        target = self.work / "out.bin"
        with target.open("wb") as handle:
            proc = subprocess.Popen(self.argv(args), stdin=subprocess.DEVNULL,
                                    stdout=slaves.get("stdout", handle), stderr=slaves["stderr"], env=self.env,
                                    cwd=self.work, start_new_session=True)
            for fd in slaves.values():
                os.close(fd)
            got = {name: bytearray() for name in masters}
            open_ = dict(masters)
            while open_:
                ready, _, _ = select.select(list(open_.values()), [], [])
                for name, fd in list(open_.items()):
                    if fd not in ready:
                        continue
                    try:
                        chunk = os.read(fd, 65536)
                    except OSError:  # EIO: every writer has closed the terminal
                        chunk = b""
                    if chunk:
                        got[name] += chunk
                    else:
                        del open_[name]
                        os.close(fd)
            proc.wait()
        out = bytes(got["stdout"]) if stdout_terminal else target.read_bytes()
        return proc.returncode, out, bytes(got["stderr"])


def probe(root: Path) -> dict:
    """Every case, on one tree."""
    with tempfile.TemporaryDirectory(prefix="syrd926.") as tmp:
        work = Path(tmp)
        rng = random.Random(926)
        payloads = {"200k": rng.randbytes(200_000), "200k-err": rng.randbytes(200_000), "3m": rng.randbytes(3 * MIB),
                    "3m-err": rng.randbytes(3 * MIB), "small": b"\xff\xfe\x00\x80tar\xc3(\n"}
        for name, data in payloads.items():
            (work / name).write_bytes(data)
        run = Runner(root, work)
        cat = lambda *names, code=0: ["--deadline", "1m", "--", "bash", "-c",  # noqa: E731
                                      " ; ".join([f"cat {names[0]}", *(f"cat {n} >&2" for n in names[1:]),
                                                  f"exit {code}"])]
        got = {
            "sapi": run.to_file(["--deadline", "1m", "--", "head", "-c", "200000", "/dev/urandom"]),
            "file": run.to_file(cat("200k")),
            "pipes": run.to_pipes(cat("200k", "200k-err")),
            "small": run.to_file(cat("small")),
            "live": run.live(),
            "terminal": run.to_terminals(cat("3m", "3m-err")),
            "terminal small": run.to_terminals(cat("small")),
            "terminal failed": run.to_terminals(cat("3m", code=3)),
            "file and terminal": run.to_terminals(cat("3m", "3m-err"), stdout_terminal=False),
            "explicit": run.to_file(["--output-limit", "1000", *cat("200k")]),
            "timeout": run.to_file(["--deadline", "2s", "--grace", "1", "--", "bash", "-c",
                                    "printf partial-926; exec sleep 1000.9261"]),
        }
        got["timeout left"] = running("1000.9261")
        return {"payloads": payloads, **got}


VERDICT_OF = r'''
import json, sys
sys.path.insert(0, sys.argv[1] + "/scripts")
from ticket_board import bounded_exec as b
case = json.loads(sys.argv[2])
cut = b.Output(b"head\n[... 5 bytes omitted ...]\ntail", 13, 8, 5) if case["cut"] else None
b.run = lambda *_a, **_k: b.Result("completed", case["returncode"], 1.5,
                                   "still present after cleanup: [4242]" if case["leftover"] else "",
                                   leftover=[4242] if case["leftover"] else [], stdout=cut)
raise SystemExit(b.main(["--deadline", "1m", "--", "true"]))
'''


def pins(root: Path) -> dict:
    """SYRD-938's cases, on one tree."""
    with tempfile.TemporaryDirectory(prefix="syrd938.") as tmp:
        work = Path(tmp)
        rng = random.Random(938)
        payloads = {"200k": rng.randbytes(200_000), "1000": rng.randbytes(1000), "1001": rng.randbytes(1001)}
        for name, data in payloads.items():
            (work / name).write_bytes(data)
        run = Runner(root, work)
        cat = lambda name: ["--deadline", "1m", "--", "cat", name]  # noqa: E731
        got = {
            "odd": run.to_file(["--output-limit", "1001", *cat("200k")]),
            "negative": run.to_file(["--output-limit", "-1", "--deadline", "1m", "--", "touch", "ran-938"]),
            "exactly": run.to_file(["--output-limit", "1000", *cat("1000")]),
            "one over": run.to_file(["--output-limit", "1000", *cat("1001")]),
            "stdin": run.with_stdin(["--deadline", "1m", "--", "bash", "-c", "readlink /proc/self/fd/0; cat"],
                                    b"caller-input-938\n"),
        }
        got["negative ran"] = (work / "ran-938").exists()
        for label, case in {"cut and left over": {"cut": True, "leftover": True, "returncode": 0},
                            "left over": {"cut": False, "leftover": True, "returncode": 0},
                            "cut and left over, failed": {"cut": True, "leftover": True, "returncode": 3}}.items():
            done = subprocess.run([sys.executable, "-c", VERDICT_OF, str(root), json.dumps(case)], capture_output=True,
                                  env=run.env, cwd=work, stdin=subprocess.DEVNULL, check=False)
            got[label] = (done.returncode, done.stdout, done.stderr)
        return {"payloads": payloads, **got}


def pinned(got: dict) -> None:
    p = got["payloads"]
    code, out, err = got["odd"]
    counts = re.search(rb"\n\[\.\.\. (\d+) bytes omitted \.\.\.\]\n", out)
    check(code == 123 and out == cut(p["200k"], 1001) and counts and int(counts[1]) == 200_000 - 1000
          and err.startswith(b"switchyard-bounded: stdout was cut: 199000 of its 200000 bytes omitted from the middle, "
                             b"at the output limit of 1001 bytes\n"),
          f"an odd limit keeps twice half of it, and the marker and notice count the size less what was kept: "
          f"{code} {counts and counts[0]!r} {err[:160]!r}")
    code, out, err = got["negative"]
    check(code == 2 and b"argument --output-limit: -1 is not a byte count" in err and not got["negative ran"]
          and out == b"", f"a negative --output-limit is refused before anything runs: {code} {err[-200:]!r}")
    code, out, err = got["exactly"]
    check(code == 0 and out == p["1000"] and VERDICT.fullmatch(err),
          f"output of exactly the limit is complete, with no marker, and nothing is said: {code} {len(out)} {err!r}")
    code, out, err = got["one over"]
    check(code == 123 and out == cut(p["1001"], 1000) and b"\n[... 1 bytes omitted ...]\n" in out
          and err.startswith(b"switchyard-bounded: stdout was cut: 1 of its 1001 bytes omitted from the middle"),
          f"one byte over the limit is cut and said: {code} {err[:160]!r}")
    code, out, err = got["stdin"]
    check(code == 0 and out == b"/dev/null\n",
          f"the command's stdin is /dev/null, not the caller's pipe: {code} {out!r}")
    code, out, err = got["cut and left over"]
    check(code == 125 and out == b"head\n[... 5 bytes omitted ...]\ntail"
          and b"switchyard-bounded: stdout was cut: 5 of its 13 bytes omitted from the middle" in err
          and err.endswith(b"switchyard-bounded: exit 0 after 1.5s; still present after cleanup: [4242]; processes were "
                           b"left over and output was cut, so this exits 125\n"),
          f"cut with processes left over: 125 wins, and the verdict names both: {code} {err!r}")
    code, out, err = got["left over"]
    check(code == 125 and err == b"switchyard-bounded: exit 0 after 1.5s; still present after cleanup: [4242]; "
                                 b"processes were left over, so this exits 125\n",
          f"left over alone: 125, said: {code} {err!r}")
    code, out, err = got["cut and left over, failed"]
    check(code == 3 and err.endswith(b"switchyard-bounded: exit 3 after 1.5s; still present after cleanup: [4242]; "
                                     b"output was cut\n"),
          f"a command's own failure keeps its status, and the cut is still named: {code} {err!r}")


def cut(data: bytes, limit: int) -> bytes:
    half = limit // 2
    return data[:half] + f"\n[... {len(data) - 2 * half} bytes omitted ...]\n".encode() + data[-half:]


def before(got: dict) -> None:
    """Main: every output cut and decoded, silently, with exit 0."""
    p = got["payloads"]
    code, out, _err = got["sapi"]
    check(code == 0 and len(out) != 200_000, f"main, sapi's repro: 200,000 random bytes arrive as {len(out)}, exit {code}")
    code, out, _err = got["file"]
    check(code == 0 and out != p["200k"] and b"bytes omitted" in out,
          f"main: a redirected file is cut, and still exits 0: {len(out)} bytes, exit {code}")
    code, out, _err = got["small"]
    check(code == 0 and out != p["small"] and "�".encode() in out,
          f"main: bytes under the limit are altered by decoding: {out!r}")
    code, out = got["live"]
    check(code == 124 and out == b"early\n",
          f"main: nothing reaches a pipe until the command ends, so a reader cannot answer it: {code} {out!r}")
    code, out, err = got["terminal"]
    check(code == 0 and not out.startswith(p["3m"][:1000]) and b"was cut" not in err,
          f"main: a terminal's head is decoded, and the cut is silent: exit {code}, {err[-300:]!r}")


def candidate(got: dict) -> None:
    p = got["payloads"]
    code, out, err = got["sapi"]
    check(code == 0 and len(out) == 200_000 and VERDICT.fullmatch(err),
          f"sapi's repro: 200,000 random bytes redirected arrive as 200,000, exit 0: {len(out)} {code} {err[-200:]!r}")
    code, out, err = got["file"]
    check(code == 0 and out == p["200k"] and VERDICT.fullmatch(err),
          f"a redirected file gets exactly the bytes written, and stderr only the verdict: {len(out)} {code} {err!r}")
    code, out, err = got["pipes"]
    check(code == 0 and out == p["200k"], f"a stdout pipe gets exactly the bytes written: {len(out)} {code}")
    check(err.startswith(p["200k-err"]) and VERDICT.fullmatch(err[len(p["200k-err"]):]),
          f"a stderr pipe gets exactly the bytes written, then the verdict: {len(err)} {err[-200:]!r}")
    code, out, err = got["small"]
    check(code == 0 and out == p["small"], f"bytes that are not UTF-8 are never decoded: {out!r}")
    code, out = got["live"]
    check(code == 0 and out == b"early\nlate\n",
          f"a redirected output arrives while the command runs: {code} {out!r}")

    code, out, err = got["terminal"]
    check(out == cut(p["3m"], MIB),
          f"a terminal's stdout is cut at 1 MiB, head and tail, the bytes written: {len(out)} {out[MIB // 2:][:80]!r}")
    stderr_notice = (b"switchyard-bounded: stderr was cut: 2097152 of its 3145728 bytes omitted from the middle, at "
                     b"the output limit of 1048576 bytes; redirect stderr to keep all of it\n")
    stdout_notice = stderr_notice.replace(b"stderr", b"stdout")
    kept = cut(p["3m-err"], MIB)
    tail = err[len(kept):]
    check(err.startswith(kept) and tail.startswith(stdout_notice + stderr_notice)
          and re.fullmatch(rb"switchyard-bounded: exit 0 after [0-9.]+s; output was cut, so this exits 123\n",
                           tail[len(stdout_notice + stderr_notice):]) and code == 123,
          f"each cut is said on stderr, naming its stream and the bytes omitted, and exit 0 becomes 123: {code} "
          f"{tail!r}")
    code, out, err = got["terminal small"]
    check(code == 0 and out == p["small"] and VERDICT.fullmatch(err),
          f"a terminal's output under the limit is the bytes written, never decoded, and nothing is said: "
          f"{code} {out!r} {err!r}")
    code, out, err = got["terminal failed"]
    check(code == 3 and out == cut(p["3m"], MIB) and stdout_notice in err and b"exits 123" not in err,
          f"a command's own failure keeps its status; the cut is still said: {code} {err[-300:]!r}")
    code, out, err = got["file and terminal"]
    check(code == 123 and out == p["3m"] and err.startswith(cut(p["3m-err"], MIB)) and stderr_notice in err
          and stdout_notice not in err,
          f"each output is judged on its own: a redirected stdout is whole, a terminal stderr is cut: {code} "
          f"{len(out)} {err[-400:]!r}")
    code, out, err = got["explicit"]
    check(code == 123 and out == cut(p["200k"], 1000)
          and err.startswith(b"switchyard-bounded: stdout was cut: 199000 of its 200000 bytes omitted from the middle, "
                             b"at the output limit of 1000 bytes\n"),
          f"an explicit --output-limit bounds a redirected output too, raw and loudly: {code} {len(out)} {err!r}")
    code, out, err = got["timeout"]
    check(code == 124 and out == b"partial-926" and b"timeout after" in err and not got["timeout left"],
          f"a deadline still stops a command writing to a redirect, which keeps what it wrote: {code} {out!r} {err!r}")


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="syrd926-") as tmp:
        base = probe(tree_at(BEFORE, Path(tmp) / "before"))
    before(base)
    candidate(probe(ROOT))
    pinned(pins(ROOT))
    print(f"bounded_exec_output_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
