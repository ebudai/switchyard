#!/usr/bin/env python3
"""SYRD-1162: root file readers open with O_NONBLOCK before checking S_ISREG, so a named pipe cannot hang them.

`no_follow_records.read_plan_no_follow` opened files with `O_RDONLY | O_NOFOLLOW` and only then checked `S_ISREG`.
When a tenant placed a named pipe (FIFO) at the path, `os.open` waited for a writer and never reached `fstat`. In the
root phone bridge (`user_notify.default_director_record`), one project with a pipe in place of its restart record or
its generated config (when `board_ui` is absent) stopped the pass for every project.

Each FIFO case runs in a child process with a per-probe hang guard (not a time limit on the suite), so on code
without `O_NONBLOCK` the probe times out and fails cleanly instead of hanging forever.
"""

from __future__ import annotations

import live_boundary  # noqa: E402

live_boundary.isolate()  # no live home, pane store or runtime directory, here or in a child

import json
import os
import pwd
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import agy_credential  # noqa: E402
from scripts import github_identity  # noqa: E402
from scripts import no_follow_records  # noqa: E402
from scripts import role_credentials  # noqa: E402
from scripts import team_launcher  # noqa: E402
from scripts import user_notify as bridge_mod  # noqa: E402
from scripts import user_notify_pushover as pushover  # noqa: E402
from scripts import user_notify_setup as setup  # noqa: E402
from scripts.ticket_board import image_handoff, no_follow, openrouter_free  # noqa: E402

ME = pwd.getpwuid(os.getuid()).pw_name
TXN = "a" * 32
RECEIPT = "647d2300-702c-4b38-8b2f-d56326ae460b"
PROBE_HANG_SECONDS = 5.0
CHECKS = 0


def check(condition: object, detail: object) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


def _run_probe(name: str, arg: str) -> dict:
    """Run one named-pipe probe in a child with a hang guard so a blocking open fails promptly."""
    try:
        done = subprocess.run(
            [sys.executable, "-B", str(Path(__file__).resolve()), "--probe", name, arg],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=PROBE_HANG_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise AssertionError(f"probe {name!r} hung on named pipe for >{PROBE_HANG_SECONDS}s") from None
    check(done.returncode == 0, f"probe {name!r} failed (rc={done.returncode}): {done.stderr or done.stdout}")
    return json.loads(done.stdout)


def _setup_bridge_host(tmp: Path, *, pipe_kind: str) -> tuple[setup.Paths, Path]:
    """Two registered projects: `alpha` has a named pipe (restart record or config), `beta` has a stopped Director."""
    paths = setup.Paths(
        config_dir=tmp / "etc",
        state_dir=tmp / "state",
        registry_dir=tmp / "projects",
        unit_dir=tmp / "units",
        owner_uid=os.getuid(),
    )
    for directory in (paths.config_dir, paths.state_dir, paths.registry_dir, paths.unit_dir):
        directory.mkdir(parents=True, exist_ok=True)
        directory.chmod(0o700)
    setup.save_config(paths, {
        "enabled": True,
        "provider": "pushover",
        "operator": "op",
        "base_url": "https://desk.tail1234.ts.net",
        "outage_minutes": 15,
        "director_urgent": False,
        "events": {kind: True for kind in setup.KINDS},
        "projects": {},
    })
    setup.save_credential(paths, ["aTokenTokenTokenTokenTokenTok1", "uUserUserUserUserUserUserUser1"])

    runtime = tmp / "run" / "user"
    alpha_state = runtime / str(os.getuid()) / "alpha-ticket-board" / "pane-state"
    beta_state = runtime / str(os.getuid()) / "beta-ticket-board" / "pane-state"
    for state_dir in (alpha_state, beta_state):
        state_dir.mkdir(parents=True, exist_ok=True)
        state_dir.chmod(0o700)

    (beta_state / "director.successor.json").write_text(
        json.dumps({"state": "stopped", "role": "director", "transaction": TXN}),
        encoding="utf-8",
    )

    if pipe_kind == "restart_record":
        os.mkfifo(alpha_state / "director.successor.json", 0o600)
        (paths.registry_dir / "alpha.json").write_text(
            json.dumps({"slug": "alpha", "board_ui": {"tenant_user": ME}}),
            encoding="utf-8",
        )
    elif pipe_kind == "config_path":
        cfg_dir = tmp / "alpha-provision"
        cfg_dir.mkdir(mode=0o700)
        alpha_cfg = cfg_dir / "alpha.json"
        os.mkfifo(alpha_cfg, 0o600)
        # No `board_ui`: forces `default_director_record` through `load_project_config`.
        (paths.registry_dir / "alpha.json").write_text(
            json.dumps({"slug": "alpha", "config_path": str(alpha_cfg)}),
            encoding="utf-8",
        )
    else:
        raise ValueError(f"unknown pipe_kind: {pipe_kind}")

    (paths.registry_dir / "beta.json").write_text(
        json.dumps({"slug": "beta", "board_ui": {"tenant_user": ME}}),
        encoding="utf-8",
    )
    for project in ("alpha", "beta"):
        (paths.unit_dir / f"{project}-ticket-board.service").write_text("[Service]\n", encoding="utf-8")
    return paths, runtime


def _exec_probe(name: str, arg: str) -> dict:
    target = Path(arg)
    if name == "read_plan_no_follow":
        doc, problem = no_follow_records.read_plan_no_follow(target, require_root_owned=False)
        return {"doc": doc is not None, "problem": problem}
    if name == "read_tenant_document_no_follow":
        doc, problem = no_follow_records.read_tenant_document_no_follow(target, what="the Director's restart record")
        return {"doc": doc is not None, "problem": problem}
    if name == "ticket_board_no_follow_tenant":
        doc, problem = no_follow.read_tenant_document(target, what="project config")
        return {"doc": doc is not None, "problem": problem}
    if name == "ticket_board_no_follow_root":
        doc, problem = no_follow.read_root_document(target, what="root config")
        return {"doc": doc is not None, "problem": problem}
    if name == "openrouter_free_read_record":
        rec = openrouter_free.read_record(target.parent, "syrd-app:0.0")
        return {"record": rec}
    if name == "github_identity":
        status = github_identity.github_identity_status(
            ME,
            target,
            runner=lambda *a, **kw: subprocess.CompletedProcess(a[0], 1, "", ""),
        )
        return {"problems": list(status.problems)}
    if name == "agy_credential_state":
        state = agy_credential._agy_credential_state(ME, target)
        return {"state": state}
    if name == "agy_credential_source":
        try:
            fd = agy_credential._open_agy_source_token(ME, target)
            os.close(fd)
            return {"raised": False, "message": ""}
        except SystemExit as exc:
            return {"raised": True, "message": str(exc)}
    if name == "role_credentials":
        fd, problem = role_credentials._try_open_credential_source(target.parent, target.name)
        if fd >= 0:
            try:
                state = role_credentials._fd_credential_state(fd, ME)
            finally:
                os.close(fd)
            return {"problem": problem, "state": state}
        return {"problem": problem, "state": ""}
    if name == "image_handoff":
        try:
            fd, _info = image_handoff._open_owned(target, os.getuid(), 1024)
            os.close(fd)
            return {"raised": False, "message": ""}
        except ValueError as exc:
            return {"raised": True, "message": str(exc)}
    if name in ("bridge_restart_pipe", "bridge_config_pipe"):
        pipe_kind = "restart_record" if name == "bridge_restart_pipe" else "config_path"
        paths, runtime = _setup_bridge_host(target, pipe_kind=pipe_kind)
        sent: list[dict] = []

        class FakeTransport:
            name = "fake"

            def send(self, message: pushover.Message, credential: dict) -> pushover.Outcome:
                sent.append({"title": message.title, "body": message.body, "priority": message.priority})
                return pushover.Outcome("sent", "delivered", RECEIPT)

        bridge = bridge_mod.Bridge(
            paths,
            transport=FakeTransport(),
            reader=lambda p, path: (
                {"available": True, "project": p, "latest": 0, "events": []}
                if path.startswith("/api/user-events")
                else {}
            ),
            reporter=lambda p, payload: None,
            address=lambda p: (23001 if p == "alpha" else 23002, p.upper()),
            board_state=lambda p: "active",
            serve_status=lambda: {},
            log=lambda **kw: None,
            director_record=lambda p: bridge_mod.default_director_record(p, paths.registry_dir, runtime_root=runtime),
            live=lambda pid, st: False,
        )
        if pipe_kind == "config_path":
            # In production `switchyard-user-notify.service` runs as root, where `load_project_config`
            # routes through `read_tenant_document_no_follow`.
            with mock.patch("scripts.project_config_loader.os.geteuid", return_value=0):
                result = bridge.pass_once()
        else:
            result = bridge.pass_once()
        return {"read": result["read"], "sent": sent}
    raise ValueError(f"unknown probe: {name}")


def test_named_pipes_refused_at_once(tmp: Path) -> None:
    box = tmp / "pipes"
    box.mkdir(mode=0o700)
    fifo = box / "record.json"
    os.mkfifo(fifo, 0o600)

    ans = _run_probe("read_plan_no_follow", str(fifo))
    check(not ans["doc"] and "is not a regular file" in ans["problem"],
          f"read_plan_no_follow refuses FIFO with 'is not a regular file': {ans}")

    ans = _run_probe("read_tenant_document_no_follow", str(fifo))
    check(not ans["doc"] and "is not a regular file" in ans["problem"],
          f"read_tenant_document_no_follow refuses FIFO with 'is not a regular file': {ans}")

    ans = _run_probe("ticket_board_no_follow_tenant", str(fifo))
    check(not ans["doc"] and "is not a regular file" in ans["problem"],
          f"ticket_board.no_follow.read_tenant_document refuses FIFO: {ans}")

    ans = _run_probe("ticket_board_no_follow_root", str(fifo))
    check(not ans["doc"] and "is not a regular file" in ans["problem"],
          f"ticket_board.no_follow.read_root_document refuses FIFO: {ans}")

    or_dir = tmp / "openrouter"
    or_dir.mkdir(mode=0o700)
    or_fifo = openrouter_free.record_path(or_dir, "syrd-app:0.0")
    os.mkfifo(or_fifo, 0o600)
    ans = _run_probe("openrouter_free_read_record", str(or_fifo))
    check(ans["record"] is None, f"openrouter_free.read_record returns None on FIFO: {ans}")

    # Ordinary file and symlink checks for openrouter_free.read_record
    or_dir2 = tmp / "openrouter-ok"
    or_dir2.mkdir(mode=0o700)
    or_file = openrouter_free.record_path(or_dir2, "syrd-app:0.0")
    or_file.write_text(json.dumps({"account": "acct-1"}), encoding="utf-8")
    check(openrouter_free.read_record(or_dir2, "syrd-app:0.0") == {"account": "acct-1"},
          "openrouter_free.read_record still reads a regular JSON file")
    or_link = openrouter_free.record_path(or_dir2, "syrd-link:0.0")
    or_link.symlink_to(or_file)
    check(openrouter_free.read_record(or_dir2, "syrd-link:0.0") is None,
          "openrouter_free.read_record refuses a symlink")

    # Other audited root readers of project/user files
    gh_home = tmp / "gh-home"
    ssh_dir = gh_home / ".ssh"
    ssh_dir.mkdir(parents=True, mode=0o700)
    os.mkfifo(ssh_dir / "id_ed25519.pub", 0o644)
    ans = _run_probe("github_identity", str(gh_home))
    check(any("id_ed25519.pub" in p and "is not a regular file" in p for p in ans["problems"]),
          f"github_identity refuses FIFO without hanging: {ans}")

    agy_base = tmp / "agy-homes"
    agy_dir = agy_base / ME / agy_credential.AGY_CREDENTIAL_DIR_NAME
    agy_dir.mkdir(parents=True, mode=0o700)
    os.mkfifo(agy_dir / agy_credential.AGY_CREDENTIAL_TOKEN_NAME, 0o600)
    ans = _run_probe("agy_credential_state", str(agy_base))
    check(ans["state"] == agy_credential.AGY_CREDENTIAL_UNUSABLE,
          f"agy_credential._agy_credential_state returns unusable on FIFO: {ans}")
    ans = _run_probe("agy_credential_source", str(agy_base))
    check(ans["raised"] and "is not a regular file" in ans["message"],
          f"agy_credential._open_agy_source_token refuses FIFO: {ans}")

    ans = _run_probe("role_credentials", str(fifo))
    check(ans["problem"] == "" and "is not a regular file" in ans["state"],
          f"role_credentials refuses FIFO without hanging: {ans}")

    ans = _run_probe("image_handoff", str(fifo))
    check(ans["raised"] and "is not a regular file" in ans["message"],
          f"image_handoff._open_owned refuses FIFO without hanging: {ans}")


def test_bridge_pass_once_survives_named_pipes(tmp: Path) -> None:
    ans1 = _run_probe("bridge_restart_pipe", str(tmp / "bridge-restart"))
    check(ans1["read"] == {"alpha": "ok", "beta": "ok"},
          f"Bridge.pass_once reads both projects when alpha's restart record is a FIFO: {ans1}")
    check(len(ans1["sent"]) == 1 and ans1["sent"][0]["title"] == "beta: Director stopped",
          f"beta still gets its Director-stopped notice when alpha's restart record is a FIFO: {ans1}")

    ans2 = _run_probe("bridge_config_pipe", str(tmp / "bridge-config"))
    check(ans2["read"] == {"alpha": "ok", "beta": "ok"},
          f"Bridge.pass_once reads both projects when alpha's config (without board_ui) is a FIFO: {ans2}")
    check(len(ans2["sent"]) == 1 and ans2["sent"][0]["title"] == "beta: Director stopped",
          f"beta still gets its Director-stopped notice when alpha's config is a FIFO: {ans2}")


def test_ordinary_files_links_owners_and_modes_unchanged(tmp: Path) -> None:
    box = tmp / "ordinary"
    box.mkdir(mode=0o700)

    good = box / "good.json"
    good.write_text(json.dumps({"project": "demo", "ok": True}), encoding="utf-8")
    good.chmod(0o600)
    doc, problem = no_follow_records.read_plan_no_follow(good, require_root_owned=False)
    check(doc is not None and problem == "" and doc.data == {"project": "demo", "ok": True},
          f"ordinary regular file succeeds: {(doc, problem)}")
    tdoc, tprob = no_follow_records.read_tenant_document_no_follow(good, what="test document")
    check(tdoc == {"project": "demo", "ok": True} and tprob == "",
          f"read_tenant_document_no_follow succeeds on ordinary file: {(tdoc, tprob)}")

    link = box / "link.json"
    link.symlink_to(good)
    doc, problem = no_follow_records.read_plan_no_follow(link, require_root_owned=False)
    check(doc is None and "is a symlink" in problem, f"symlink refused as before: {problem}")

    wrong_owner = box / "owner.json"
    wrong_owner.write_text(json.dumps({"x": 1}), encoding="utf-8")
    wrong_owner.chmod(0o600)
    doc, problem = no_follow_records.read_plan_no_follow(
        wrong_owner, require_root_owned=False, require_owner_uids=[os.getuid() + 1]
    )
    check(doc is None and "is owned by uid" in problem, f"wrong owner refused as before: {problem}")

    shared = box / "shared.json"
    shared.write_text(json.dumps({"x": 1}), encoding="utf-8")
    shared.chmod(0o660)
    doc, problem = no_follow_records.read_plan_no_follow(
        shared, require_root_owned=False, require_not_shared_writable=True
    )
    check(doc is None and "can write" in problem, f"shared-writable file refused as before: {problem}")

    hard = box / "hard.json"
    os.link(good, hard)
    doc, problem = no_follow_records.read_plan_no_follow(
        hard, require_root_owned=False, require_single_link=True
    )
    check(doc is None and "has 2 links" in problem, f"multi-link file refused as before: {problem}")


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) == 3 and args[0] == "--probe":
        print(json.dumps(_exec_probe(args[1], args[2])))
        return 0
    with tempfile.TemporaryDirectory(prefix="syrd-1162-") as folder:
        tmp = Path(folder)
        test_named_pipes_refused_at_once(tmp)
        test_bridge_pass_once_survives_named_pipes(tmp)
        test_ordinary_files_links_owners_and_modes_unchanged(tmp)
    print(f"OK: {CHECKS} checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
