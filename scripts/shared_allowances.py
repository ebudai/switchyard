#!/usr/bin/env python3
"""The host's service that shares the API credits and OpenRouter's free requests between projects (SYRD-1104).

`switchyard-shared-allowances.service` runs this as root. It asks each registered board what its tickets need and used,
decides on root's own record (`shared_allowances_store`), and posts the answers back, over the connections the phone
bridge has (`user_notify_transport`): the board's own socket for a project on the host, the VM supervisor's root lane for
one in a VM. Each side knows the other from the kernel. No project can call it, so it opens nothing.

Why root: the record says what every project may use, and the configuration how much there is. A project that could write
the first could take another's share; one that could write the second could raise the amount. A board can only say what
its own tickets need and used, and hears of the others their names and amounts.

The configuration is /etc/switchyard/shared-allowances/config.json, read on every pass. A record or a configuration that
cannot be read is told to every board, whose tickets then start without asking.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Mapping

if __name__ == "__main__" and not __package__:
    # Run as a program, so every module is imported, once, from this exact release (as user_notify does).
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

sys.dont_write_bytecode = True

from scripts import shared_allowances_store as store  # noqa: E402
from scripts import user_notify_setup as setup  # noqa: E402
from scripts import user_notify_transport as transport  # noqa: E402
from scripts.ticket_board import privileged_operations  # noqa: E402,F401 -- board_identity's trusted-release check

ME = "switchyard-shared-allowances"
UNIT = f"{ME}.service"
#: As a person types it: nothing puts the command on a PATH.
TYPED = f"sudo /opt/switchyard/current/scripts/{ME}"
SCHEMA = "switchyard.shared-allowances.v1"
INSTALLED_SCRIPT = "/opt/switchyard/current/scripts/shared_allowances.py"
BOARD_PATH = "/api/shared-allowance"
ANSWER_LIMIT = 256 << 10
#: A board whose roles can use a shared allowance is asked this often; any other one often enough to answer a first ask inside ANSWER_SECONDS.
BUSY_SECONDS, QUIET_SECONDS = 3.0, 15.0
#: A board that did not answer, or predates this service, is left this long. One that hangs holds up every other one while it is
#: waited for (board_identity.TIMEOUT_SECONDS), so it is asked seldom.
RETRY_SECONDS = 60.0
ACCOUNT = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
PATHS = setup.Paths(config_dir=Path("/etc/switchyard/shared-allowances"), state_dir=Path("/var/lib/switchyard/shared-allowances"))


class Refused(RuntimeError):
    pass


def record_path(paths: setup.Paths) -> Path:
    return paths.state_dir / "record.sqlite3"


# -- the User's configuration ------------------------------------------------------------------------------------


def validate(values: Any) -> dict[str, Any]:
    """`{schema, credits: {account: {amount, reset_day, left, left_at}}, projects: {slug: {off, accounts}}}`, checked."""
    if not isinstance(values, dict) or set(values) - {"schema", "credits", "projects"} or values.get("schema") != SCHEMA:
        raise Refused(f"the configuration is not {SCHEMA}")
    amounts, projects = values.get("credits", {}), values.get("projects", {})
    if not isinstance(amounts, dict) or not isinstance(projects, dict):
        raise Refused("credits and projects must be objects")
    for name, one in amounts.items():
        number = lambda value: isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= 1e6  # noqa: E731
        if (not ACCOUNT.fullmatch(name) or not isinstance(one, dict) or set(one) - {"amount", "reset_day", "left", "left_at"}
                or not number(one.get("amount")) or type(one.get("reset_day")) is not int or not 1 <= one["reset_day"] <= 31
                or ("left" in one) != ("left_at" in one) or "left" in one and (not number(one["left"]) or not isinstance(one["left_at"], (int, float)))):
            raise Refused(f"credits of account {name!r}: an amount in dollars and a reset day from 1 to 31 are needed")
    for slug, one in projects.items():
        accounts = one.get("accounts", {}) if isinstance(one, dict) else None
        if (not setup.PROJECT.fullmatch(slug) or not isinstance(accounts, dict) or set(one) - {"off", "accounts"} or type(one.get("off", False)) is not bool
                or any(name not in store.ALLOWANCES or not ACCOUNT.fullmatch(str(account)) for name, account in accounts.items())):
            raise Refused(f"project {slug!r}: only `off` and the account of each allowance can be set")
    return {"schema": SCHEMA, "credits": amounts, "projects": projects}


def load_config(paths: setup.Paths) -> dict[str, Any]:
    data = setup._read_root_file(paths.config, owner_uid=paths.owner_uid, private=False)
    if data is None:
        return {"schema": SCHEMA, "credits": {}, "projects": {}}
    try:
        return validate(json.loads(data.decode("utf-8")))
    except ValueError as exc:
        raise Refused(f"{paths.config} is not JSON ({exc})") from None


# -- the service --------------------------------------------------------------------------------------------------


def log_line(**fields: Any) -> None:
    print(json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **fields}, sort_keys=True), flush=True)


class Service:
    def __init__(self, paths: setup.Paths, *, reader: Callable[[str], Any] | None = None, poster: Callable[[str, dict[str, Any]], Any] | None = None,
                 clock: Callable[[], float] = time.time, log: Callable[..., None] = log_line) -> None:
        self.paths, self.clock, self.log = paths, clock, log
        self.reader = reader or (lambda project: transport.board_read(project, BOARD_PATH, paths, limit=ANSWER_LIMIT))
        self.poster = poster or (lambda project, body: transport.board_post(project, BOARD_PATH, body, paths, limit=ANSWER_LIMIT))
        self.ledger: store.Ledger | None = None
        self.due: dict[str, float] = {}
        self.failing: dict[str, str] = {}
        self.problem = ""

    def _settle(self, reports: Mapping[str, Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
        """The answers; every board hears it when the record or the configuration cannot be used."""
        try:
            config = load_config(self.paths)
            if self.ledger is None or not self.ledger.path.exists():
                self.paths.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                self.ledger = store.Ledger(record_path(self.paths))
            answers = self.ledger.settle(reports, config, now=self.clock())
            problem = ""
        except (Refused, setup.SetupError, store.RecordError, OSError) as exc:
            if self.ledger is not None:
                self.ledger.close()
            self.ledger, problem = None, " ".join(str(exc).split())[:300]
            answers = {project: {"answer": {"problem": problem}, "asks": {}} for project in reports}
        if problem != self.problem:
            self.log(event="record_unusable" if problem else "record_usable", detail=problem)
        self.problem = problem
        return answers

    def pass_once(self, *, everyone: bool = False) -> dict[str, str]:
        """Ask every board that is due, decide once for all of them, and answer."""
        now, reports, found = self.clock(), {}, {}
        projects = setup.registered(self.paths)
        self.due = {project: at for project, at in self.due.items() if project in projects}
        for project in projects:
            if not everyone and self.due.get(project, 0.0) > now:
                continue
            self.due[project] = now + RETRY_SECONDS  # stands unless the board answers and takes its answer
            try:
                said = store.clean_report(self.reader(project), now=self.clock())
            except Exception as exc:  # noqa: BLE001 - one board's failure is its own
                self._failed(project, exc)
                found[project] = "failed"
                continue
            found[project] = "predates" if said is None else "ok"
            if said is not None:
                reports[project] = said
        if not reports:
            return found
        answers = self._settle(reports)
        for project, said in reports.items():
            try:
                self.poster(project, answers[project])
                self.failing.pop(project, None)
            except Exception as exc:  # noqa: BLE001 - it is asked again, and gets the same answer
                self._failed(project, exc)
                found[project] = "failed"
                continue
            self.due[project] = now + (BUSY_SECONDS if said["uses"] or said["read_age"] is None else QUIET_SECONDS)
        return found

    def _failed(self, project: str, exc: Exception) -> None:
        why = " ".join(str(exc).split())[:300]
        if self.failing.get(project) != why:
            self.log(event="board_failed", project=project, detail=why)
        self.failing[project] = why


def serve(service: Service) -> int:
    stopping: list[int] = []
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda number, _frame: stopping.append(number))
    service.log(event="started", pid=os.getpid())
    while not stopping:
        try:
            service.pass_once()
        except Exception as exc:  # noqa: BLE001 - a pass that fails is logged, and the next one runs
            service.log(event="pass_failed", detail=" ".join(str(exc).split())[:300])
        time.sleep(1.0)
    service.log(event="stopped")
    return 0


# -- the command line --------------------------------------------------------------------------------------------


def render_unit(script: str = INSTALLED_SCRIPT) -> str:
    return f"""[Unit]
Description=Switchyard shared allowances (API credits and free requests, for every project on this host)
Documentation=file:///opt/switchyard/current/docs/shared-allowances.md

[Service]
Type=simple
ExecStart=/usr/bin/python3 -I -B {script} serve
Restart=always
RestartSec=10s
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
StateDirectory=switchyard/shared-allowances
StateDirectoryMode=0700
UMask=0077
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
"""


def install(paths: setup.Paths, *, apply: bool, out: Callable[[str], None],
            runner: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> int:
    """Write the unit; start it the first time, restart it after an upgrade if it runs."""
    unit = paths.unit_dir / UNIT
    first = not unit.exists()
    if not apply:
        out(f"{ME}: install (preview; nothing was changed)\n  write {unit}\n  systemctl daemon-reload\n"
            f"  systemctl {'enable --now' if first else 'try-restart'} {UNIT}\nRun it again with --apply to do this.")
        return 0
    _root()
    setup.write_root_file(unit, render_unit(), 0o644)
    for argv in (["systemctl", "daemon-reload"], ["systemctl", "enable", "--now", UNIT] if first else ["systemctl", "try-restart", UNIT]):
        done = runner(argv, capture_output=True, text=True, stdin=subprocess.DEVNULL)
        if done.returncode != 0:
            out(f"{ME}: {shlex.join(argv)} failed: {' '.join(done.stderr.split())[:300]}")
            return 1
    out(f"{ME}: {'installed and started' if first else 'reinstalled'} {UNIT}")
    return 0


def _root() -> None:
    if os.geteuid() != 0:
        raise Refused("this runs as root: use sudo")


def _save(paths: setup.Paths, values: dict[str, Any], *, apply: bool, out: Callable[[str], None]) -> int:
    values = validate(values)
    out(json.dumps(values, indent=2, sort_keys=True))
    if not apply:
        out(f"{ME}: preview; nothing was changed. Run it again with --apply to write {paths.config}.")
        return 0
    _root()
    setup.write_root_file(paths.config, json.dumps(values, indent=2, sort_keys=True) + "\n", 0o644)
    out(f"{ME}: written; the service uses it from its next pass")
    return 0


def set_credits(paths: setup.Paths, args: argparse.Namespace, out: Callable[[str], None], now: float) -> int:
    values = load_config(paths)
    one = {"amount": args.amount, "reset_day": args.reset_day}
    if args.left is not None:
        one.update(left=args.left, left_at=now)
    return _save(paths, {**values, "credits": {**values["credits"], args.account: one}}, apply=args.apply, out=out)


def set_project(paths: setup.Paths, args: argparse.Namespace, out: Callable[[str], None]) -> int:
    values = load_config(paths)
    one = dict(values["projects"].get(args.project) or {})
    if args.take_part is not None:
        one["off"] = args.take_part == "no"
    for setting in args.account or []:
        allowance, _, account = setting.partition("=")
        if allowance not in store.ALLOWANCES or not ACCOUNT.fullmatch(account):
            raise Refused(f"--account takes ALLOWANCE=NAME, with one of {', '.join(store.ALLOWANCES)}, not {setting!r}")
        one["accounts"] = {**one.get("accounts", {}), allowance: account}
    if not one:
        raise Refused("say --take-part yes or no, or --account")
    return _save(paths, {**values, "projects": {**values["projects"], args.project: one}}, apply=args.apply, out=out)


def status(paths: setup.Paths, out: Callable[[str], None], now: float) -> int:
    _root()
    config = load_config(paths)
    if not record_path(paths).exists():
        out(f"{ME}: no record yet: the service has not run here. Start it with `{TYPED} install --apply`.")
        return 0
    ledger = store.Ledger(record_path(paths))
    try:
        seen = ledger._said()
        newest = max((one["seen"] for one in seen.values()), default=None)
        out("SHARED ALLOWANCES" + ("" if newest is None else f" (last heard from a board {max(now - newest, 0):.0f} s ago)"))
        for line in store.lines(ledger.summary(config, now)) or ["  no project uses a shared allowance"]:
            out(line)
        for line in ledger.spenders(config, now):
            out(line)
        if not config["credits"] and any(store.CREDITS in one["uses"] for one in seen.values()):
            out(f"  The monthly amount of the API credits is not set: `{TYPED} set-credits --amount DOLLARS --reset-day DAY --apply`.")
        for project in sorted(name for name in config["projects"] if store.left_out(config, name)):
            out(f"  {project} is left out: its tickets start without asking")
    finally:
        ledger.close()
    return 0


def new_record(paths: setup.Paths, out: Callable[[str], None], now: float, *, apply: bool) -> int:
    path = record_path(paths)
    aside = path.with_name(f"{path.name}.{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime(now))}")
    if not apply:
        out(f"{ME}: preview; nothing was changed. With --apply {path} is moved to {aside.name}, and the service begins a new one: "
            "every board names its running tickets and their use again.")
        return 0
    _root()
    os.replace(path, aside)
    for extra in ("-journal", "-wal", "-shm"):
        if (left := path.with_name(path.name + extra)).exists():
            os.replace(left, aside.with_name(aside.name + extra))
    out(f"{ME}: moved to {aside}; the service begins a new record on its next pass")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=ME, description="Share the monthly API credits and OpenRouter's free daily requests between "
                                                          "the projects on this host. A command that changes something previews it without --apply.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status", help="what is left of each allowance, what is reserved, and by which project")
    credits_ = commands.add_parser("set-credits", help="how many dollars of API credits a month brings, and on which day")
    credits_.add_argument("--amount", type=float, required=True, help="dollars a month")
    credits_.add_argument("--reset-day", dest="reset_day", type=int, required=True, help="the day of the month new credits come, 1 to 31 (UTC)")
    credits_.add_argument("--left", type=float, help="dollars left now, as the provider's own page shows them; use before this moment is not counted")
    credits_.add_argument("--account", default="default", help="a name of your own for the account, when projects use different ones")
    project = commands.add_parser("project", help="leave a project out, or say it uses another account")
    project.add_argument("project")
    project.add_argument("--take-part", dest="take_part", choices=("yes", "no"))
    project.add_argument("--account", action="append", metavar="ALLOWANCE=NAME", help=f"allowances: {', '.join(store.ALLOWANCES)}")
    record = commands.add_parser("new-record", help="set a damaged record aside and begin a new one")
    unit = commands.add_parser("install", help="write and start the service; again after an upgrade")
    for one in (credits_, project, record, unit):
        one.add_argument("--apply", action="store_true")
    commands.add_parser("render-unit", help="print the service unit")
    commands.add_parser("pass", help="ask every board once")
    commands.add_parser("serve", help="run the service (its unit does this)")
    return parser


def main(argv: list[str] | None = None, *, paths: setup.Paths = PATHS, out: Callable[[str], None] = print,
         clock: Callable[[], float] = time.time) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "render-unit":
            out(render_unit().rstrip("\n"))
            return 0
        if args.command == "install":
            return install(paths, apply=args.apply, out=out)
        if args.command == "status":
            return status(paths, out, clock())
        if args.command == "set-credits":
            return set_credits(paths, args, out, clock())
        if args.command == "project":
            return set_project(paths, args, out)
        if args.command == "new-record":
            return new_record(paths, out, clock(), apply=args.apply)
        _root()
        service = Service(paths)
        if args.command == "pass":
            out(json.dumps(service.pass_once(everyone=True), sort_keys=True))
            return 0
        return serve(service)
    except (Refused, setup.SetupError, store.RecordError, OSError) as exc:
        out(f"{ME}: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
