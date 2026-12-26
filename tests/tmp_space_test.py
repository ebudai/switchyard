#!/usr/bin/env python3
"""SYRD-1153: `switchyard status` says when /tmp is nearly full and what fills it, and nothing while there is room."""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
import live_boundary  # noqa: E402

live_boundary.isolate()
from scripts import project_status, tmp_space  # noqa: E402

MIB = 1024 * 1024
CHECKS = 0


def check(cond: object, detail: object) -> None:
    global CHECKS
    assert cond, detail
    CHECKS += 1


def full(used: float, *, files: float = 0.1, total: int = 1000 * MIB):
    """A filesystem of 1000 MiB, this much of it used."""
    return lambda _path: SimpleNamespace(f_blocks=total // 4096, f_frsize=4096, f_bavail=int(total * (1 - used)) // 4096,
                                         f_files=1000, f_ffree=int(1000 * (1 - files)))


def fill(path: Path, mebibytes: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(os.urandom(mebibytes * MIB))


def measured(tmp: Path) -> None:
    me = tmp_space._account(os.geteuid())
    for number in range(3):
        fill(tmp / f"claude-{os.geteuid()}" / "s" / str(number) / "scratchpad" / "clone", 4)
    fill(tmp / "copilot-version.x8fk2a1q" / "a" / "pkg", 3)
    fill(tmp / "copilot-version.pp0fk2zz" / "pkg", 3)
    fill(tmp / "one-file", 1)
    os.link(tmp / "one-file", tmp / "copilot-version.pp0fk2zz" / "same")
    (tmp / "link").symlink_to("/usr")
    check(tmp_space.report(tmp, statvfs=full(0.79)) is None and tmp_space.lines(None) == [], "there is room")
    found = tmp_space.report(tmp, statvfs=full(0.93))
    largest = [(one["what"], one["entries"], one["bytes"] // MIB, one["account"]) for one in found["largest"][:2]]
    check(largest == [("Claude Code sessions' scratchpads", 1, 12, me), ("copilot-version.*", 2, 6, me)], found)
    lines = tmp_space.lines(found)
    check(lines[0].startswith("switchyard: WARNING: ") and "93% full: 930 MiB of 1000 MiB" in lines[0] and "every project" in lines[0], lines)
    check(any("12 MiB  Claude Code sessions' scratchpads (" in line for line in lines)
          and any("copilot-version.* (2 entries, " in line for line in lines), lines)
    check(not any("only readable by" in line for line in lines), "all of it could be read")
    found = tmp_space.report(tmp, statvfs=full(0.5, files=0.9))
    check(found is not None, "no room for more files, though for more bytes")
    check("more files (90% of them used)" in tmp_space.lines(found)[0], "and it says so")

    closed = tmp / "closed"
    fill(closed / "inner" / "file", 1)
    closed.chmod(0)
    try:
        said = tmp_space.lines(tmp_space.report(tmp, statvfs=full(0.93)))[-1]
        check(f"only readable by {me}" in said and "sudo switchyard status" in said, said)
    finally:
        closed.chmod(0o700)
    with mock.patch.object(tmp_space, "MEASURE_SECONDS", -1.0):
        found = tmp_space.report(tmp, statvfs=full(0.93))
        check(not found["measured_in_time"] and "not measured within" in tmp_space.lines(found)[-1], tmp_space.lines(found))
    check(tmp_space.report(tmp / "none") is None, "no such folder")


def odd_names(tmp: Path) -> None:
    """Any account can make these, and root may read the answer."""
    names = {b"\x1b]0;owned\x07\x1b[2J": r"\x1b]0;owned\x07\x1b[2J", b"x\nswitchyard: everything is fine": r"x\nswitchyard: everything is fine",
             b"caf\xe9-data": r"caf\udce9-data", "\u202egpj".encode(): r"\u202egpj"}
    for name in names:
        os.mkdir(os.path.join(os.fsencode(tmp), name))
        with open(os.path.join(os.fsencode(tmp), name, b"file"), "wb") as out:
            out.write(b"x" * MIB)
    found = tmp_space.report(tmp, statvfs=full(0.93))
    check({one["what"] for one in found["largest"]} == set(names.values()), found["largest"])
    lines = tmp_space.lines(found)
    check(all(line.isascii() and line.isprintable() for line in lines) and len(lines) == 1 + len(names), lines)


def shown(tmp: Path) -> None:
    """The command itself, as text and as JSON."""
    def status(**more: object) -> str:
        said: list[str] = []
        with (mock.patch.object(project_status, "_postgres_warning", return_value=""), mock.patch.object(project_status, "_sudo_warnings", return_value=[]),
              mock.patch.object(project_status, "switchyard_runtime_copy_statuses", return_value=[])):
            project_status.switchyard_status_command(config_dir=tmp / "configs", registry_dir=tmp / "registry", print_func=said.append, **more)
        return "\n".join(said)

    (tmp / "configs").mkdir()
    (tmp / "registry").mkdir()
    real = tmp_space.report
    for used, says in ((0.5, False), (0.93, True)):
        with mock.patch.object(tmp_space, "report", lambda: real(tmp, statvfs=full(used))):
            check(("is 93% full" in status()) == says, f"{used}: the text")
            check(("temporary_space" in json.loads(status(json_output=True))) == says, f"{used}: the JSON")


def main() -> int:
    for part in (measured, odd_names, shown):
        with tempfile.TemporaryDirectory(prefix="s1153tmp-") as raw:
            part(Path(raw))
    print(f"tmp_space_test: ok ({CHECKS} checks)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
