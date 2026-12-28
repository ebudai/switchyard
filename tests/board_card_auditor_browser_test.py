#!/usr/bin/env python3
"""SYRD-1013: Board UI cards show the assigned auditor in the audit stage.

The real board server and page in headless Chromium, main first (from a git
archive of its scripts and tests), then this tree:

* Declared workflow with multiple auditors (`audit`, `audit2`, `auditor-12`):
  - tickets in the audit stage show their assigned auditor via `roleLabel`,
    using `.card-assignee` / `.card-assignee-value` (no `.card-assignee-label`);
  - tickets in Implementation still show their assigned implementer as before;
  - tickets in every other stage -- including other review stages with multiple
    owners (`inspection` with `inspector`/`inspector-2`), `documentation`, `dat`,
    `user_review`, and `director_review` after audit sign-off -- show no assignee.
* Declared workflow with custom stage names (no stage-name literals):
  - `building` (`kind: 'implementation'`) shows the implementer;
  - `peer_check` (`kind: 'review'`, `gate: 'needs_audit'`, `signoff: 'audit_signoff'`)
    shows the assigned auditor (`auditor-2`);
  - `mandatory_audit` (`kind: 'review'`, `gate: null`, `signoff: 'audit_signoff'`)
    and `sec_check` (`kind: 'review'`, `gate: 'needs_audit'`, `signoff: null`)
    also show the assigned auditor;
  - decoy stages literally named `audit` (inspection review) and `in_progress`
    (system stage), and non-review stages with `gate: 'needs_audit'` or
    `signoff: 'audit_signoff'`, show none; a blank assignee renders no line.
* Legacy board (no workflow document in `/api/board`):
  - `in_progress` and `audit` show their assignees; all other stages show none.
* Layout & sizing containment across desktop 2560x1440 @ 1.5x (3840x2160 at 1.5
  scale), 1280x900, and the 981/980/901/900px layout breakpoints:
  - `auditor-12` and a 64-character unbreakable role name stay inside their card
    and column with no horizontal clipping or lane bleed.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import fixture_processes  # SYRD-1252: a child that runs this suite dies with it
import signal
import sys
import tarfile
import tempfile
import threading
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.browser_launch import launch  # noqa: E402 - Playwright's build, or the installed headless shell

#: Main's commit this ticket is cut from: the before-run's tree.
BEFORE = "659e8c52f33637fa02b3311d0735c408d61f8b26"
CHECKS = 0
LONG_AUDITOR = "auditor-" + ("x" * 56)  # 64 chars, the workflow_config ROLE maximum


def check(condition: object, detail: object) -> None:
    global CHECKS
    assert condition, f"FAILED CHECK: {detail}"
    CHECKS += 1


def load_playwright() -> Any:
    try:
        from playwright.sync_api import sync_playwright
    except ModuleNotFoundError:
        candidates = sorted((ROOT / ".venv" / "lib").glob("python*/site-packages"))
        candidates.extend(sorted((Path.home() / "Projects" / "pgu" / ".venv" / "lib").glob("python*/site-packages")))
        if not candidates:
            raise
        sys.path.insert(0, str(candidates[-1]))
        from playwright.sync_api import sync_playwright
    return sync_playwright


def make_stage(
    name: str,
    label: str,
    *,
    kind: str,
    owners: list[str],
    gate: str | None = None,
    skip_to: str | None = None,
    signoff: str | None = None,
    terminal: bool = False,
) -> dict[str, Any]:
    return {
        "name": name,
        "label": label,
        "kind": kind,
        "owners": list(owners),
        "gate": gate,
        "skip_to": skip_to,
        "signoff": signoff,
        "terminal": terminal,
        "notify": {"kind": "none", "role": None},
    }


def make_ticket(
    ticket_id: str,
    title: str,
    *,
    state: str,
    assignee: str,
    audit_signoff: bool = False,
    needs_user_signoff: bool = False,
) -> dict[str, Any]:
    return {
        "id": ticket_id,
        "title": title,
        "body": f"Body for {ticket_id}",
        "assignee": assignee,
        "state": state,
        "blocked_by": [],
        "blockers": [],
        "blocked_reason": "",
        "implementation": "ready",
        "audit_prompt": "",
        "needs_audit": True,
        "audit_signoff": audit_signoff,
        "needs_inspection": False,
        "inspector_signoff": False,
        "needs_user_signoff": needs_user_signoff,
        "user_signoff": False,
        "manually_controlled": False,
        "parked": False,
        "regression": False,
        "commit_hash": "",
        "commit_exempt": False,
        "parent_id": "",
        "created": "2026-12-09T00:00:00+00:00",
        "updated": "2026-12-09T00:00:00+00:00",
        "comments": [],
        "screenshots": [],
        "screenshots_info": [],
        "screenshot": None,
        "screenshot_available": False,
    }


def standard_declared_fixture() -> tuple[dict[str, Any], list[dict[str, str]], list[dict[str, Any]]]:
    """A 15-stage declared workflow (12 shown by default) with multiple auditors and multi-owner inspection."""
    stages = [
        make_stage("draft", "Draft", kind="draft", owners=["director"]),
        make_stage("backlog", "Backlog", kind="draft", owners=[]),
        make_stage("analysis", "Triage", kind="system", owners=["director"]),
        make_stage("in_progress", "Implementation", kind="implementation", owners=["main", "app", "ops"]),
        make_stage("documentation", "Documentation", kind="review", owners=["librarian"],
                   gate="needs_documentation", skip_to="inspection", signoff="documentation_signoff"),
        make_stage("inspection", "Inspection", kind="review", owners=["inspector", "inspector-2"],
                   gate="needs_inspection", skip_to="audit", signoff="inspector_signoff"),
        make_stage("audit", "Audit", kind="review", owners=["audit", "audit2", "auditor-12", LONG_AUDITOR],
                   gate="needs_audit", skip_to="publication", signoff="audit_signoff"),
        make_stage("publication", "Publication", kind="system", owners=["publisher"]),
        make_stage("publication_failed", "Publication failed", kind="system", owners=["director"]),
        make_stage("dat", "DAT", kind="review", owners=["director"],
                   gate="needs_user_signoff", skip_to="director_review"),
        make_stage("user_review", "UAT", kind="review", owners=["user"],
                   gate="needs_user_signoff", skip_to="director_review", signoff="user_signoff"),
        make_stage("user_feedback", "Director feedback", kind="system", owners=["director"]),
        make_stage("director_review", "Final Sign-Off", kind="review", owners=["director"]),
        make_stage("done", "Done", kind="system", owners=[], terminal=True),
        make_stage("cancelled", "Cancelled", kind="system", owners=[], terminal=True),
    ]
    workflow = {"schema": "switchyard.workflow.v1", "stages": stages}
    columns = [{"key": s["name"], "label": s["label"]} for s in stages]
    tickets = [
        make_ticket("SYRD-1", "Draft item", state="draft", assignee="director"),
        make_ticket("SYRD-2", "Backlog item", state="backlog", assignee="unassigned"),
        make_ticket("SYRD-3", "Triage item", state="analysis", assignee="director"),
        make_ticket("SYRD-4", "Implementation item", state="in_progress", assignee="app"),
        make_ticket("SYRD-5", "Documentation item", state="documentation", assignee="librarian"),
        make_ticket("SYRD-6", "Inspection item (multi-owner review, excluded)", state="inspection", assignee="inspector-2"),
        make_ticket("SYRD-7", "Audit item on second auditor", state="audit", assignee="audit2"),
        make_ticket("SYRD-8", "Audit item on bench auditor-12", state="audit", assignee="auditor-12"),
        make_ticket("SYRD-9", "Audit item on 64-char auditor", state="audit", assignee=LONG_AUDITOR),
        make_ticket("SYRD-10", "Publication item", state="publication", assignee="publisher"),
        make_ticket("SYRD-11", "DAT item", state="dat", assignee="director", audit_signoff=True),
        make_ticket("SYRD-12", "UAT item", state="user_review", assignee="user", audit_signoff=True, needs_user_signoff=True),
        make_ticket("SYRD-13", "Final Sign-Off item after audit", state="director_review", assignee="director", audit_signoff=True),
        make_ticket("SYRD-14", "Done item", state="done", assignee="director", audit_signoff=True),
        make_ticket("SYRD-15", "Cancelled item", state="cancelled", assignee="director"),
    ]
    return workflow, columns, tickets


def custom_names_fixture() -> tuple[dict[str, Any], list[dict[str, str]], list[dict[str, Any]]]:
    """A declared workflow whose stage names differ, plus decoys literally named 'audit' and 'in_progress'."""
    stages = [
        make_stage("intake", "Intake", kind="system", owners=["director"]),
        make_stage("building", "Building", kind="implementation", owners=["impl-1", "impl-2"]),
        make_stage("peer_check", "Peer Check", kind="review", owners=["auditor-1", "auditor-2"],
                   gate="needs_audit", skip_to="closing", signoff="audit_signoff"),
        make_stage("mandatory_audit", "Mandatory Audit", kind="review", owners=["audit", "audit2"],
                   gate=None, skip_to=None, signoff="audit_signoff"),
        make_stage("sec_check", "Security Check", kind="review", owners=["audit", "audit2"],
                   gate="needs_audit", skip_to="closing", signoff=None),
        # Decoy: literally named 'audit', but it is an inspection stage, not audit.
        make_stage("audit", "Decoy Inspection", kind="review", owners=["inspector", "inspector-2"],
                   gate="needs_inspection", skip_to="closing", signoff="inspector_signoff"),
        # Decoy: literally named 'in_progress', but it is a system stage, not implementation.
        make_stage("in_progress", "Decoy System", kind="system", owners=["director"]),
        # Decoy: gated by needs_audit, but kind is 'system', not 'review'.
        make_stage("audit_queue", "Audit Queue", kind="system", owners=["director"],
                   gate="needs_audit", skip_to="closing"),
        # Decoy: carries audit_signoff, but kind is 'system', not 'review'.
        make_stage("audit_seal", "Audit Seal", kind="system", owners=["director"],
                   signoff="audit_signoff"),
        make_stage("closing", "Closing", kind="review", owners=["director"]),
    ]
    workflow = {"schema": "switchyard.workflow.v1", "stages": stages}
    columns = [{"key": s["name"], "label": s["label"]} for s in stages]
    tickets = [
        make_ticket("CUS-1", "Intake ticket", state="intake", assignee="director"),
        make_ticket("CUS-2", "Building ticket", state="building", assignee="impl-2"),
        make_ticket("CUS-3", "Peer check ticket", state="peer_check", assignee="auditor-2"),
        make_ticket("CUS-4", "Mandatory audit ticket", state="mandatory_audit", assignee="audit2"),
        make_ticket("CUS-5", "Security check ticket", state="sec_check", assignee="audit2"),
        make_ticket("CUS-6", "Decoy named audit", state="audit", assignee="inspector-2"),
        make_ticket("CUS-7", "Decoy named in_progress", state="in_progress", assignee="director"),
        make_ticket("CUS-8", "Decoy system gated by needs_audit", state="audit_queue", assignee="director"),
        make_ticket("CUS-9", "Decoy system with audit_signoff", state="audit_seal", assignee="director"),
        make_ticket("CUS-10", "Peer check ticket with blank assignee", state="peer_check", assignee="   "),
        make_ticket("CUS-11", "Closing ticket", state="closing", assignee="director", audit_signoff=True),
    ]
    return workflow, columns, tickets


def legacy_fixture() -> tuple[None, list[dict[str, str]], list[dict[str, Any]]]:
    """A legacy board with no workflow document."""
    columns = [
        {"key": "analysis", "label": "Triage"},
        {"key": "in_progress", "label": "Implementation"},
        {"key": "inspection", "label": "Inspection"},
        {"key": "audit", "label": "Audit"},
        {"key": "user_review", "label": "UAT"},
        {"key": "director_review", "label": "Final Sign-Off"},
    ]
    tickets = [
        make_ticket("LEG-1", "Legacy triage", state="analysis", assignee="director"),
        make_ticket("LEG-2", "Legacy impl", state="in_progress", assignee="ops"),
        make_ticket("LEG-3", "Legacy inspection", state="inspection", assignee="inspector"),
        make_ticket("LEG-4", "Legacy audit", state="audit", assignee="audit2"),
        make_ticket("LEG-5", "Legacy user review", state="user_review", assignee="user", needs_user_signoff=True),
        make_ticket("LEG-6", "Legacy final", state="director_review", assignee="director"),
    ]
    return None, columns, tickets


def scenario(tree: Path) -> dict[str, Any]:
    sys.path[:0] = [str(tree), str(tree / "tests")]
    from scripts.ticket_board import app as app_mod
    from scripts.ticket_board import server as server_mod

    assert Path(server_mod.__file__).resolve().is_relative_to(tree.resolve()), server_mod.__file__

    class QuietNotifier(server_mod.DirectorNotifier):
        def __init__(self) -> None:
            super().__init__(sender=lambda payload: None, batch_window_seconds=0.01)

    class FixtureBoardApp:
        store_backend = "postgres"

        def __init__(
            self,
            *,
            workflow: dict[str, Any] | None,
            columns: list[dict[str, str]],
            tickets: list[dict[str, Any]],
            frames: Path,
            assets: Path,
        ) -> None:
            self.workflow = workflow
            self.columns = columns
            self.tickets = tickets
            self.frame_dir = frames.resolve()
            self.asset_dir = assets.resolve()

        def store_signature(self) -> tuple[tuple[str, str], ...]:
            return tuple((str(t["id"]), str(t["updated"])) for t in self.tickets)

        def snapshot(self) -> dict[str, Any]:
            snap: dict[str, Any] = {
                "tickets": self.tickets,
                "errors": [],
                "states": [c["key"] for c in self.columns],
                "columns": self.columns,
                "assignees": sorted({str(t["assignee"]) for t in self.tickets}),
                "screenshots": [],
                "store_backend": self.store_backend,
                "store_path": "postgres",
                "frame_dir": str(self.frame_dir),
                "asset_dir": str(self.asset_dir),
                "refreshed_at": app_mod.iso_now(),
            }
            if self.workflow is not None:
                snap["workflow"] = self.workflow
            return snap

    def collect_cards(page: Any, expected_count: int, *, show_hidden: bool = False) -> dict[str, Any]:
        if show_hidden:
            for box_id in ("#showDeferredInput", "#showDoneInput", "#showCancelledInput"):
                loc = page.locator(box_id)
                if loc.is_visible() and not loc.is_checked():
                    loc.check()
        page.wait_for_function(f"() => document.querySelectorAll('.card').length === {expected_count}", timeout=10000)
        return page.evaluate(
            """() => {
              const out = {};
              for (const card of document.querySelectorAll('.card')) {
                const id = card.querySelector('.card-id')?.textContent || '';
                const assignees = Array.from(card.querySelectorAll('.card-assignee')).map((el) => ({
                  text: el.textContent || '',
                  value: el.querySelector('.card-assignee-value')?.textContent || '',
                  labels: el.querySelectorAll('.card-assignee-label').length,
                }));
                out[id] = assignees;
              }
              return out;
            }"""
        )

    def collect_geometry(page: Any, ticket_ids: list[str]) -> dict[str, Any]:
        return page.evaluate(
            """(ids) => {
              const out = {};
              for (const id of ids) {
                const card = Array.from(document.querySelectorAll('.card'))
                  .find((el) => el.querySelector('.card-id')?.textContent === id);
                if (!card) {
                  out[id] = { missing: true };
                  continue;
                }
                const col = card.closest('.column');
                const colRect = col.getBoundingClientRect();
                const cardRect = card.getBoundingClientRect();
                const line = card.querySelector('.card-assignee');
                const val = card.querySelector('.card-assignee-value');
                const lineRect = line ? line.getBoundingClientRect() : null;
                const valRect = val ? val.getBoundingClientRect() : null;
                out[id] = {
                  colLeft: colRect.left,
                  colRight: colRect.right,
                  cardLeft: cardRect.left,
                  cardRight: cardRect.right,
                  cardScrollW: card.scrollWidth,
                  cardClientW: card.clientWidth,
                  hasLine: Boolean(line),
                  lineLeft: lineRect ? lineRect.left : null,
                  lineRight: lineRect ? lineRect.right : null,
                  valLeft: valRect ? valRect.left : null,
                  valRight: valRect ? valRect.right : null,
                  valWidth: valRect ? valRect.width : null,
                  valHeight: valRect ? valRect.height : null,
                  valScrollW: val ? val.scrollWidth : null,
                  valClientW: val ? val.clientWidth : null,
                };
              }
              return out;
            }""",
            ticket_ids,
        )

    def run_server(workflow: dict[str, Any] | None, columns: list[dict[str, str]], tickets: list[dict[str, Any]],
                   root: Path, fn: Any) -> Any:
        frames, assets = root / "frames", root / "assets"
        frames.mkdir(parents=True, exist_ok=True)
        assets.mkdir(parents=True, exist_ok=True)
        app = FixtureBoardApp(workflow=workflow, columns=columns, tickets=tickets, frames=frames, assets=assets)
        server = server_mod.TicketBoardServer(("127.0.0.1", 0), app, director_notifier=QuietNotifier())
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            return fn(f"http://127.0.0.1:{server.server_port}/")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    seen: dict[str, Any] = {}
    with tempfile.TemporaryDirectory(prefix="syrd1013-card-auditor.") as tmp:
        root = Path(tmp)
        with load_playwright()() as playwright:
            browser = launch(playwright)
            try:
                # 1. Standard declared workflow + layout checks across viewports / breakpoints
                wf, cols, tix = standard_declared_fixture()

                def check_standard(url: str) -> None:
                    context = browser.new_context(viewport={"width": 2560, "height": 1440}, device_scale_factor=1.5)
                    try:
                        page = context.new_page()
                        page.goto(url, wait_until="domcontentloaded")
                        seen["standard_cards"] = collect_cards(page, len(tix), show_hidden=True)
                        seen["geom_2560_1_5x"] = collect_geometry(page, ["SYRD-4", "SYRD-7", "SYRD-8", "SYRD-9"])
                        page.close()
                    finally:
                        context.close()

                    for width in (1280, 981, 980, 901, 900):
                        page = browser.new_page(viewport={"width": width, "height": 900})
                        try:
                            page.goto(url, wait_until="domcontentloaded")
                            page.wait_for_function(f"() => document.querySelectorAll('.card').length >= 12", timeout=10000)
                            if width <= 900:
                                # Expand Audit and Implementation mobile sections so geometry is live.
                                for label in ("Implementation", "Audit"):
                                    btn = page.locator("button.column-head", has_text=label).first
                                    if btn.get_attribute("aria-expanded") == "false":
                                        btn.click()
                            seen[f"geom_{width}"] = collect_geometry(page, ["SYRD-4", "SYRD-8", "SYRD-9"])
                        finally:
                            page.close()

                run_server(wf, cols, tix, root / "std", check_standard)

                # 2. Custom stage names + decoys (no stage-name literals)
                wf_c, cols_c, tix_c = custom_names_fixture()

                def check_custom(url: str) -> None:
                    page = browser.new_page(viewport={"width": 1280, "height": 900})
                    try:
                        page.goto(url, wait_until="domcontentloaded")
                        seen["custom_cards"] = collect_cards(page, len(tix_c))
                    finally:
                        page.close()

                run_server(wf_c, cols_c, tix_c, root / "custom", check_custom)

                # 3. Legacy board (no workflow document)
                wf_l, cols_l, tix_l = legacy_fixture()

                def check_legacy(url: str) -> None:
                    page = browser.new_page(viewport={"width": 1280, "height": 900})
                    try:
                        page.goto(url, wait_until="domcontentloaded")
                        seen["legacy_cards"] = collect_cards(page, len(tix_l))
                    finally:
                        page.close()

                run_server(wf_l, cols_l, tix_l, root / "legacy", check_legacy)
            finally:
                browser.close()
    return seen


def tree_at(commit: str, into: Path) -> Path:
    archive = subprocess.run(["git", "-C", str(ROOT), "archive", commit, "scripts", "tests"],
                             check=True, capture_output=True).stdout
    into.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(into, filter="data")
    return into


def run(tree: Path) -> dict[str, Any]:
    child = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "--scenario", str(tree)], preexec_fn=fixture_processes.child_dies_with_this_process(signal.SIGTERM),
        capture_output=True, text=True, stdin=subprocess.DEVNULL,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
    )
    assert child.returncode == 0, f"FAILED CHECK: scenario exited {child.returncode}: {child.stdout[-2000:]}{child.stderr[-4000:]}"
    return json.loads(child.stdout.strip().splitlines()[-1])


def values_map(cards: dict[str, list[dict[str, Any]]]) -> dict[str, list[str]]:
    return {tid: [entry["value"] for entry in entries] for tid, entries in cards.items()}


def assert_contained(geom: dict[str, Any], label: str) -> None:
    for tid, g in geom.items():
        check(not g.get("missing"), f"{label} {tid}: card rendered: {g}")
        check(g["hasLine"], f"{label} {tid}: has .card-assignee line: {g}")
        check(g["cardLeft"] >= g["colLeft"] - 0.5 and g["cardRight"] <= g["colRight"] + 0.5,
              f"{label} {tid}: card stays inside column: {g}")
        check(g["lineLeft"] >= g["cardLeft"] - 0.5 and g["lineRight"] <= g["cardRight"] + 0.5,
              f"{label} {tid}: .card-assignee stays inside card: {g}")
        check(g["valLeft"] >= g["cardLeft"] - 0.5 and g["valRight"] <= g["cardRight"] + 0.5,
              f"{label} {tid}: .card-assignee-value stays inside card: {g}")
        check(g["valWidth"] > 0 and g["valHeight"] > 0,
              f"{label} {tid}: .card-assignee-value has visible size: {g}")
        check(g["valScrollW"] <= g["valClientW"] + 1,
              f"{label} {tid}: .card-assignee-value wraps without horizontal clipping: {g}")


def main() -> int:
    if len(sys.argv) == 3 and sys.argv[1] == "--scenario":
        print(json.dumps(scenario(Path(sys.argv[2]))))
        return 0

    # Before-run on main: audit cards show no assignee, and custom stage names fail.
    with tempfile.TemporaryDirectory(prefix="syrd1013-before.") as tmp:
        before = run(tree_at(BEFORE, Path(tmp) / "before"))
    before_std = values_map(before["standard_cards"])
    before_custom = values_map(before["custom_cards"])
    check(before_std["SYRD-4"] == ["App"] and before_std["SYRD-7"] == [] and before_std["SYRD-8"] == [],
          f"main: only in_progress shows assignee; audit cards show none: {before_std}")
    check(before_custom["CUS-2"] == [] and before_custom["CUS-3"] == [] and before_custom["CUS-7"] == ["Director"],
          f"main: hardcoded 'in_progress' literal misses renamed stages and hits decoy: {before_custom}")

    # Candidate run on this tree.
    after = run(ROOT)

    # 1. Standard declared workflow
    std_cards = after["standard_cards"]
    std_vals = values_map(std_cards)
    expected_std = {
        "SYRD-1": [],
        "SYRD-2": [],
        "SYRD-3": [],
        "SYRD-4": ["App"],
        "SYRD-5": [],
        "SYRD-6": [],  # multi-owner inspection review stage: excluded by narrowed scope
        "SYRD-7": ["Audit2"],
        "SYRD-8": ["Auditor-12"],
        "SYRD-9": [LONG_AUDITOR[:1].upper() + LONG_AUDITOR[1:]],
        "SYRD-10": [],
        "SYRD-11": [],
        "SYRD-12": [],
        "SYRD-13": [],  # after audit (audit_signoff=True in director_review): none
        "SYRD-14": [],
        "SYRD-15": [],
    }
    check(std_vals == expected_std, f"standard declared workflow card assignees: got {std_vals}, want {expected_std}")
    for tid in ("SYRD-4", "SYRD-7", "SYRD-8", "SYRD-9"):
        entry = std_cards[tid][0]
        check(entry["labels"] == 0 and entry["text"] == entry["value"],
              f"{tid}: renders value only (no .card-assignee-label): {entry}")

    # 2. Custom stage names + decoys (no stage-name literals)
    custom_vals = values_map(after["custom_cards"])
    expected_custom = {
        "CUS-1": [],
        "CUS-2": ["Impl-2"],      # renamed implementation stage
        "CUS-3": ["Auditor-2"],   # renamed audit stage (gate=needs_audit, signoff=audit_signoff)
        "CUS-4": ["Audit2"],      # unskippable audit stage (gate=None, signoff=audit_signoff)
        "CUS-5": ["Audit2"],      # gated audit stage with no signoff (gate=needs_audit, signoff=None)
        "CUS-6": [],              # decoy literally named 'audit' (inspection review)
        "CUS-7": [],              # decoy literally named 'in_progress' (system stage)
        "CUS-8": [],              # decoy kind=system with gate=needs_audit
        "CUS-9": [],              # decoy kind=system with signoff=audit_signoff
        "CUS-10": [],             # blank assignee in audit stage renders no empty line
        "CUS-11": [],             # closing review stage
    }
    check(custom_vals == expected_custom,
          f"custom stage-name workflow card assignees: got {custom_vals}, want {expected_custom}")

    # 3. Legacy board (no workflow document)
    legacy_vals = values_map(after["legacy_cards"])
    expected_legacy = {
        "LEG-1": [],
        "LEG-2": ["Ops"],
        "LEG-3": [],
        "LEG-4": ["Audit2"],
        "LEG-5": [],
        "LEG-6": [],
    }
    check(legacy_vals == expected_legacy,
          f"legacy board card assignees: got {legacy_vals}, want {expected_legacy}")

    # 4. Layout & containment across desktop 2560x1440 @ 1.5x, 1280px, and breakpoints
    for key in ("geom_2560_1_5x", "geom_1280", "geom_981", "geom_980", "geom_901", "geom_900"):
        assert_contained(after[key], key)

    print(f"board_card_auditor_browser_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
