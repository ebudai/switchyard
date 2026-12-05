"""Chromium for a browser suite: Playwright's own build, or the headless shell this host has installed (SYRD-983).

Playwright asks for the one headless-shell build it was released with. When the host's Playwright moves ahead of the
browsers installed for it (on this host 1.65.3 asks for build 1255 and 1248 is installed), every suite that launches
"Playwright's own" dies with "Executable doesn't exist" -- on main as on any candidate -- and checks nothing. This
falls back to the newest headless shell installed, under PLAYWRIGHT_BROWSERS_PATH or either home's cache (a sweep's
HOME is a throwaway one with no browsers). Any other launch failure is raised as it was; it is never a skip.
"""

from __future__ import annotations

import os
import pwd
from pathlib import Path
from typing import Any

SHELL = "chromium_headless_shell-*/chrome-headless-shell-linux64/chrome-headless-shell"


def installed_shells() -> list[Path]:
    """Every installed headless shell, oldest build first."""
    roots = [Path(os.environ["PLAYWRIGHT_BROWSERS_PATH"])] if os.environ.get("PLAYWRIGHT_BROWSERS_PATH") else []
    roots += [Path.home() / ".cache/ms-playwright", Path(pwd.getpwuid(os.getuid()).pw_dir) / ".cache/ms-playwright"]
    return sorted({shell for root in roots for shell in root.glob(SHELL)},
                  key=lambda shell: int(shell.parents[1].name.rsplit("-", 1)[1]))


def launch(playwright: Any, **options: Any) -> Any:
    """`playwright.chromium.launch(headless=True, **options)`, or the same on the newest installed headless shell."""
    options = {"headless": True, **options}
    try:
        return playwright.chromium.launch(**options)
    except Exception as exc:
        if "Executable doesn't exist" not in str(exc) or "executable_path" in options:
            raise
        shells = installed_shells()
        if not shells:
            raise
        return playwright.chromium.launch(**options, executable_path=str(shells[-1]))
