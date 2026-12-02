#!/usr/bin/env python3
"""SYRD-945: Claude Code roles default to prompt suggestions off and spinner tips off, only where the owner has not set
them.

The User (2026-11-29): "claude code should default to show prompt off in its /config", "and show tips off as well".
Claude Code 2.1.332 reads `promptSuggestionEnabled` (its /config "Prompt suggestions") and `spinnerTipsEnabled`
("Whether to show tips in the spinner"), each on unless it is `false`. The pane-hook installer -- the program
provisioning runs and upgrade-tenant-release's per-account refresh runs again -- writes them into the owner's
~/.claude/settings.json: absent, `false`; an explicit value, kept. Driven here through the real installer, as a process.
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INSTALLER = ROOT / "scripts" / "ticket-board-install-pane-hooks"
KEYS = ("promptSuggestionEnabled", "spinnerTipsEnabled")
CHECKS = 0


def check(condition: object, detail: str) -> None:
    global CHECKS
    CHECKS += 1
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")


def install(home: Path) -> str:
    done = subprocess.run([sys.executable, str(INSTALLER), "install", "--home", str(home),
                           "--bin-path", str(home / ".local" / "bin" / "ticket-board-pane-idle-hook"),
                           "--hook-source", str(ROOT / "scripts" / "ticket-board-pane-idle-hook")],
                          capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    return (home / ".claude" / "settings.json").read_text(encoding="utf-8")


def seeded(home: Path, settings: dict) -> Path:
    path = home / ".claude" / "settings.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(settings, indent=4) + "\n", encoding="utf-8")
    return path


OWNER = {"theme": "dark", "model": "opus", "env": {"FOO": "1"}, "permissions": {"allow": ["Bash(ls:*)"]},
         "statusLine": {"type": "command", "command": "x"}, "zzz": [3, 2, 1]}


def test_a_fresh_owner_gets_both_off() -> None:
    with tempfile.TemporaryDirectory(prefix="s945.") as raw:
        settings = json.loads(install(Path(raw)))
    check(all(settings.get(key) is False for key in KEYS), f"a fresh owner's settings: both off: "
                                                          f"{ {key: settings.get(key) for key in KEYS} }")


def test_an_existing_file_gets_them_and_keeps_everything_else() -> None:
    with tempfile.TemporaryDirectory(prefix="s945.") as raw:
        home = Path(raw)
        seeded(home, OWNER)
        text = install(home)
        settings = json.loads(text)
        check(all(settings.get(key) is False for key in KEYS), f"an existing file without them gets both off: {text}")
        check(all(settings[key] == value for key, value in OWNER.items()),
              f"every key the owner had is there with its value: {settings}")
        check(set(settings) == set(OWNER) | set(KEYS) | {"hooks"},
              f"nothing dropped, and nothing added besides the hooks and the two defaults: {sorted(settings)}")
        check(text == json.dumps(settings, indent=2, sort_keys=True) + "\n",
              "written as the installer always writes it: sorted, two-space JSON; the defaults move nothing else")
        # The same file with the two keys already off: the installer's output is the same, byte for byte -- the
        # defaults are exactly as if the owner had written them.
        other = home / "other"
        seeded(other, {**OWNER, **{key: False for key in KEYS}})
        check(install(other).replace(str(other), str(home)) == text,
              "a default is written exactly as the same value set by hand (the hooks' own paths aside)")
        check(install(home) == text, "and a second run changes nothing")


def test_an_explicit_value_is_kept() -> None:
    for value in (True, False):
        for key in KEYS:
            with tempfile.TemporaryDirectory(prefix="s945.") as raw:
                home = Path(raw)
                seeded(home, {**OWNER, key: value})
                settings = json.loads(install(home))
                other = next(k for k in KEYS if k != key)
                check(settings[key] is value and settings[other] is False,
                      f"{key} set to {value} by the owner is kept; the other is defaulted: "
                      f"{ {k: settings.get(k) for k in KEYS} }")


def test_an_upgraded_owner_whose_hooks_are_already_there() -> None:
    """What upgrade-tenant-release's refresh meets: an account an earlier release installed hooks into, its settings
    with no such keys. The refresh is this program again, so the defaults arrive with it."""
    with tempfile.TemporaryDirectory(prefix="s945.") as raw:
        home = Path(raw)
        earlier = json.loads(install(home))
        for key in KEYS:
            earlier.pop(key)
        earlier["theme"] = "light"
        (home / ".claude" / "settings.json").write_text(json.dumps(earlier, indent=2, sort_keys=True) + "\n",
                                                         encoding="utf-8")
        settings = json.loads(install(home))
        check(all(settings.get(key) is False for key in KEYS) and settings["theme"] == "light"
              and settings["hooks"] == earlier["hooks"],
              f"the refresh adds both defaults to an existing account, its hooks and choices as they were: "
              f"{ {k: settings.get(k) for k in (*KEYS, 'theme')} }")


def main() -> int:
    for test in (test_a_fresh_owner_gets_both_off, test_an_existing_file_gets_them_and_keeps_everything_else,
                 test_an_explicit_value_is_kept, test_an_upgraded_owner_whose_hooks_are_already_there):
        test()
    print(f"claude_quiet_defaults_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
