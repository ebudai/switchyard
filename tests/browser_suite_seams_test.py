#!/usr/bin/env python3
"""SYRD-983: the two seams the board's browser suites stand on stay true to what they stand in for.

* The in-memory board the page suites serve (tests/ticket_board_ui_harness.InMemoryTicketBoardApp) takes every
  keyword the real board's method of the same name takes, so the server's calls reach it as they reach the real one.
  Main first, from a git archive of its scripts and tests: its create_ticket lacks the `test_tier` the server has
  passed since SYRD-836, so every plain create from the page failed there ("got an unexpected keyword argument
  'test_tier'"), and ticket_board_ui_audit_test with it. Then this tree: no method lacks one.
* tests/browser_launch.launch: Playwright's own Chromium; when that build is not installed ("Executable doesn't
  exist"), the newest installed headless shell by build number, never by the name's sort; any other failure, an
  explicit executable_path that fails, or no shell installed is raised as it was -- never a skip.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
#: Main's commit this ticket is cut from: the before-run's tree.
BEFORE = "cb6c0f73a37efce093ae95e535ac16ddf94d7ae3"
CHECKS = 0


def check(condition: object, detail: str) -> None:
    global CHECKS
    assert condition, detail
    CHECKS += 1


def drift(root: Path) -> list[str]:
    """In a child on `root`'s own modules: each harness method's keywords the real board's same method takes and it
    does not (a method taking **kwargs takes them all)."""
    code = """
import inspect, json, sys
sys.path[:0] = [sys.argv[1], sys.argv[1] + "/tests"]
from scripts.ticket_board.app import TicketBoardApp as real
from ticket_board_ui_harness import InMemoryTicketBoardApp as fake
out = []
for name, method in sorted(vars(fake).items()):
    if name.startswith("_") or not callable(method) or not callable(getattr(real, name, None)):
        continue
    mine, theirs = inspect.signature(method).parameters, inspect.signature(getattr(real, name)).parameters
    if any(p.kind is p.VAR_KEYWORD for p in mine.values()):
        continue
    out += [f"{name}: {key}" for key, p in theirs.items()
            if key != "self" and p.kind in (p.KEYWORD_ONLY, p.POSITIONAL_OR_KEYWORD) and key not in mine]
print(json.dumps(out))
"""
    child = subprocess.run([sys.executable, "-c", code, str(root)], capture_output=True, text=True, timeout=300,
                           stdin=subprocess.DEVNULL, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    assert child.returncode == 0, child.stderr[-3000:]
    return json.loads(child.stdout.strip().splitlines()[-1])


def tree_at(commit: str, into: Path) -> Path:
    archive = subprocess.run(["git", "-C", str(ROOT), "archive", "--format=tar", commit, "scripts", "tests"],
                             capture_output=True, check=True, timeout=300).stdout
    into.mkdir(parents=True)
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(into, filter="data")
    return into


class Missing(Exception):
    pass


class FakeChromium:
    """Playwright's chromium as far as launch goes: `own` is whether its own build is installed."""

    def __init__(self, own: bool, failure: str = "") -> None:
        self.own, self.failure, self.calls = own, failure, []

    def launch(self, **options):
        self.calls.append(options)
        if self.failure:
            raise Missing(self.failure)
        path = options.get("executable_path")
        if path is None and not self.own or path is not None and not Path(path).is_file():
            raise Missing(f"BrowserType.launch: Executable doesn't exist at {path or '/nowhere/chrome-headless-shell'}")
        return ("browser", options)


class FakePlaywright:
    def __init__(self, chromium: FakeChromium) -> None:
        self.chromium = chromium


def launches() -> dict:
    sys.path[:0] = [str(ROOT / "tests")]
    import browser_launch

    seen: dict = {}
    with tempfile.TemporaryDirectory(prefix="syrd983-shells.") as tmp:
        for build in ("999", "10000"):
            shell = Path(tmp) / f"chromium_headless_shell-{build}/chrome-headless-shell-linux64/chrome-headless-shell"
            shell.parent.mkdir(parents=True)
            shell.write_text("")

        def attempt(chromium: FakeChromium, **options) -> tuple:
            """What launch answered -- the browser, or the exception it raised, by type and message -- and the
            launches it made; a wrong answer of any kind is then a failed check, never a crash."""
            try:
                return browser_launch.launch(FakePlaywright(chromium), **options), chromium.calls
            except Exception as exc:  # noqa: BLE001 - the answer under test
                return f"{type(exc).__name__}: {exc}", chromium.calls

        closed = "Target page, context or browser has been closed"
        saved, real_installed = os.environ.get("PLAYWRIGHT_BROWSERS_PATH"), browser_launch.installed_shells
        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = seen["tmp"] = tmp
        try:
            seen["own"] = attempt(FakeChromium(own=True), viewport=None)
            seen["fallback"] = attempt(FakeChromium(own=False), slow_mo=5)
            seen["other failure"] = attempt(FakeChromium(own=True, failure=closed))
            seen["explicit path"] = attempt(FakeChromium(own=False), executable_path=f"{tmp}/no-such-chrome")
            browser_launch.installed_shells = lambda: []
            seen["none installed"] = attempt(FakeChromium(own=False))
        finally:
            browser_launch.installed_shells = real_installed
            if saved is None:
                os.environ.pop("PLAYWRIGHT_BROWSERS_PATH", None)
            else:
                os.environ["PLAYWRIGHT_BROWSERS_PATH"] = saved
    return seen


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="syrd983-before.") as tmp:
        before = drift(tree_at(BEFORE, Path(tmp) / "before"))
    check(before == ["create_ticket: test_tier"],
          f"main: the in-memory board's create_ticket lacks the server's test_tier, and nothing else drifts: {before}")
    after = drift(ROOT)
    check(after == [], f"the in-memory board takes every keyword the real board's same method takes: {after}")

    seen = launches()
    check(seen["own"] == (("browser", {"headless": True, "viewport": None}), [{"headless": True, "viewport": None}]),
          f"Playwright's own Chromium, headless, with the suite's options, once: {seen['own']}")
    newest = f"{seen['tmp']}/chromium_headless_shell-10000/chrome-headless-shell-linux64/chrome-headless-shell"
    fallback = {"headless": True, "slow_mo": 5, "executable_path": newest}
    check(seen["fallback"] == (("browser", fallback), [{"headless": True, "slow_mo": 5}, fallback]),
          f"its build missing: the newest installed headless shell by build (10000, not 999), same options: "
          f"{seen['fallback']}")
    missing = "Missing: BrowserType.launch: Executable doesn't exist at "
    for case, raised in (("other failure", "Missing: Target page, context or browser has been closed"),
                         ("explicit path", f"{missing}{seen['tmp']}/no-such-chrome"),
                         ("none installed", f"{missing}/nowhere/chrome-headless-shell")):
        check(seen[case][0] == raised and len(seen[case][1]) == 1,
              f"{case}: the launch's own failure is raised as it was, after one launch: {seen[case]}")
    print(f"browser_suite_seams_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
