"""A project moved into its own VM and back, with its origin served from there (SYRD-1145): `vm_kit.py check-move`.

A kit VM plays the host. In it, the release under test, a tenant with a bare origin on that host, and the project VM
the release's own runner makes for it, all moved by the real `switchyard-project-vm-migrate`:

1. `to-vm`: the project runs in its VM and the VM serves the origin (`switchyard-origin-<slug>.service`);
2. a commit pushed in the VM, which the host's git fetches by the origin's own path;
3. two `to-host` runs that fail once the origin's daemon was stopped: at the board's rows (the host's Postgres is
   down), and at unlocking the host copy (its owner's user manager is masked). After each the VM copy runs, the VM
   serves the origin, and the host copy is archived;
4. `to-host` to the end: the project runs on the host, its origin there holds what the VM pushed and is read there,
   and the VM copy is archived and serves nothing.

Each state is read from both sides by one script (PROBE) and judged by `wrong_in_vm` and `wrong_on_host`, which take
what was read and return what is wrong: no VM is needed to test them (tests/vm_kit_move_test.py).

vm_kit.py hands itself in as `kit`: this module imports nothing of it, as it may be running as `__main__`.
"""

from __future__ import annotations

import base64
import json
import re
import shlex
import subprocess
import time
from pathlib import Path

CURRENT = "/opt/switchyard/current"
RUNNER = f"{CURRENT}/scripts/switchyard-project-vm"
MIGRATE = f"{RUNNER}-migrate"
GUEST_ADMIN = "switchyard-vm"
ORIGIN_PORT = 29418
#: An archived copy's account expired on day 1 (`usermod -L -e 1`). Its lock says nothing: it never had a password.
ARCHIVED = "1"
#: How long a wait or a command may take before it counts as hung, in seconds. The review host is shared: at a load of
#: 130 a `to-vm` that takes four minutes took nineteen. These bound a hang and judge no speed; the VM's lifetime
#: bounds all.
PATIENCE = 600
MOVE_PATIENCE = 3600
#: What the real move says once the daemon is stopped and nothing of the tenant's runs in the VM any more.
PAST_THE_WAIT = "stopped in the VM; the final copy"

#: One side as it is, as JSON, run there as root: argv is slug, owner, origin, origin port, board port. Git reads the
#: origin as the project's owner, by its path twice: with this machine's git configuration, which is what sends the
#: host's git to the VM, and without it, which is the copy on this disk.
PROBE = r'''
import json, subprocess, sys
slug, owner, origin, port, board = sys.argv[1:6]
def sh(*argv):
    try:
        done = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60, cwd="/")
    except subprocess.TimeoutExpired:
        return 124, ""
    return done.returncode, done.stdout.strip()
def tip(url, *settings):
    code, out = sh("runuser", "-u", owner, "--", "env", "GIT_CONFIG_GLOBAL=/dev/null", "GIT_TERMINAL_PROMPT=0",
                   *settings, "git", "ls-remote", url, "refs/heads/main")
    return out.split()[0] if code == 0 and out else ""
unit = f"switchyard-origin-{slug}.service"
code, roles = sh("curl", "-s", "-m", "10", f"http://127.0.0.1:{board}/api/runtime-assignments")
try:
    roles = sorted(json.loads(roles)["assignments"])
except (ValueError, KeyError, TypeError):
    roles = []
print("PROBE " + json.dumps({
    "copy": sh("python3", "-I", "-B", "/opt/switchyard/current/scripts/switchyard-project-vm-migrate", "_state", slug)[1],
    "board_unit": sh("systemctl", "is-active", f"{slug}-ticket-board.service")[1],
    "expires": (sh("getent", "shadow", owner)[1].split(":") + [""] * 8)[7],
    "panes": len(sh("pgrep", "-u", owner, "-f", "^[^ ]*python3 /usr/local/bin/codex")[1].split()),
    "roles": roles,
    "daemon": sh("systemctl", "is-active", unit)[1],
    "daemon_enabled": sh("systemctl", "is-enabled", unit)[1],
    "daemon_run": sh("systemctl", "show", "-p", "InvocationID", "--value", unit)[1],
    "redirected": sh("git", "config", "--system", "--get-regexp", r"^url\..*\.insteadof$")[1],
    "tip_here": tip(origin, "GIT_CONFIG_NOSYSTEM=1"),
    "tip_by_path": tip(origin),
    "tip_served": tip(f"git://127.0.0.1:{port}/{origin.rsplit('/', 1)[-1]}"),
}))
'''


def differs(side: str, seen: dict, wanted: dict) -> list[str]:
    """What `seen` has that is not as `wanted`, one phrase each; a wanted callable judges the value itself."""
    return [f"{side}: {key} is {seen.get(key)!r}" + ("" if callable(want) else f", not {want!r}")
            for key, want in wanted.items()
            if not (want(seen.get(key)) if callable(want) else seen.get(key) == want)]


def has_roles(value: object) -> bool:
    return isinstance(value, list) and {"director", "main"} <= set(value)


def is_running(value: object) -> bool:
    return isinstance(value, int) and value >= 2


def wrong_in_vm(host: dict, guest: dict, tip: str) -> list[str]:
    """What is not as it should be while the project lives in its VM; [] when all is. `tip` is the commit last pushed
    in the VM: the host reads it by the origin's path, which goes to the VM."""
    return [
        *differs("VM", guest, {"copy": "live", "board_unit": "active", "expires": "", "panes": is_running,
                               "daemon": "active", "daemon_enabled": "enabled", "tip_here": tip}),
        *differs("host", host, {"copy": "archived", "board_unit": lambda v: v != "active", "expires": ARCHIVED, "panes": 0,
                                "redirected": bool, "tip_by_path": tip, "tip_served": tip,
                                "tip_here": lambda v: v != tip,  # else the two above would prove nothing
                                "roles": has_roles}),
    ]


def wrong_on_host(host: dict, guest: dict, tip: str) -> list[str]:
    """What is not as it should be once the project is back on the host; [] when all is."""
    return [
        *differs("host", host, {"copy": "live", "board_unit": "active", "expires": "", "panes": is_running,
                                "roles": has_roles, "redirected": "", "tip_here": tip, "tip_by_path": tip,
                                "tip_served": ""}),
        *differs("VM", guest, {"copy": "archived", "board_unit": lambda v: v != "active", "expires": ARCHIVED, "panes": 0,
                               "daemon": lambda v: v != "active", "daemon_enabled": lambda v: v != "enabled",
                               "tip_served": ""}),
    ]


def wrong_failure(said: str, before: dict, after: dict) -> list[str]:
    """Why a `to-host` that was made to fail did not fail as meant; [] when it did: it refused, after the wait for the
    tenant's processes, and the origin's daemon was stopped and started again (a new run of its unit)."""
    problems = []
    if "exit=0" in said.splitlines():
        problems.append("it did not fail")
    if PAST_THE_WAIT not in said:
        problems.append("it failed before its final copy, which is not the failure put in")
    # One that was stopped and not started again keeps its last run's id: that is for `wrong_in_vm` to name.
    if after.get("daemon") == "active" and before.get("daemon_run") == after.get("daemon_run"):
        problems.append("the origin's daemon was never stopped")
    return problems


class Move:
    """One run: the outer kit VM is the host, the project's VM is nested in it."""

    def __init__(self, kit, root: Path, name: str, slug: str, evidence: Path | None) -> None:
        self.kit, self.root, self.name, self.slug, self.evidence = kit, root, name, slug, evidence
        self.owner, self.origin = f"{slug}-agent", f"/data/git/{slug}.git"
        self.port = 0
        self.started = self.last = time.monotonic()

    # --- saying and keeping -----------------------------------------------------------------------------------

    def step(self, text: str) -> None:
        now = time.monotonic()
        self.kit.say(f"{self.name}: {text} [{now - self.last:.0f}s, {now - self.started:.0f}s in all]")
        self.last = now

    def keep(self, name: str, text: str) -> str:
        if self.evidence is not None:
            self.evidence.mkdir(parents=True, exist_ok=True)
            (self.evidence / name).write_text(text)
        return text

    def fail(self, what: str, detail: str = "") -> None:
        raise self.kit.KitError(f"{self.name}: {what}" + (f"\n{detail.strip()[-3000:]}" if detail.strip() else ""))

    # --- the two sides ----------------------------------------------------------------------------------------

    def host(self, script: str, *, timeout: float = PATIENCE, check: bool = True) -> str:
        """A bash script on the kit VM that plays the host; its output, both streams."""
        directory, info = self.kit.live(self.root, self.name)
        try:
            done = self.kit.remote_script(directory, info, f"set -uo pipefail\ncd ~\nexec 2>&1\n{script}\n",
                                          timeout=timeout, check=False, capture=True)
        except subprocess.TimeoutExpired as hung:
            said = hung.stdout or b""
            self.fail(f"on the host, still running after {timeout:.0f}s: {script.strip()[:200]}",
                      said if isinstance(said, str) else said.decode("utf-8", "replace"))
        said = done.stdout + done.stderr
        if check and done.returncode != 0:
            self.fail(f"on the host, exit {done.returncode}: {script.strip()[:200]}", said)
        return said

    def runner(self, words: str) -> str:
        return f"sudo -u {GUEST_ADMIN} {RUNNER} {words}"

    def guest(self, script: str, *, timeout: float = PATIENCE, check: bool = True) -> str:
        """A bash script in the project's VM, as its admin (sudo there)."""
        data = base64.b64encode(f"set -uo pipefail\ncd ~\n{script}\n".encode()).decode()
        inner = f"f=$(mktemp); echo {data} | base64 -d >$f; bash $f </dev/null 2>&1; r=$?; rm -f $f; exit $r"
        return self.host(f"cd /; {self.runner(f'ssh {self.slug} -- bash -c {shlex.quote(inner)}')} </dev/null",
                         timeout=timeout, check=check)

    def on(self, side: str):
        return self.guest if side == "VM" else self.host

    def probe(self, side: str) -> dict:
        code = base64.b64encode(PROBE.encode()).decode()
        said = self.on(side)(f"echo {code} | base64 -d | sudo python3 -I - {self.slug} {self.owner} {self.origin} "
                             f"{ORIGIN_PORT} {self.port}")
        for line in said.splitlines():
            if line.startswith("PROBE "):
                return json.loads(line.removeprefix("PROBE "))
        self.fail(f"the {side} could not be read", said)

    def settle(self, when: str, judge, tip: str, *, wait: float = PATIENCE) -> dict:
        """Both sides read until `judge` finds nothing wrong; what is still wrong after `wait` ends the run."""
        deadline = time.monotonic() + wait
        while True:
            host, guest = self.probe("host"), self.probe("VM")
            wrong = judge(host, guest, tip)
            if not wrong:
                self.keep(f"state-{re.sub(r'[^a-z0-9]+', '-', when.lower())}.json",
                          json.dumps({"host": host, "VM": guest}, indent=1) + "\n")
                return guest
            if time.monotonic() > deadline:
                self.fail(f"{when}: " + "; ".join(wrong))
            time.sleep(3)

    # --- what is done -----------------------------------------------------------------------------------------

    def push(self, side: str, subject: str) -> str:
        """As the project's owner, a commit in its repository pushed to its origin on that side; the commit."""
        said = self.on(side)(
            f"cd / && sudo runuser -u {self.owner} -- env GIT_CONFIG_GLOBAL=/dev/null bash -c "
            + shlex.quote(f"set -e; cd /srv/{self.slug}; git -c user.name=proof -c user.email=proof@example.invalid "
                          f"commit -q --allow-empty -m {shlex.quote(subject)}; "
                          "git push -q origin HEAD:refs/heads/main; echo pushed $(git rev-parse HEAD)"))
        found = re.search(r"^pushed ([0-9a-f]{40})$", said, re.M)
        if not found:
            self.fail(f"nothing was pushed on the {side}", said)
        return found.group(1)

    def landed_late(self, side: str, title: str, *, asked: float, wait: float = PATIENCE) -> str:
        """The id of the ticket asked for at `asked`, whose creation timed out at the client, once its board has it. A
        creation that meets a notice being typed waits 10 s or more for the listener, longer than the client does, and
        then lands (SYRD-1149). So it is looked for and never made again; a board that never has it ends the run."""
        deadline = time.monotonic() + wait
        while True:
            said = self.on(side)(f"curl -sf -m 60 http://127.0.0.1:{self.port}/api/board", check=False)
            try:
                found = [ticket["id"] for ticket in json.loads(said)["tickets"] if ticket["title"] == title]
            except (ValueError, KeyError, TypeError):
                found = []
            if found:
                self.kit.say(f"{self.name}: on the {side}, making {found[0]} passed the client's time limit; it was on the "
                             f"board within {time.monotonic() - asked:.0f}s of being asked for (SYRD-1149)")
                return found[0]
            if time.monotonic() > deadline:
                self.fail(f"on the {side}, making a ticket timed out, and it is not on the board after {wait:.0f}s", said)
            time.sleep(3)

    def write_and_deliver(self, side: str, title: str, role: str, *, wait: float = PATIENCE) -> str:
        """On the side the project runs: the Director, from its live pane, makes a ticket and routes it to `role`,
        which holds none, and that side's listener delivers it into that role's pane. The ticket's id. A title is
        short: the stand-in draws no composer, so a notice that wraps in its pane is never seen whole."""

        def director(*words: str) -> str:
            return self.on(side)(f"sudo python3 -I ~/role_run.py {self.slug} director --timeout 300 -- "
                                 f"{shlex.join(['ticket-board-write', *words])}; echo wrote=$?", check=False)

        asked = time.monotonic()
        said = director("create-ticket", "--title", title, "--body", "Made by check-move.", "--state", "analysis")
        made = re.search(r'"id": "([A-Z0-9]+-[0-9]+)"', said)
        if "TimeoutError: timed out" in said.splitlines():
            ticket = self.landed_late(side, title, asked=asked, wait=wait)
        elif "wrote=0" not in said.splitlines() or not made:
            self.fail(f"on the {side}, the Director could not make a ticket from its pane", said)
        else:
            ticket = made.group(1)
        said = director("route", ticket, "--state", "in_progress", "--assignee", role)
        if "wrote=0" not in said.splitlines():
            self.fail(f"on the {side}, the Director could not route {ticket} to {role} from its pane", said)
        wanted, deadline = f" for {ticket} to {self.slug}-{role}:0.0", time.monotonic() + wait
        while not any(" Delivered queued notification " in line and wanted in line for line in
                      self.on(side)(f"sudo cat {self.kit.listener_log(self.slug)}", check=False).splitlines()):
            if time.monotonic() > deadline:
                self.fail(f"on the {side}, {ticket} did not reach {role}'s pane within {wait:.0f}s")
            time.sleep(3)
        return ticket

    def migrate(self, verb: str, log: str, *, timeout: float = MOVE_PATIENCE) -> str:
        said = self.host(f"sudo {MIGRATE} {verb} {self.slug} </dev/null; echo exit=$?", timeout=timeout)
        return self.keep(log, said)

    def set_up(self, image: Path) -> None:
        """The tenant's origin on the host, and its project VM with the same release."""
        kit, slug = self.kit, self.slug
        directory, info = kit.live(self.root, self.name)
        kit.delivery_probe(directory, info, slug)
        plan = self.host(f"sudo cat /etc/switchyard/provision/{slug}/plan.json")
        self.port = int(json.loads(plan)["port"])
        self.host(f"sudo install -d -m 0755 /data && sudo install -d -m 0755 -o {self.owner} -g {self.owner} /data/git "
                  f"&& cd / && sudo runuser -u {self.owner} -- git init -q --bare {self.origin} "
                  f"&& {{ sudo runuser -u {self.owner} -- git -C /srv/{slug} remote remove origin 2>/dev/null; "
                  f"sudo runuser -u {self.owner} -- git -C /srv/{slug} remote add origin {self.origin}; }}")
        self.push("host", "before the move")
        self.step(f"{slug} runs on the host, port {self.port}, its origin {self.origin}")
        kit.push(directory, info, [image], "/var/tmp/guest.qcow2")
        self.host(f"chmod 0644 /var/tmp/guest.qcow2; sudo {RUNNER}-host-setup --desktop-user {kit.USER} </dev/null",
                  timeout=1800)
        self.host(f"cd /; {self.runner(f'create {slug} --cpus 4 --mem-mib 6144 --disk-gib 16 --board-port {self.port}')} "
                  f"--forward-port {ORIGIN_PORT} --image /var/tmp/guest.qcow2 --board-ui-user {kit.USER} --start "
                  "</dev/null", timeout=1800)
        deadline = time.monotonic() + 2 * PATIENCE
        while "answers" not in self.guest("cloud-init status --wait >/dev/null 2>&1; echo answers", timeout=PATIENCE,
                                          check=False):
            if time.monotonic() > deadline:
                self.fail(f"the project's VM did not answer within {2 * PATIENCE}s", self.host(f"{RUNNER} status {slug}", check=False))
            time.sleep(3)
        self.step("the project's VM is up")
        marker = base64.b64encode(kit.MARKER_TEXT.encode()).decode()
        self.guest(f"echo {marker} | base64 -d | sudo tee {kit.MARKER} >/dev/null; sudo chmod 0644 {kit.MARKER}")
        names = ["release.pack", "role_run.py", *(path.name for path in kit.standin_files())]
        self.host(f"tar -C ~ -cf - {shlex.join(names)} | (cd /; {self.runner(f'ssh {slug} -- tar -xf -')})", timeout=600)

    def install_in_vm(self, sha: str) -> None:
        script = self.kit.install_script(sha, [path.name for path in self.kit.standin_files()])
        said = self.keep("vm-install.log", self.guest(f"( {script} ); r=$?; tail -30 ~/install.log; exit $r",
                                                      timeout=MOVE_PATIENCE, check=False))
        if "install rc=0" not in said:
            self.fail(f"installing {sha[:12]} in the project's VM failed", said)
        self.step(f"the project's VM has {sha[:12]} too")

    def failing_move(self, number: int, what: str, *, break_it: str, mend_it: str, before: dict) -> dict:
        """A `to-host` that fails for a real reason after the daemon was stopped, then the state it left, with a new
        commit pushed in the VM so that what the host reads can only have come from there."""
        self.host(break_it)
        try:
            said = self.migrate("to-host", f"to-host-failed-{number}.log")
        finally:
            self.host(mend_it, check=False)
        wrong = wrong_failure(said, before, self.probe("VM"))
        if wrong:
            self.fail(f"to-host with {what}: " + "; ".join(wrong), said)
        guest = self.settle(f"after to-host failed {number}", wrong_in_vm,
                            self.push("VM", f"after failed move back {number}"))
        self.step(f"to-host failed with {what}: the VM copy runs, the VM serves the origin, the host copy is archived")
        return guest

    def run(self, sha: str, image: Path) -> None:
        self.step("the host has the release and the tenant")
        self.set_up(image)
        self.install_in_vm(sha)
        self.back(*self.there())

    def there(self) -> tuple[dict, str, str]:
        """Into the VM. What the VM is then, the commit pushed there and the ticket made there."""
        said = self.migrate("to-vm", "to-vm.log")
        if "exit=0" not in said.splitlines():
            self.fail("to-vm failed", said)
        pushed = self.push("VM", "pushed in the VM")
        guest = self.settle("after to-vm", wrong_in_vm, pushed)
        ticket = self.write_and_deliver("VM", "made in the VM", "app")
        self.step(f"moved: {self.slug} runs in its VM, and the host fetches {pushed[:12]}, pushed there, by the "
                  "origin's path")
        return guest, pushed, ticket

    def back(self, guest: dict, pushed: str, ticket: str) -> None:
        """Back to the host: two moves that fail after the daemon was stopped, then the one that works."""
        uid = self.host(f"id -u {self.owner}").strip()
        guest = self.failing_move(1, "the host's Postgres down", before=guest,
                                  break_it="sudo systemctl stop postgresql.service",
                                  mend_it="sudo systemctl start postgresql.service")
        self.failing_move(2, "the host copy's owner not unlockable", before=guest,
                          break_it=f"sudo systemctl mask --runtime user@{uid}.service",
                          mend_it=f"sudo systemctl unmask --runtime user@{uid}.service")

        last = self.push("VM", "the last one in the VM")
        said = self.migrate("to-host", "to-host.log")
        if "exit=0" not in said.splitlines():
            self.fail("to-host failed", said)
        self.settle("after to-host", wrong_on_host, last)
        held = self.host(f"cd /; sudo runuser -u {self.owner} -- env GIT_CONFIG_GLOBAL=/dev/null git --git-dir={self.origin} "
                         f"merge-base --is-ancestor {pushed} refs/heads/main && echo held", check=False)
        if "held" not in held.split():
            self.fail(f"the host's origin does not have {pushed[:12]}, pushed in the VM", held)
        kept = self.host(f"curl -sf http://127.0.0.1:{self.port}/api/tickets/{ticket}", check=False)
        if "made in the VM" not in kept:
            self.fail(f"the host's board does not have {ticket}, made in the VM", kept)
        self.write_and_deliver("host", "made on the host again", "ops")
        again = self.push("host", "pushed on the host again")
        self.settle("after a push on the host", wrong_on_host, again)
        self.step(f"moved back: {self.slug} runs on the host, its origin there has {pushed[:12]}, and the VM copy is "
                  "archived and serves nothing")

    def keep_logs(self) -> None:
        """The host's logs and the project VM's journal, whatever happened. Never the reason a run fails."""
        if self.evidence is None:
            return
        try:
            self.kit.logs(self.root, self.name, self.evidence)
            if self.port:
                self.keep("vm-journal.log", self.guest("sudo journalctl -b --no-pager", timeout=300, check=False))
        except (Exception, SystemExit) as why:
            self.kit.say(f"{self.name}: not all logs were kept: {why}")


def check_move(kit, root: Path, *, repo: Path, commit: str, name: str, slug: str, keep_logs: Path | None,
               lifetime: int) -> int:
    """The whole check on one commit. It always ends with `down` for the VM it made, the nested one with it."""
    image = kit.prepared_image("guest")
    move = Move(kit, root, name, slug, keep_logs)
    kit.boot_to_check(root, name, image=None, cpus=8, mem=16384, lifetime=lifetime, prepared_kind="outer")
    try:
        sha = kit.install(root, name, repo=repo, commit=commit)
        kit.tenant(root, name, slug, repo=repo)
        try:
            move.run(sha, image)
        finally:
            move.keep_logs()
        kit.say(f"{name}: {sha[:12]} passed: to-vm with a served origin, a push in the VM, two failed moves back "
                f"undone, to-host, in {time.monotonic() - move.started:.0f}s")
        return 0
    finally:
        kit.down(root, name)
