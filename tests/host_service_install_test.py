#!/usr/bin/env python3
"""SYRD-1166: installing either host service decides by what systemd says of its unit, not by whether the file is there,
and its last line says what is true afterwards."""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for entry in (str(ROOT), str(ROOT / "tests")):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from one_unit_systemd import Systemd  # noqa: E402
from scripts import shared_allowances, user_notify_setup as setup  # noqa: E402

CHECKS = 0
ENABLE, RESTART, RELOAD = ["enable", "--now"], ["try-restart"], ["daemon-reload"]


def check(cond: object, detail: object = "") -> None:
    global CHECKS
    assert cond, detail
    CHECKS += 1


class Host:
    """One of the two services on a host of its own."""

    def __init__(self, folder: Path, module: object) -> None:
        folder.mkdir()
        self.module = module
        self.paths = setup.Paths(config_dir=folder / "etc", state_dir=folder / "var", registry_dir=folder / "projects",
                                 unit_dir=folder / "units")
        self.unit = module.UNIT
        self.path = self.paths.unit_dir / self.unit
        self.systemd = Systemd(self.path)
        self.said: list[str] = []

    def install(self, *, apply: bool = True) -> int:
        self.systemd.calls.clear()
        self.said.clear()
        if self.module is setup:
            return setup.install(self.paths, apply=apply, runner=self.systemd, out=self.said.append, euid=lambda: 0)
        with mock.patch.object(shared_allowances.os, "geteuid", lambda: 0):
            return shared_allowances.install(self.paths, apply=apply, runner=self.systemd, out=self.said.append)

    @property
    def last(self) -> str:
        return self.said[-1].split("; its configuration was left")[0]


def failed_first_install(host: Host) -> None:
    host.systemd.fails = {"enable"}
    check(host.install() == 1, host.said)
    check(host.systemd.changes == [RELOAD, ENABLE, ["disable", "--now"], RELOAD] and not host.path.exists(), (host.systemd.calls, host.path.exists()))
    check(any("enable did not work" in line for line in host.said), host.said)
    check(f"{host.unit} is not installed" in host.last and "install --apply again" in host.last, host.said)
    host.systemd.fails = set()
    check(host.install() == 0 and host.systemd.changes == [RELOAD, ENABLE] and host.path.exists(), host.systemd.calls)
    check(host.last.endswith(f"installed {host.unit}; it is enabled and active") and "reinstalled" not in host.last, host.said)


def failed_first_reload(host: Host) -> None:
    host.systemd.fails = {"daemon-reload"}
    check(host.install() == 1 and not host.path.exists() and ENABLE not in host.systemd.changes, host.systemd.calls)


def ordinary_second_install(host: Host) -> None:
    check(host.install() == 0, host.said)
    host.path.write_text("the unit of the release before")
    check(host.install() == 0 and host.systemd.changes == [RELOAD, RESTART] and host.systemd.restarts == 1, host.systemd.calls)
    check(host.path.read_text().startswith("[Unit]"), "the new release's unit is written")
    check(host.last.endswith(f"reinstalled {host.unit}; it is enabled and active"), host.said)


def left_off(host: Host) -> None:
    """Disabled, stopped or both: the upgrade writes the unit and starts nothing."""
    check(host.install() == 0, host.said)
    for enabled, command in (("disabled", "enable --now"), ("enabled", "start"), ("enabled-runtime", "start")):
        host.systemd.enabled, host.systemd.active = enabled, "inactive"
        check(host.install() == 0 and host.systemd.changes == [RELOAD, RESTART] and host.systemd.restarts == 0, host.systemd.calls)
        check((host.systemd.enabled, host.systemd.active) == (enabled, "inactive"), "it stays as it was")
        check(host.last.endswith(f"reinstalled {host.unit}; it is {enabled} and inactive, and was not started. "
                                 f"To start it: sudo systemctl {command} {host.unit}"), host.said)
    host.systemd.enabled, host.systemd.active = "disabled", "active"
    check(host.install() == 0 and host.systemd.restarts == 1, "disabled but running: it keeps running, on the new release")
    check(host.last.endswith(f"reinstalled {host.unit}; it is disabled and active"), host.said)


def masked(host: Host) -> None:
    host.paths.unit_dir.mkdir()
    host.path.symlink_to("/dev/null")
    for enabled in ("masked", "masked-runtime"):
        host.systemd.enabled = enabled
        check(host.install(apply=False) == 0 and "is masked" in host.said[0] and host.systemd.changes == [], host.said)
        check(host.install() == 0 and host.systemd.changes == [] and str(host.path.readlink()) == "/dev/null", "the mask stays")
        check(host.last.endswith(f"{host.unit} is masked: nothing was written or started"), host.said)


def started_but_down(host: Host) -> None:
    host.systemd.after_start = "failed"
    check(host.install() == 1 and host.path.exists(), host.said)
    check(host.last.endswith(f"installed {host.unit}; it is enabled and failed"), host.said)


def failed_reinstall(host: Host) -> None:
    check(host.install() == 0, host.said)
    host.systemd.fails = {"try-restart"}
    check(host.install() == 1 and host.path.exists() and host.systemd.changes == [RELOAD, RESTART], "an installed one is not taken back")
    check(host.last.endswith(f"{host.unit} is enabled and active"), host.said)


def older_systemd(host: Host) -> None:
    """One that answers nothing for a unit it does not know."""
    known = host.systemd.__call__

    def quiet(argv, **kwargs):
        done = known(argv, **kwargs)
        if done.stdout == "not-found\n":
            done.stdout = ""
        return done

    host.systemd, inner = mock.Mock(side_effect=quiet, calls=host.systemd.calls), host.systemd
    check(host.install() == 0 and inner.changes == [RELOAD, ENABLE], inner.calls)


def preview(host: Host) -> None:
    check(host.install(apply=False) == 0 and "enable --now" in host.said[0] and host.systemd.changes == [] and not host.path.exists(), host.said)
    check(host.install() == 0, host.said)
    host.systemd.active = "inactive"
    check(host.install(apply=False) == 0 and "try-restart" in host.said[0] and host.systemd.changes == [], host.said)


def main() -> int:
    cases = (failed_first_install, failed_first_reload, ordinary_second_install, left_off, masked, started_but_down,
             failed_reinstall, older_systemd, preview)
    with tempfile.TemporaryDirectory(prefix="syrd1166-") as raw:
        for module in (setup, shared_allowances):
            for case in cases:
                case(Host(Path(raw) / f"{module.__name__.rsplit('.', 1)[-1]}-{case.__name__}", module))
    print(f"host_service_install_test: ok ({CHECKS} checks)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
