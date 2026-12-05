#!/usr/bin/env python3
"""SYRD-983, SYRD-986: the seams the board's browser suites stand on stay true to what they stand in for.

* The in-memory board the page suites serve (tests/ticket_board_ui_harness.InMemoryTicketBoardApp) takes every
  keyword the real board's method of the same name takes, so the server's calls reach it as they reach the real one.
  Main first, from a git archive of its scripts and tests: its create_ticket lacks the `test_tier` the server has
  passed since SYRD-836, so every plain create from the page failed there ("got an unexpected keyword argument
  'test_tier'"), and ticket_board_ui_audit_test with it. Then this tree: no method lacks one.
* The in-memory board answers the read-only status routes the page polls -- project completion, the work pause, the
  plan, the Director-capacity alert -- as a board older than each (SYRD-986). Main first: the first three failed
  with an AttributeError ('_pg_connect') on every poll. Anything else sent to its database is refused, saying so.
* tests/browser_launch.launch: Playwright's own Chromium; when that build is not installed ("Executable doesn't
  exist"), the newest installed headless shell by build number, never by the name's sort; any other failure, an
  explicit executable_path that fails, or no shell installed is raised as it was -- never a skip. With no
  PLAYWRIGHT_BROWSERS_PATH, a shell under the account's real home (a sweep's HOME is a throwaway one) or under $HOME
  is found (SYRD-986).
"""

from __future__ import annotations

import io
import json
import re
import os
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
#: Main's commit this ticket is cut from: the before-run's tree.
BEFORE = "cb6c0f73a37efce093ae95e535ac16ddf94d7ae3"
#: Main's commit SYRD-986 is cut from: the before-run of the in-memory board's status answers.
BEFORE_986 = "f37a294f64bbe0abae63fb9245cfdec34f44d3bd"
CHECKS = 0
#: The suites that launch Chromium through tests/browser_launch: SYRD-983's three and SYRD-986's 25, which a sweep on
#: a host whose Playwright and installed headless shell disagree failed at launch ("Executable doesn't exist").
THROUGH_LAUNCHER = (
    "active_work_highlight_order_browser_test",
    "attachment_crop_browser_test",
    "attachment_lightbox_browser_test",
    "audit_signoff_comment_frontend_test",
    "blocked_by_frontend_browser_test",
    "board_card_assignee_browser_test",
    "board_column_containment_browser_test",
    "board_grid_visible_columns_test",
    "board_live_sync_browser_test",
    "board_stage_strip_browser_test",
    "cancel_ticket_frontend_action_test",
    "detail_draft_saved_fields_browser_test",
    "detail_update_error_feedback_test",
    "director_edit_browser_test",
    "file_attach_frontend_browser_test",
    "linked_ticket_grouping_test",
    "manual_control_toggle_browser_test",
    "mobile_collapsible_sections_test",
    "open_descendants_visible_browser_test",
    "project_completion_test",
    "publication_request_browser_test",
    "release_draft_button_browser_test",
    "resolved_blockers_hidden_frontend_test",
    "router_role_browser_test",
    "state_transition_error_feedback_test",
    "ticket_board_state_gate_visibility_test",
    "ticket_board_ui_audit_test",
    "ticket_link_browser_test",
)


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


def statuses(root: Path) -> dict:
    """In a child on `root`'s own modules: what the in-memory board answers the page's polled status routes, and a
    write sent to its database, each as the answer or the exception's type and message."""
    code = """
import json, sys, tempfile
from pathlib import Path
sys.path[:0] = [sys.argv[1], sys.argv[1] + "/tests"]
from ticket_board_ui_harness import InMemoryTicketBoardApp
from scripts.ticket_board import director_capacity, plan_view, project_completion, work_pause_ops
tmp = Path(tempfile.mkdtemp(prefix="syrd986-board."))
app = InMemoryTicketBoardApp([], frame_dir=tmp / "frames", asset_dir=tmp / "assets")
def answer(call):
    try:
        return call()
    except Exception as exc:
        return f"{type(exc).__name__}: {exc}"
def write():
    with app._pg_connect() as conn:
        return conn.execute("SELECT ticket_board.set_project_completed(true, 'done')").fetchone()
print(json.dumps({"project completion": answer(lambda: project_completion.status(app)),
                  "work pause": answer(lambda: work_pause_ops.status(app)), "plan": answer(lambda: plan_view.status(app)),
                  "director capacity": answer(lambda: director_capacity.status(app)), "a write": answer(write)}))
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
    seen.update(homes(browser_launch))
    return seen


def homes(browser_launch) -> dict:
    """No PLAYWRIGHT_BROWSERS_PATH: a shell under the account's real home (pwd's, which a sweep's throwaway HOME is
    not), or under $HOME, is found and launched (SYRD-986)."""
    import types

    seen: dict = {}
    with tempfile.TemporaryDirectory(prefix="syrd986-homes.") as tmp:
        home, real = Path(tmp) / "home", Path(tmp) / "real"
        saved = {key: os.environ.get(key) for key in ("HOME", "PLAYWRIGHT_BROWSERS_PATH")}
        real_pwd = browser_launch.pwd
        browser_launch.pwd = types.SimpleNamespace(getpwuid=lambda uid: types.SimpleNamespace(pw_dir=str(real)))
        os.environ.pop("PLAYWRIGHT_BROWSERS_PATH", None)
        os.environ["HOME"] = str(home)
        try:
            for case, where, build in (("real home only", real, "4321"), ("HOME only", home, "4322")):
                shell = (where / ".cache/ms-playwright" / f"chromium_headless_shell-{build}"
                         / "chrome-headless-shell-linux64/chrome-headless-shell")
                shell.parent.mkdir(parents=True)
                shell.write_text("")
                chromium = FakeChromium(own=False)
                try:
                    answer = browser_launch.launch(FakePlaywright(chromium))
                except Exception as exc:  # noqa: BLE001 - the answer under test
                    answer = f"{type(exc).__name__}: {exc}"
                seen[case] = (str(shell), browser_launch.installed_shells(), answer)
                shell.unlink()
        finally:
            browser_launch.pwd = real_pwd
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
    return seen


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="syrd983-before.") as tmp:
        before = drift(tree_at(BEFORE, Path(tmp) / "before"))
    check(before == ["create_ticket: test_tier"],
          f"main: the in-memory board's create_ticket lacks the server's test_tier, and nothing else drifts: {before}")
    after = drift(ROOT)
    check(after == [], f"the in-memory board takes every keyword the real board's same method takes: {after}")

    with tempfile.TemporaryDirectory(prefix="syrd986-before.") as tmp:
        before = statuses(tree_at(BEFORE_986, Path(tmp) / "before"))
    lacking = "AttributeError: 'InMemoryTicketBoardApp' object has no attribute '_pg_connect'"
    check(before["project completion"] == before["work pause"] == before["plan"] == lacking,
          f"main: each status the page polls fails on the in-memory board, once per poll: {before}")
    after = statuses(ROOT)
    check(after["project completion"] == {"available": False} and after["plan"] == {"plan": None}
          and after["work pause"] == {"paused": False, "pause": None, "recent": []}
          and after["director capacity"] == {"alert": None, "open": None},
          f"the in-memory board answers each as a board older than it would: {after}")
    check(str(after["a write"]).startswith("RuntimeError: the in-memory board has no Postgres to run: SELECT "
                                           "ticket_board.set_project_completed"),
          f"and refuses anything else sent to its database, saying so: {after['a write']}")

    direct = {name: [n for n, line in enumerate((ROOT / "tests" / f"{name}.py").read_text().splitlines(), 1)
                     if "chromium.launch(" in line] for name in THROUGH_LAUNCHER}
    imported = {name for name in THROUGH_LAUNCHER if re.search(
        r"^\s*(from (tests\.)?browser_launch import launch\b|import browser_launch\b)",
        (ROOT / "tests" / f"{name}.py").read_text(), re.M)}
    check(not any(direct.values()) and imported == set(THROUGH_LAUNCHER),
          f"each of the {len(THROUGH_LAUNCHER)} launches only through tests/browser_launch: direct "
          f"{ {k: v for k, v in direct.items() if v} }, not importing it {sorted(set(THROUGH_LAUNCHER) - imported)}")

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
    for case in ("real home only", "HOME only"):
        shell, installed, answer = seen[case]
        check(installed == [Path(shell)] and answer == ("browser", {"headless": True, "executable_path": shell}),
              f"no PLAYWRIGHT_BROWSERS_PATH, {case}: that shell is found and launched: {seen[case]}")
    print(f"browser_suite_seams_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
