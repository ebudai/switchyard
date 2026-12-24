#!/usr/bin/env python3
"""SYRD-1084: an apply that changes nothing leaves no journal for the next change to trip over.

The board keeps its revision for a document it already holds, but `apply` still
wrote `workflow-before-<revision>.json`. The next real change wanted that name
and was refused with "preserve existing journal". Now such an apply says so and
writes nothing. An apply that only brings the project's files back into step
still journals, under a name of its own.

Run against a real board on a temporary cluster, with the documented commands:
no --journal, the journal beside the launcher config.
"""

from __future__ import annotations

import contextlib
import copy
import importlib
import io
import json
import os
import sys
import tempfile
import threading
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import live_boundary  # noqa: E402

live_boundary.isolate()  # SYRD-627: no live home, board or pane store, here or in a child

from tmux_bus_isolation import isolate_tmux_bus  # noqa: E402

isolate_tmux_bus()

import ticket_board_write_api_test as t  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402

SHIPPED = json.loads((ROOT / "examples/workflows/inspection.json").read_text())
CHECKS = 0


def check(condition: object, detail: object) -> None:
    global CHECKS
    assert condition, detail
    CHECKS += 1


def cases(wm, base: str, tmp: Path) -> None:
    provision = tmp / "provision"
    launcher_dir = provision / "launcher"
    launcher_dir.mkdir(parents=True)
    project_dir = tmp / "project"
    (project_dir / "docs" / "onboarding").mkdir(parents=True)
    (provision / "cerulean.project.json").write_text(json.dumps({"project": {"repository": str(project_dir)}}))
    config = launcher_dir / "cerulean.json"
    config.write_text(json.dumps({
        "project": "cerulean", "layout": "layout.json", "roles": [{"role": "ops"}], "board_url": base,
        "worktree_base": str(tmp / "worktrees"), "repository": str(project_dir),
    }))
    document_path = tmp / "workflow-doc.json"

    def live() -> dict:
        with urllib.request.urlopen(base + "/api/workflow") as response:
            return json.load(response)

    def run(operation: str, *extra: str) -> tuple[object, dict, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = wm.main([operation, "--config", str(config), "--board-url", base,
                                "--caller-role", "director", *extra])
            except SystemExit as exc:
                code = exc.code
            except Exception as exc:  # a refusal is what the caller checks, not a crash
                code = f"{type(exc).__name__}: {exc}"
        return code, json.loads(out.getvalue()) if code == 0 else {}, err.getvalue()

    def apply(document: dict, *extra: str, revision: int | None = None) -> tuple[object, dict, str]:
        document_path.write_text(json.dumps(document))
        expected = live()["revision"] if revision is None else revision
        return run("apply", "--document", str(document_path), "--expected-revision", str(expected), *extra)

    def tree() -> dict[str, tuple[bytes, int]]:
        return {str(p): (p.read_bytes(), p.stat().st_mtime_ns) for p in sorted(provision.rglob("*")) if p.is_file()}

    def journals() -> list[str]:
        return sorted(p.name for p in launcher_dir.glob("workflow-before-*.json"))

    def with_prompt(text: str) -> dict:
        document = copy.deepcopy(live()["document"])
        next(r for r in document["roles"] if r["name"] == "ops")["onboarding_prompt"] = text
        return document

    # Settle the tenant: the first apply seeds the director's onboarding and writes the files.
    code, out, err = apply(live()["document"])
    check(code == 0 and out["changed"] is True, (code, err[-600:]))

    # --- unchanged: said so, nothing written -----------------------------
    revision, held, names = live()["revision"], tree(), journals()
    code, preview, err = apply(live()["document"], "--dry-run")
    check(code == 0 and preview["changed"] is False, (code, err[-600:]))
    code, out, err = apply(live()["document"])
    check(code == 0 and out["changed"] is False and out["journal"] is None and out["files"] == [], (code, out, err))
    check(out["revision"] == revision and live()["revision"] == revision, out)
    check(f"nothing to change: the board already holds this document at revision {revision}" in err, err)
    check(tree() == held and journals() == names, (names, journals()))
    chosen = tmp / "chosen.json"
    code, out, _ = apply(live()["document"], "--journal", str(chosen))
    check(code == 0 and out["journal"] is None and not chosen.exists(), out)
    code, _, _ = apply(live()["document"], revision=revision - 1)
    check("workflow revision changed" in str(code), f"a stale revision is still refused: {code}")

    # --- then a real change, and its journal rolls it back ----------------
    before, files_before = live()["document"], {p: v[0] for p, v in tree().items()}
    code, preview, _ = apply(with_prompt("Mind the yard."), "--dry-run")
    check(code == 0 and preview["changed"] is True and journals() == names, preview.get("changed"))
    code, out, err = apply(with_prompt("Mind the yard."))
    check(code == 0 and out["changed"] is True, f"the change after an unchanged apply succeeds: {code} {err[-600:]}")
    journal = launcher_dir / f"workflow-before-{revision}.json"
    check(out["journal"] == str(journal) and journal.is_file(), out)
    code, out, err = run("rollback", "--journal", str(journal))
    check(code == 0 and out["changed"] is True, (code, err[-600:]))
    check(live()["document"] == before, "the rollback restores the document")
    check({p: v[0] for p, v in tree().items() if p in files_before} == files_before, "and the project's files")

    # --- files out of step: repaired with a journal of its own ------------
    projection = launcher_dir.parent / "launcher" / "workflow.json"
    good_projection = projection.read_text()
    revision = live()["revision"]
    projection.write_text("{}\n")
    code, preview, _ = apply(live()["document"], "--dry-run")
    check(code == 0 and preview["changed"] is True and projection.read_text() == "{}\n", preview.get("changed"))
    code, out, err = apply(live()["document"])
    repair = launcher_dir / f"workflow-before-{revision}-files.json"
    check(code == 0 and out["changed"] is True and out["journal"] == str(repair), (code, out, err[-600:]))
    check(projection.read_text() == good_projection and live()["revision"] == revision, "the file is repaired")
    check(json.loads(repair.read_text())["previous_files"][str(projection)] == "{}\n", "and journalled as it was")

    # A second repair at the same revision: the launcher config this time, and a second journal.
    good_config = config.read_text()
    drifted = json.dumps(json.loads(good_config))
    config.write_text(drifted)
    first = repair.read_bytes()
    code, out, err = apply(live()["document"])
    second = launcher_dir / f"workflow-before-{revision}-files-2.json"
    check(code == 0 and out["journal"] == str(second), (code, out, err[-600:]))
    check(config.read_text() == good_config and repair.read_bytes() == first, "the first journal is untouched")
    check(json.loads(second.read_text())["previous_files"][str(config)] == drifted, "the config as it was")

    # A file that is gone is out of step too.
    layout = launcher_dir / "layout.json"
    good_layout = layout.read_text()
    layout.unlink()
    code, out, err = apply(live()["document"])
    third = launcher_dir / f"workflow-before-{revision}-files-3.json"
    check(code == 0 and out["journal"] == str(third) and layout.read_text() == good_layout, (code, out, err[-600:]))

    # The change after a repair takes its usual name and rolls back.
    code, out, err = apply(with_prompt("Mind the gate."))
    journal = launcher_dir / f"workflow-before-{revision}.json"
    check(code == 0 and out["journal"] == str(journal), (code, out, err[-600:]))
    code, out, err = run("rollback", "--journal", str(journal))
    check(code == 0 and "Mind the gate." not in json.dumps(live()["document"]), (code, err[-600:]))

    # --- the board alone differs: the files match, and it is still a change ---
    wanted = live()["document"]
    t.post_json(base, "/api/tickets/actions/configure_workflow",
                {"document": with_prompt("Posted past the files."), "expected_revision": live()["revision"]},
                caller="director")
    revision = live()["revision"]
    code, out, err = apply(wanted)
    check(code == 0 and out["changed"] is True and live()["document"] == wanted, (code, out, err[-600:]))
    check(out["journal"] == str(launcher_dir / f"workflow-before-{revision}.json"), out)

    # --- the retry after a failed projection leaves the next name free -----
    original = wm.apply_files
    wm.apply_files = lambda _files: (_ for _ in ()).throw(OSError("disk full"))
    try:
        code, _, _ = apply(with_prompt("Mind the step."))
    finally:
        wm.apply_files = original
    check("local projection pending" in str(code), code)
    revision = live()["revision"]
    code, out, err = apply(live()["document"])
    check(code == 0 and out["journal"].endswith(f"workflow-before-{revision}-files.json"), (code, out, err[-600:]))
    code, out, err = apply(with_prompt("Mind the gap."))
    check(code == 0 and out["journal"].endswith(f"workflow-before-{revision}.json"), (code, out, err[-600:]))

    # --- an existing journal is still never overwritten --------------------
    revision = live()["revision"]
    taken = launcher_dir / f"workflow-before-{revision}.json"
    taken.write_text(json.dumps({"desired": None}))
    held = tree()
    code, _, _ = apply(with_prompt("Mind the door."))
    check("preserve existing journal" in str(code), code)
    check(tree() == held and live()["revision"] == revision, "refused before anything is written")


def main() -> int:
    with temporary_cluster(prefix="syrd1084-", shutdown="immediate") as cluster:
        sock, port, db = cluster.socket_dir, cluster.port, "syrd1084"
        admin = t.conninfo(sock, port, db)
        t.run(["createdb", "-h", str(sock), "-p", str(port), "-U", "postgres", db])
        t.psql(admin, t.SCHEMA_PATH.read_text())
        t.create_roles(admin)
        t.psql(admin, t.RBAC_PATH.read_text())
        app = t.TicketBoardApp(cluster.root / "frames", cluster.root / "assets", project="cerulean",
                               ticket_prefix="PGU", database_url=t.conninfo(sock, port, db, t.SERVICE_ROLE))
        server = t.TicketBoardServer(("127.0.0.1", 0), app, director_notifier=t.QuietNotifier())
        t.TEST_WRITE_TOKEN = server.write_token
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_port}"
        try:
            os.environ["TICKET_BOARD_WRITE_TOKEN"] = server.write_token
            os.environ["TICKET_BOARD_CALLER_ROLE"] = "director"
            # The write client reads the token and role at import.
            importlib.reload(importlib.import_module("scripts.ticket_board.write_client"))
            wm = importlib.reload(importlib.import_module("scripts.workflow_manage"))

            t.post_json(base, "/api/tickets/actions/configure_workflow",
                        {"document": SHIPPED, "expected_revision": 0}, caller="director")
            with tempfile.TemporaryDirectory(prefix="syrd1084-tenant-") as tmp:
                cases(wm, base, Path(tmp))
        finally:
            server.shutdown()
            server.server_close()
    print(f"workflow_unchanged_apply_test: {CHECKS} checks OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
