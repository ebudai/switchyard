"""A systemd that knows one unit, as the host services' installs ask it (SYRD-1166): `is-enabled`, `is-active`,
`daemon-reload`, `enable --now`, `try-restart` and `disable --now`."""

from __future__ import annotations

import subprocess
from pathlib import Path


class Systemd:
    def __init__(self, unit_path: Path) -> None:
        self.unit_path = unit_path
        self.enabled, self.active = "disabled", "inactive"  # of a unit it knows
        self.fails: set[str] = set()  # the verbs that fail
        self.after_start = "active"
        self.calls: list[list[str]] = []
        self.restarts = 0

    @property
    def changes(self) -> list[list[str]]:
        """The calls that are not questions."""
        return [argv[1:-1] if len(argv) > 2 else argv[1:] for argv in self.calls if not argv[1].startswith("is-")]

    def __call__(self, argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess:
        assert argv[0] == "systemctl", argv
        self.calls.append(argv)
        verb, said = argv[1], ""
        known = self.unit_path.exists() or self.enabled.startswith("masked")
        if verb == "is-enabled":
            said = self.enabled if known else "not-found"
        elif verb == "is-active":
            said = self.active if known else "inactive"
        elif verb in self.fails:
            return subprocess.CompletedProcess(argv, 1, "", f"{verb} did not work")
        elif verb == "enable":
            assert known and argv[2] == "--now", argv
            self.enabled, self.active = "enabled", self.after_start
        elif verb == "try-restart":
            if self.active == "active":
                self.restarts += 1
        elif verb == "disable":
            self.enabled, self.active = "disabled", "inactive"
        else:
            assert verb == "daemon-reload", argv
        return subprocess.CompletedProcess(argv, 0, said + "\n" if said else "", "")
