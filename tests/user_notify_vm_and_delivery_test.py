#!/usr/bin/env python3
"""SYRD-1018: host phone bridge delivers for in-VM boards and reports per-notice delivery status back to the board.

Exercises on real Postgres (production schema + rbac + migrations) and real loopback HTTP sockets:
* migrated VM tenant (`placement.moved_to == "vm"`, archived host unit still on disk) and VM-native tenant (no host
  registry/unit) are both discovered, resolved to the VM's port/prefix, read over `127.0.0.1:<port>` with real kernel
  `/proc/net/tcp` peer-UID verification (`ui_user_identity.tcp_peer_uid`), and mapped cleanly for outage state;
* host tenants stay on their host units, and migrated VM tenants never read stale host `/run/user` restart records;
* wrong/unaccepted loopback peer UIDs and non-`/api/` paths fail closed;
* `POST /api/user-events/delivery` refuses non-root callers and Tailscale/proxied requests with HTTP 403;
* `Bridge` delivers `notify-user` events from an in-VM board and reports non-secret delivery status (`sent`, `pending`,
  `suppressed`, `dead`, redacted reasons, attempts, receipts, bridge poll health) back to the board;
* `GET /api/user-notices` and `ticket-board-read user-notices` expose `unpolled`, `sent`, `pending`, `suppressed`, and
  `dead` status to the Director without leaking Pushover credentials;
* an older board without `/api/user-events/delivery` (404) still receives Pushover delivery cleanly.
"""

from __future__ import annotations

import json
import os
import pwd
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

from tmux_bus_isolation import isolate_tmux_bus  # noqa: E402

isolate_tmux_bus()
os.environ.pop("TICKET_BOARD_PROJECT", None)

import ticket_board_write_api_test as fixture  # noqa: E402
from scripts import tenant_placement  # noqa: E402
from scripts import user_notify as bridge_mod  # noqa: E402
from scripts import user_notify_pushover as pushover  # noqa: E402
from scripts import user_notify_setup as setup  # noqa: E402
from scripts import user_notify_store as store  # noqa: E402
from scripts import user_notify_transport as transport_mod  # noqa: E402
from scripts.ticket_board import board_identity, director_notice, read_client, server as board_server, user_events  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402
from user_events_board_test import build_board, workflow  # noqa: E402

TOKEN = "aTokenTokenTokenTokenTokenTok1"
USER = "uUserUserUserUserUserUserUser1"
BASE = "https://desk.tail1234.ts.net"
RECEIPT = "647d2300-702c-4b38-8b2f-d56326ae460b"
CHECKS = 0


def check(condition: object, detail: object) -> None:
    global CHECKS
    assert condition, detail
    CHECKS += 1


class Clock:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now


class Transport:
    name = "fake"

    def __init__(self) -> None:
        self.sent: list[pushover.Message] = []
        self.outcomes: list[pushover.Outcome] = []

    def send(self, message: pushover.Message, _credential: dict) -> pushover.Outcome:
        self.sent.append(message)
        return self.outcomes.pop(0) if self.outcomes else pushover.Outcome("sent", "delivered to Pushover", RECEIPT)


def write_vm_status(status_dir: Path, slug: str, port: int, prefix: str, *, state: str = "running",
                    board_ok: bool = True, pid: int | None = None) -> Path:
    now = time.time()
    record = {
        "schema": board_identity.VM_STATUS_SCHEMA,
        "slug": slug,
        "board_port": port,
        "state": state,
        "pid": os.getpid() if pid is None else pid,
        "updated_at": now,
        "heartbeat_at": now,
        "board": {"ok": board_ok, "ticket_prefix": prefix, "checked_at": now},
    }
    path = status_dir / f"{slug}.json"
    path.write_text(json.dumps(record), encoding="utf-8")
    path.chmod(0o644)
    return path


def make_paths(root: Path) -> setup.Paths:
    for sub in ("etc", "state", "projects", "units", "vm-status"):
        d = root / sub
        d.mkdir(parents=True, mode=0o755, exist_ok=True)
        d.chmod(0o755)
    root.chmod(0o755)
    return setup.Paths(
        config_dir=root / "etc",
        state_dir=root / "state",
        registry_dir=root / "projects",
        unit_dir=root / "units",
        owner_uid=os.getuid(),
        vm_status_dir=root / "vm-status",
        anchor=root,
    )


def record_notice_sql(admin: str, project: str, prefix: str, *, title: str, message: str,
                      ticket: str = "", urgent: bool = False, reason: str = "") -> dict:
    shown = director_notice.preview(project, prefix, {
        "title": title, "message": message, "ticket": ticket, "urgent": urgent, "reason": reason,
    })
    pid, start_time, uid = 4242, 99999, os.getuid()
    ticket_sql = f"'{ticket}'" if ticket else "NULL"
    sql = (
        f"INSERT INTO ticket_board.role_runtime_assignments "
        f"(role, runtime, actual_target, worktree, session_dir, process_pid, process_start_time, process_uid, generation) "
        f"VALUES ('director', 'claude', '{project}-director:0.0', '/tmp/{project}-director', '/tmp/{project}-sess', {pid}, {start_time}, {uid}, 1) "
        f"ON CONFLICT (role) DO UPDATE SET process_pid = EXCLUDED.process_pid, "
        f"process_start_time = EXCLUDED.process_start_time, process_uid = EXCLUDED.process_uid, "
        f"generation = EXCLUDED.generation;"
        f"SELECT set_config('ticket_board.caller_role', 'director', false);"
        f"SELECT ticket_board.record_director_notice({pid}, {start_time}, {uid}, "
        f"$t${title}$t$, $m${message}$m$, {ticket_sql}, {'true' if urgent else 'false'}, "
        f"$r${reason}$r$, '{shown['digest']}');"
    )
    out = fixture.psql(admin, sql).strip().splitlines()[-1]
    return json.loads(out)


def post_raw(url: str, body: dict, headers: dict[str, str] | None = None) -> tuple[int, str]:
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


def get_json(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


def run_discovery_and_state_checks(tmp: Path) -> None:
    paths = make_paths(tmp / "disc")
    # 1. Migrated VM tenant (sapi): archived registry + archived host unit with stale port + VM status record
    me = pwd.getpwuid(os.getuid()).pw_name
    (paths.registry_dir / "sapi.json").write_text(json.dumps({
        "schema": tenant_placement.REGISTRY_SCHEMA,
        "slug": "sapi",
        "board_ui": {"tenant_user": me},
        "placement": {"state": "archived", "moved_to": "vm", "at": "2026-12-11T01:14:00Z", "by": "migrate"},
    }))
    (paths.unit_dir / "sapi-ticket-board.service").write_text(
        "[Service]\nUser=sapi-board\nEnvironment=TICKET_BOARD_TICKET_PREFIX=OLD\n"
        "ExecStart=/usr/bin/python3 -E -s -B /opt/x/ticket-board.py --host 127.0.0.1 --port 19999\n"
    )
    write_vm_status(paths.vm_status_dir, "sapi", 23456, "SAPI", state="running")

    # 2. VM-native tenant (nova): no host registry, no host unit, only VM status record
    write_vm_status(paths.vm_status_dir, "nova", 23457, "NOVA", state="stopped")

    # 3. Normal host tenant (syrd): registry + unit, no placement
    (paths.registry_dir / "syrd.json").write_text(json.dumps({
        "schema": tenant_placement.REGISTRY_SCHEMA, "slug": "syrd",
    }))
    (paths.unit_dir / "syrd-ticket-board.service").write_text(
        "[Service]\nUser=syrd-board\nEnvironment=TICKET_BOARD_TICKET_PREFIX=SYRD\n"
        "ExecStart=/usr/bin/python3 -E -s -B /opt/x/ticket-board.py --host 127.0.0.1 --port 23458\n"
    )

    check(setup.registered(paths) == ["nova", "sapi", "syrd"], f"discovers host + migrated VM + VM-native: {setup.registered(paths)}")
    check(transport_mod.is_vm_project("sapi", paths) is True, "migrated tenant is a VM project despite archived unit")
    check(transport_mod.is_vm_project("nova", paths) is True, "VM-native tenant is a VM project")
    check(transport_mod.is_vm_project("syrd", paths) is False, "active host tenant stays a host project")

    check(transport_mod.board_address("sapi", paths) == (23456, "SAPI"),
          f"migrated VM uses VM port/prefix, not archived host unit: {transport_mod.board_address('sapi', paths)}")
    check(transport_mod.board_address("nova", paths) == (23457, "NOVA"), "VM-native address from VM status")
    check(transport_mod.board_address("syrd", paths) == (23458, "SYRD"), "host tenant address from host unit")

    from scripts import project_vm_status
    live_judge = lambda rec: project_vm_status.judge(rec, alive=lambda _r: True)  # noqa: E731
    check(transport_mod.board_state("sapi", paths, judge_fn=live_judge) == "active",
          f"running VM maps to active: {transport_mod.board_state('sapi', paths, judge_fn=live_judge)}")
    check(transport_mod.board_state("sapi", paths) == "failed",
          f"running VM whose supervisor died maps to failed: {transport_mod.board_state('sapi', paths)}")
    check(transport_mod.board_state("nova", paths, judge_fn=live_judge) == "inactive",
          f"stopped VM maps to inactive (no false outage): {transport_mod.board_state('nova', paths, judge_fn=live_judge)}")
    write_vm_status(paths.vm_status_dir, "nova", 23457, "NOVA", state="failed")
    check(transport_mod.board_state("nova", paths, judge_fn=live_judge) == "failed",
          f"failed VM maps to failed: {transport_mod.board_state('nova', paths, judge_fn=live_judge)}")

    # Migrated VM tenant never reads host /run/user restart record (even when a real readable record exists)
    runtime = tmp / "fake-run"
    state_dir = runtime / str(os.getuid()) / "sapi-ticket-board" / "pane-state"
    state_dir.mkdir(parents=True, mode=0o700)
    stale_rec = {"transaction": "a" * 32, "role": "director", "state": "stopped"}
    (state_dir / "director.successor.json").write_text(json.dumps(stale_rec))
    (state_dir / "director.successor.json").chmod(0o600)
    check(bridge_mod.default_director_record("sapi", paths.registry_dir, runtime_root=runtime) is None,
          "migrated VM tenant ignores host /run/user Director restart record")
    # Control: without placement=vm, the exact same host record IS read
    (paths.registry_dir / "sapi-host.json").write_text(json.dumps({
        "schema": tenant_placement.REGISTRY_SCHEMA, "slug": "sapi", "board_ui": {"tenant_user": me},
    }))
    check(bridge_mod.default_director_record("sapi-host", paths.registry_dir, runtime_root=runtime) == stale_rec,
          "control: non-VM tenant still reads its host Director restart record")


def run_end_to_end_vm_and_delivery_checks(tmp: Path) -> None:
    with temporary_cluster(prefix="syrd1018-", shutdown="immediate") as cluster:
        admin = build_board(fixture, cluster, ROOT, "sapi_board", roles=True)
        service_url = fixture.conninfo(cluster.socket_dir, cluster.port, "sapi_board", fixture.SERVICE_ROLE)
        app = fixture.TicketBoardApp(
            cluster.root / "frames", cluster.root / "assets",
            project="sapi", ticket_prefix="SAPI", database_url=service_url,
        )
        server = fixture.TicketBoardServer(("127.0.0.1", 0), app, director_notifier=fixture.QuietNotifier())
        threading.Thread(target=server.serve_forever, daemon=True).start()
        port = server.server_port
        base = f"http://127.0.0.1:{port}"
        try:
            wf = workflow(ROOT)
            wf["project"] = "sapi"
            for r in wf["roles"]:
                if r.get("target"):
                    r["target"] = r["target"].replace("pgu-", "sapi-", 1)
            app.apply_workflow(wf, expected_revision=0, dry_run=False, caller_role="director")
            fixture.seed_postgres_ticket(admin, "SAPI-208", title="Check launch readiness", state="in_progress",
                                         assignee="ops", commit_exempt=True)

            paths = make_paths(tmp / "e2e")
            (paths.registry_dir / "sapi.json").write_text(json.dumps({
                "schema": tenant_placement.REGISTRY_SCHEMA,
                "slug": "sapi",
                "placement": {"state": "archived", "moved_to": "vm", "at": "2026-12-11T01:14:00Z", "by": "migrate"},
            }))
            # Archived host unit on disk must not block VM delivery
            (paths.unit_dir / "sapi-ticket-board.service").write_text(
                "[Service]\nUser=sapi-board\nEnvironment=TICKET_BOARD_TICKET_PREFIX=SAPI\n"
                "ExecStart=/usr/bin/python3 -E -s -B /opt/x/ticket-board.py --host 127.0.0.1 --port 19999\n"
            )
            write_vm_status(paths.vm_status_dir, "sapi", port, "SAPI", state="running")
            setup.save_config(paths, {"enabled": True, "operator": "eric", "base_url": BASE})
            setup.save_credential(paths, [TOKEN, USER])

            # -- 1. Security checks on VM transport peer-UID proof and path restriction --
            real_answer = transport_mod.vm_board_request(
                "sapi", "GET", "/api/user-events?after=0&limit=20",
                status_dir=paths.vm_status_dir, owner_uid=os.getuid(), anchor=paths.anchor,
            )
            check(isinstance(real_answer, dict) and real_answer.get("available") is True,
                  f"real kernel tcp_peer_uid verifies VM board over loopback: {real_answer}")

            # Accept-queue race: None twice, then real uid -> succeeds
            flaky_answers = iter([None, None, os.getuid()])
            race_ok = transport_mod.vm_board_request(
                "sapi", "GET", "/api/user-events?after=0&limit=5",
                status_dir=paths.vm_status_dir, owner_uid=os.getuid(), anchor=paths.anchor,
                peer_uid_fn=lambda _sock: next(flaky_answers),
            )
            check(isinstance(race_ok, dict) and race_ok.get("available") is True,
                  "bounded retry tolerates transient accept-queue None peer uid")

            for bad_label, bad_uid in (("wrong uid", os.getuid() + 1), ("none uid", None)):
                refused = False
                try:
                    transport_mod.vm_board_request(
                        "sapi", "GET", "/api/user-events?after=0&limit=5",
                        status_dir=paths.vm_status_dir, owner_uid=os.getuid(), anchor=paths.anchor,
                        peer_uid_fn=lambda _sock, u=bad_uid: u,
                    )
                except board_identity.BoardIdentityError:
                    refused = True
                check(refused, f"vm_board_request refuses {bad_label}")

            bad_path = False
            try:
                transport_mod.vm_board_request(
                    "sapi", "GET", "/etc/passwd",
                    status_dir=paths.vm_status_dir, owner_uid=os.getuid(), anchor=paths.anchor,
                )
            except board_identity.BoardIdentityError:
                bad_path = True
            check(bad_path, "vm_board_request refuses non-/api/ path")

            # -- 2. Before bridge ever runs: Director records notice #1 -> unpolled --
            n1 = record_notice_sql(admin, "sapi", "SAPI", title="Initial check",
                                   message="Before bridge polls.", ticket="SAPI-208")
            before = get_json(f"{base}/api/user-notices")
            check(before["available"] is True and before["bridge"]["seen"] is False
                  and len(before["notices"]) == 1
                  and before["notices"][0]["notice"] == n1["notice"]
                  and before["notices"][0]["delivery"]["state"] == "unpolled",
                  f"unpolled notice before any bridge pass: {before}")

            # -- 3. POST /api/user-events/delivery security: non-root and proxied callers refused 403 --
            if os.getuid() != 0:
                code, _ = post_raw(f"{base}/api/user-events/delivery", {"bridge_enabled": True, "statuses": []})
                check(code == 403, f"non-root caller refused on POST /api/user-events/delivery: HTTP {code}")

            saved_uid = user_events.TRUSTED_BRIDGE_UID
            user_events.TRUSTED_BRIDGE_UID = os.getuid()
            try:
                for hdr in ({"Tailscale-User-Login": "eric@example.com"}, {"X-Forwarded-For": "100.64.0.1"}):
                    code, _ = post_raw(f"{base}/api/user-events/delivery", {"bridge_enabled": True, "statuses": []},
                                       headers=hdr)
                    check(code == 403, f"proxied header {hdr} refused even from trusted uid: HTTP {code}")

                # -- 4. Real Bridge (default reader/reporter/address/board_state) against VM board --
                clock, xport, logs = Clock(), Transport(), []
                serve_doc = {"Web": {f"desk.tail1234.ts.net:{port}": {
                    "Handlers": {"/": {"Proxy": f"http://127.0.0.1:{port}"}}}}}
                bridge = bridge_mod.Bridge(
                    paths, outbox=store.Outbox(paths.outbox, clock=clock),
                    transport=xport, serve_status=lambda: serve_doc, clock=clock,
                    log=lambda **f: logs.append(f),
                )
                # First pass joins at latest (n1) and reports bridge heartbeat
                res1 = bridge.pass_once()
                check(res1["read"] == {"sapi": "ok"}, f"bridge reads in-VM sapi board: {res1}")
                after_join = get_json(f"{base}/api/user-notices")
                check(after_join["bridge"]["seen"] is True and after_join["bridge"]["enabled"] is True,
                      f"bridge heartbeat recorded on board: {after_join['bridge']}")

                # Notice #2: delivered to Pushover -> board shows sent + receipt + 1 attempt
                n2 = record_notice_sql(admin, "sapi", "SAPI", title="Launch question",
                                       message="Ready to launch SAPI-208?", ticket="SAPI-208")
                res2 = bridge.pass_once()
                check(res2["read"] == {"sapi": "ok"} and res2["sent"] == ["sent"] and len(xport.sent) == 1
                      and xport.sent[0].url == f"{BASE}:{port}/#ticket=SAPI-208",
                      f"in-VM notify-user delivered to Pushover with tailnet link: {res2} {xport.sent}")
                status2 = get_json(f"{base}/api/user-notices")
                by_id = {item["notice"]: item for item in status2["notices"]}
                d2 = by_id[n2["notice"]]["delivery"]
                check(d2["state"] == "sent" and d2["attempts"] == 1 and d2["receipt"] == RECEIPT
                      and "delivered to Pushover" in d2["reason"] and d2["finished_at"] is not None,
                      f"notice #2 delivery status visible to Director: {d2}")

                # Notice #3: transient Pushover 503 -> pending with error reason
                xport.outcomes = [pushover.Outcome("retry", "Pushover answered HTTP 503")]
                n3 = record_notice_sql(admin, "sapi", "SAPI", title="Retry test",
                                       message="Temporary outage.")
                bridge.pass_once()
                d3 = {item["notice"]: item for item in get_json(f"{base}/api/user-notices")["notices"]}[n3["notice"]]["delivery"]
                check(d3["state"] == "pending" and d3["attempts"] == 1
                      and "HTTP 503" in d3["reason"], f"notice #3 shows pending retry reason: {d3}")

                # Notice #4: dead-letter with leaked credential in provider text -> redacted on board!
                xport.outcomes = [pushover.Outcome("dead", f"Pushover refused token {TOKEN} user {USER}")]
                clock.now += 5  # keep n3 not yet due for retry
                n4 = record_notice_sql(admin, "sapi", "SAPI", title="Bad message",
                                       message="Rejected by provider.")
                bridge.pass_once()
                raw_notices = json.dumps(get_json(f"{base}/api/user-notices"))
                check(TOKEN not in raw_notices and USER not in raw_notices,
                      "Pushover credentials never reach the board or /api/user-notices")
                d4 = {item["notice"]: item for item in json.loads(raw_notices)["notices"]}[n4["notice"]]["delivery"]
                check(d4["state"] == "dead" and "[redacted]" in d4["reason"], f"notice #4 dead + redacted: {d4}")

                # Notice #5: bridge disabled -> suppressed with reason
                setup.save_config(paths, {"enabled": False, "operator": "eric", "base_url": BASE})
                n5 = record_notice_sql(admin, "sapi", "SAPI", title="While disabled",
                                       message="Bridge is off.")
                bridge.pass_once()
                status5 = get_json(f"{base}/api/user-notices")
                d5 = {item["notice"]: item for item in status5["notices"]}[n5["notice"]]["delivery"]
                check(status5["bridge"]["enabled"] is False
                      and "disabled" in status5["bridge"]["problem"]
                      and d5["state"] == "suppressed" and "disabled" in d5["reason"],
                      f"disabled bridge status and suppressed notice shown: {status5['bridge']} {d5}")

                # -- 5. CLI `ticket-board-read user-notices` human + JSON output --
                cli = subprocess.run(
                    [sys.executable, "-c",
                     "import sys; sys.path.insert(0, '.'); from scripts.ticket_board import read_client; "
                     f"raise SystemExit(read_client.main(['--board-url', '{base}', 'user-notices']))"],
                    cwd=str(ROOT), capture_output=True, text=True, check=False,
                )
                check(cli.returncode == 0 and "Bridge: disabled" in cli.stdout
                      and "[sent]" in cli.stdout and "[dead]" in cli.stdout and "[suppressed]" in cli.stdout
                      and f"receipt {RECEIPT}" in cli.stdout,
                      f"ticket-board-read user-notices renders human summary: rc={cli.returncode}\n{cli.stdout}\n{cli.stderr}")
                cli_json = subprocess.run(
                    [sys.executable, "-c",
                     "import sys; sys.path.insert(0, '.'); from scripts.ticket_board import read_client; "
                     f"raise SystemExit(read_client.main(['--board-url', '{base}', 'user-notices', '--json', '--limit', '2']))"],
                    cwd=str(ROOT), capture_output=True, text=True, check=False,
                )
                parsed_cli = json.loads(cli_json.stdout) if cli_json.returncode == 0 else {}
                check(cli_json.returncode == 0 and len(parsed_cli.get("notices", [])) == 2,
                      f"ticket-board-read user-notices --json --limit 2 works: {parsed_cli}")

                # -- 6. Backward compatibility: failing/404 reporter never blocks Pushover delivery --
                setup.save_config(paths, {"enabled": True, "operator": "eric", "base_url": BASE})
                fixture.psql(admin, "UPDATE ticket_board.director_notices SET at = at - interval '2 hours';")
                n6 = record_notice_sql(admin, "sapi", "SAPI", title="Legacy board",
                                       message="Still delivers even if reporter fails.")
                failing_bridge = bridge_mod.Bridge(
                    paths, outbox=store.Outbox(paths.outbox, clock=clock),
                    reader=lambda p, path: bridge_mod.default_reader(p, path, paths),
                    address=lambda p: bridge_mod.default_address(p, paths),
                    board_state=lambda p: bridge_mod.default_board_state(p, paths=paths),
                    reporter=lambda _p, _b: (_ for _ in ()).throw(OSError("legacy 404")),
                    transport=xport, serve_status=lambda: serve_doc, clock=clock,
                    log=lambda **f: logs.append(f),
                )
                sent_before = len(xport.sent)
                res6 = failing_bridge.pass_once()
                check(res6["read"] == {"sapi": "ok"} and len(xport.sent) == sent_before + 1
                      and any(entry.get("event") == "report_delivery_failed" for entry in logs),
                      f"reporter failure logged, never blocks Pushover delivery: {res6}")
            finally:
                user_events.TRUSTED_BRIDGE_UID = saved_uid
        finally:
            server.shutdown()
            server.server_close()


def run_host_unix_socket_delivery_checks(tmp: Path) -> None:
    """Real TicketBoardUnixServer + board_post_for: bridge uid succeeds outside allowed_peer_uids; tenant uid gets 403."""
    with temporary_cluster(prefix="syrd1018-unix-", shutdown="immediate") as cluster:
        admin = build_board(fixture, cluster, ROOT, "host_board", roles=True)
        service_url = fixture.conninfo(cluster.socket_dir, cluster.port, "host_board", fixture.SERVICE_ROLE)
        app = fixture.TicketBoardApp(
            cluster.root / "frames", cluster.root / "assets",
            project="syrd", ticket_prefix="SYRD", database_url=service_url,
        )
        wf = workflow(ROOT)
        wf["project"] = "syrd"
        for r in wf["roles"]:
            if r.get("target"):
                r["target"] = r["target"].replace("pgu-", "syrd-", 1)
        app.apply_workflow(wf, expected_revision=0, dry_run=False, caller_role="director")
        fixture.seed_postgres_ticket(admin, "SYRD-10", title="Host board test", state="in_progress",
                                     assignee="main", commit_exempt=True)
        notice = record_notice_sql(admin, "syrd", "SYRD", title="Host check",
                                   message="Delivery over Unix socket.", ticket="SYRD-10")

        sock_path = tmp / "host-board.sock"
        authority = board_server.ProcessRoleAuthority(app, "nobody")
        unix_server = board_server.TicketBoardUnixServer(
            sock_path, app, events=board_server.TicketBoardEventHub(app),
            director_notifier=fixture.QuietNotifier(), role_authority=authority,
        )
        threading.Thread(target=unix_server.serve_forever, daemon=True).start()

        paths = make_paths(tmp / "unix-host")
        me = pwd.getpwuid(os.getuid()).pw_name
        (paths.unit_dir / "syrd-ticket-board.service").write_text(
            f"[Service]\nUser={me}\nEnvironment=TICKET_BOARD_TICKET_PREFIX=SYRD\n"
            f"ExecStart=/usr/bin/python3 -E -s -B /opt/x/ticket-board.py --host 127.0.0.1 --port 23500 "
            f"--unix-socket {sock_path}\n"
        )
        post_via_identity = board_identity.board_post_for(
            "syrd", unit_dir=paths.unit_dir, owner_uid=os.getuid(), anchor=paths.anchor,
            main_pid=lambda _unit: os.getpid(),
        )
        get_via_identity = board_identity.board_get_for(
            "syrd", unit_dir=paths.unit_dir, owner_uid=os.getuid(), anchor=paths.anchor,
            main_pid=lambda _unit: os.getpid(),
        )

        saved_env = {k: os.environ.get(k) for k in ("TICKET_BOARD_ALLOWED_PEER_UIDS", "TICKET_BOARD_TENANT_USER")}
        saved_uid = user_events.TRUSTED_BRIDGE_UID
        try:
            # 1. Tenant account IS in allowed_peer_uids, NOT TRUSTED_BRIDGE_UID (0): POST /api/user-events/delivery -> 403
            os.environ["TICKET_BOARD_ALLOWED_PEER_UIDS"] = str(os.getuid())
            os.environ["TICKET_BOARD_TENANT_USER"] = me
            if os.getuid() != 0:
                refused = False
                try:
                    post_via_identity(user_events.DELIVERY_PATH, {"bridge_enabled": True, "statuses": []})
                except board_identity.BoardIdentityError as exc:
                    refused = "HTTP 403" in str(exc)
                check(refused, "admitted tenant account is refused 403 on Unix-socket POST /api/user-events/delivery")

            # 2. Provisioned host board: allowed_peer_uids admits ONLY nobody (65534), NEVER bridge uid.
            #    An ordinary tenant action MUST be refused 403 by require_allowed_peer(), while the bridge's
            #    POST /api/user-events/delivery MUST succeed once SO_PEERCRED matches TRUSTED_BRIDGE_UID!
            os.environ["TICKET_BOARD_ALLOWED_PEER_UIDS"] = "65534"
            os.environ["TICKET_BOARD_TENANT_USER"] = "nobody"
            with mock.patch.object(board_server, "allowed_peer_uids", return_value={65534}):
                ordinary_refused = False
                try:
                    post_via_identity("/api/tickets/actions/notify_user", {"title": "x", "message": "y"})
                except board_identity.BoardIdentityError as exc:
                    ordinary_refused = "HTTP 403" in str(exc)
                check(ordinary_refused, "ordinary socket write is still refused 403 by require_allowed_peer outside allowed_peer_uids")

                user_events.TRUSTED_BRIDGE_UID = os.getuid()
                answer = post_via_identity(user_events.DELIVERY_PATH, {
                    "bridge_enabled": True,
                    "bridge_problem": "",
                    "statuses": [{
                        "event_id": notice["event"],
                        "state": "sent",
                        "reason": "delivered to Pushover",
                        "attempts": 1,
                        "receipt": RECEIPT,
                        "finished_at": 1_800_000_010.0,
                    }],
                })
                check(isinstance(answer, dict) and answer.get("available") is True and answer.get("recorded") == 1,
                      f"host bridge POST succeeds over Unix socket outside allowed_peer_uids: {answer}")

            notices = get_via_identity("", user_events.NOTICES_PATH)
            check(notices["bridge"]["seen"] is True and notices["bridge"]["enabled"] is True
                  and notices["notices"][0]["delivery"]["state"] == "sent"
                  and notices["notices"][0]["delivery"]["receipt"] == RECEIPT,
                  f"host board GET /api/user-notices reflects Unix-socket delivery report: {notices}")

            bad_path = False
            try:
                post_via_identity("/not-api", {})
            except board_identity.BoardIdentityError:
                bad_path = True
            check(bad_path, "board_post_for refuses non-/api/ path")
        finally:
            user_events.TRUSTED_BRIDGE_UID = saved_uid
            for k, v in saved_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            unix_server.shutdown()
            unix_server.server_close()


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="syrd1018.") as raw:
        tmp = Path(raw)
        run_discovery_and_state_checks(tmp)
        run_end_to_end_vm_and_delivery_checks(tmp)
        run_host_unix_socket_delivery_checks(tmp)
    print(f"user_notify_vm_and_delivery_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
