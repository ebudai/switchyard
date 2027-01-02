#!/usr/bin/env python3
"""SYRD-1030: dedicated Planner role for the plan gate.

Covers:
1. `plan_gate.with_plan_gate(..., planner=...)`: dedicated `planner` role (`kind: "draft"`, `additional_kinds:
   ["implementer"]`, `routing_scope: {"flag": "plan_change"}`, persistent, display slot or detached, onboarding
   prompt, no `request_publication`), `without_plan_gate` retiring the Planner (keeping `additional_kinds` for
   historical ticket attribution), re-enabling a retired Planner, and `validate_plan_gate` refusals.
2. Composition with Router, documentation gate (Librarian), research stage (Researcher), Publisher, and ephemeral
   benches (`ephemeral_benches.enable` before AND after Planner, plus `ephemeral_benches.disable`), proving benches
   neither copy nor deactivate Planner, Planner never enters `pull_claimant_pool` or `claim`, and persistent `main`
   owning the plan is still refused by benches.
3. `switchyard new` onboarding (`plan_onboarding`): menu offers `planner`, guided runtime/model/effort pick
   (including `agy` skipping effort), `split_role_plan`, `artifact_plan` (valid + refusals), `summary_line` with
   display slot and 6-slot background fallback, `with_planner_cli`/`settled`/`record_plan_choice`, `record_planner_runtime`,
   `new_project_workflow.preflight` + `compose` (surviving preview with Router + Librarian + Researcher + benches),
   and `runtime_projection` keeping `project.plan` in sync on `set-role-runtime`.
4. PostgreSQL validator (`validate_declared_workflow` on both fresh `schema.sql` and migrated boards), live migrated
   board flow moving the plan from `main` to `planner` (preserving approved plan and deliverables, routing plan
   tickets to `planner`, Router refusing non-plan tickets to `planner`, and `disable` retiring `planner`), and
   `ticket-board-workflow enable-plan-gate --owner planner --runtime <cli>` / `switchyard plan-gate` against a real
   board and projection (including retired-entry runtime change resetting stale model/effort).
5. Onboarding docs (`switchyard-plan-guide.md`, `switchyard-director-guide.md`, `team-launcher.md`, `--help`).
"""

from __future__ import annotations

import contextlib
import copy
import importlib
import io
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

from tmux_bus_isolation import isolate_tmux_bus  # noqa: E402

isolate_tmux_bus()

from documentation_gate_board_test import Store, example, short  # noqa: E402
from router_role_board_test import Board, create_roles_once, fixture, migrate, temporary_cluster  # noqa: E402
from scripts import ephemeral_benches as eb  # noqa: E402
from scripts import new_project_workflow  # noqa: E402
from scripts import plan_onboarding as onboarding  # noqa: E402
from scripts import runtime_projection  # noqa: E402
from scripts.new_project_selection import RoleSelection  # noqa: E402
from scripts.ticket_board import plan_gate as pg  # noqa: E402
from scripts.ticket_board import research_stage as rs  # noqa: E402
from scripts.ticket_board.documentation_gate import free_visible_slot, with_documentation_gate  # noqa: E402
from scripts.ticket_board.publisher_stage import with_publisher  # noqa: E402
from scripts.ticket_board.router_setup import with_router  # noqa: E402
from scripts.ticket_board.workflow_config import pull_claimant_pool, validate  # noqa: E402
import offline_model_list  # noqa: E402,F401  (no public model list is fetched, SYRD-1096)

CHECKS = 0
SHIPPED = json.loads((ROOT / "examples/workflows/inspection.json").read_text())
PLAN, LOG = pg.DEFAULT_FILE, pg.DEFAULT_DECISION_LOG


def check(condition: object, detail: str) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


def refusal(fn) -> str:
    try:
        fn()
    except (ValueError, SystemExit, eb.BenchRefusal) as exc:
        return str(exc)
    return ""


def must(fn, label: str):
    try:
        return fn()
    except Exception as exc:
        check(False, f"{label}: {exc}")


def role(doc: dict, name: str) -> dict | None:
    return next((r for r in doc["roles"] if r["name"] == name), None)


def impl_stage(doc: dict) -> dict:
    return next(s for s in doc["stages"] if s["kind"] == "implementation")


def test_planner_shape_retire_and_reenable() -> None:
    doc = must(lambda: pg.with_plan_gate(copy.deepcopy(SHIPPED),
                                         planner={"runtime": "claude", "template_role": "main", "slot": None},
                                         plan_file="plan/PLAN.md", decision_log="plan/DECISIONS.md", max_lines=900),
               "with_plan_gate declares Planner")
    planner = role(doc, "planner")
    impl = impl_stage(doc)
    check(planner is not None and planner["active"] is True and planner["kind"] == "draft",
          f"planner is an active draft role: {planner}")
    check(planner.get("additional_kinds") == ["implementer"] and planner.get("routing_scope") == {"flag": "plan_change"},
          f"planner implements and is scoped to plan_change: {planner}")
    check(planner["runtime"] == "claude" and planner["target"] == "cerulean-planner:0.0"
          and planner["slot"] is None and planner["serial"] is False and "ephemeral" not in planner
          and planner["presentation_label"] == "Planner" and "request_publication" not in planner["capabilities"]
          and bool(planner.get("onboarding_prompt")),
          f"planner fields match Designer path with prompt and persistent session: {planner}")
    check("planner" in impl["owners"], f"planner owns Implementation: {impl['owners']}")
    submit = next(t for t in doc["transitions"] if t["action"] == "submit_to_audit")
    check("planner" in submit["actors"], f"planner submits to audit: {submit['actors']}")
    check(doc["plan"] == {"owner": "planner", "file": "plan/PLAN.md", "decision_log": "plan/DECISIONS.md",
                          "max_lines": 900},
          f"plan policy names planner: {doc['plan']}")

    # Disabling retires the Planner while keeping additional_kinds for historical ticket attribution.
    off = must(lambda: pg.without_plan_gate(doc), "without_plan_gate retires Planner")
    retired = role(off, "planner")
    check("plan" not in off and "plan_change" not in off["flags"], "disable removes plan policy and flag")
    check(retired is not None and retired["active"] is False and "slot" not in retired
          and "routing_scope" not in retired and retired.get("additional_kinds") == ["implementer"],
          f"disable retires planner cleanly: {retired}")
    check("planner" not in impl_stage(off)["owners"], f"retired planner removed from impl owners: {impl_stage(off)['owners']}")
    check(all("planner" not in t["actors"] for t in off["transitions"]),
          "retired planner removed from all transition actors")

    # Re-enabling turns the retired Planner back on cleanly.
    again = pg.with_plan_gate(off, planner={"runtime": "codex", "slot": None})
    reborn = role(again, "planner")
    check(reborn is not None and reborn["active"] is True and reborn["runtime"] == "codex"
          and reborn["slot"] is None and reborn["routing_scope"] == {"flag": "plan_change"}
          and "planner" in impl_stage(again)["owners"],
          f"retired planner can be re-enabled on another runtime: {reborn}")

    # Refusals
    for kwargs, words in (
        ({}, "one of the three"),
        ({"owner": "main", "planner": {"runtime": "claude"}}, "one of the three"),
        ({"designer": {"runtime": "claude"}, "planner": {"runtime": "claude"}}, "one of the three"),
        ({"planner": {"runtime": "emacs"}}, "runtime must be one of"),
        ({"owner": "planner"}, "is not an active role"),
    ):
        said = refusal(lambda: pg.with_plan_gate(copy.deepcopy(SHIPPED), **kwargs))
        check(words in said, f"refused {kwargs}: {said}")

    # Validator refuses an active draft planner when plan gate is off or owned by another role.
    orphan = copy.deepcopy(doc)
    orphan.pop("plan")
    orphan["flags"].pop("plan_change")
    role(orphan, "planner").pop("routing_scope")
    check("active planner needs the plan gate" in refusal(lambda: validate(orphan)),
          "validator refuses active draft planner without plan gate")
    stolen = copy.deepcopy(doc)
    stolen["plan"]["owner"] = "main"
    check("active planner must own the plan" in refusal(lambda: validate(stolen)),
          "validator refuses active draft planner when another role owns the plan")


def test_planner_composes_with_router_docs_research_publisher_and_benches() -> None:
    base = with_publisher(rs.with_research_stage(
        with_documentation_gate(with_router(copy.deepcopy(SHIPPED), runtime="claude"),
                                librarian={"runtime": "claude"}),
        researcher={"runtime": "agy"}))
    # Order 1: Planner before ephemeral benches (the `switchyard new` order).
    planned = must(lambda: pg.with_plan_gate(base, planner={"runtime": "claude", "slot": None}),
                   "with_plan_gate composes over all optional stages")
    benched = eb.enable(planned, project="cerulean", concurrency=2)
    doc = must(lambda: validate(benched.document, project="cerulean"),
               "ephemeral benches compose over Planner + Librarian + Researcher + Router + Publisher")
    planner = role(doc, "planner")
    check(planner is not None and planner["active"] is True and planner["routing_scope"] == {"flag": "plan_change"},
          f"benches leave Planner active and scoped: {planner}")
    check("planner" in impl_stage(doc)["owners"] and "impl-1" in impl_stage(doc)["owners"]
          and "impl-2" in impl_stage(doc)["owners"] and "main" not in impl_stage(doc)["owners"],
          f"impl owners are planner + bench workers: {impl_stage(doc)['owners']}")
    check(pull_claimant_pool(doc) == ["impl-1", "impl-2"],
          f"Planner never enters pull_claimant_pool: {pull_claimant_pool(doc)}")
    claim = next(t for t in doc["transitions"] if t["action"] == "claim")
    check("planner" not in claim["actors"], f"Planner is not a pull claimant: {claim['actors']}")
    kick = next(t for t in doc["transitions"] if t["action"] == "implementer_kick_back")
    check(sorted(kick["actors"]) == sorted(impl_stage(doc)["owners"]),
          f"implementer_kick_back matches impl owners: {kick['actors']}")

    # Disabling benches restores persistent implementers while keeping Planner active.
    unbenched = validate(eb.disable(doc, benched.snapshot).document, project="cerulean")
    check(role(unbenched, "planner")["active"] is True and "planner" in impl_stage(unbenched)["owners"]
          and "main" in impl_stage(unbenched)["owners"],
          f"benches disable keeps Planner active alongside restored implementers: {impl_stage(unbenched)['owners']}")

    # Order 2: Ephemeral benches already on, then Planner enabled (existing bench project).
    benched_first = eb.enable(copy.deepcopy(base), project="cerulean", concurrency=2)
    with_planner = pg.with_plan_gate(benched_first.document, planner={"runtime": "claude", "slot": 4})
    doc2 = validate(with_planner, project="cerulean")
    claim2 = next(t for t in doc2["transitions"] if t["action"] == "claim")
    check("planner" in impl_stage(doc2)["owners"] and "planner" not in claim2["actors"]
          and pull_claimant_pool(doc2) == ["impl-1", "impl-2"],
          f"Planner added on top of benches stays out of claim/pool: {impl_stage(doc2)['owners']} {claim2['actors']}")
    # And disabling plan gate on a bench project retires Planner while keeping benches intact.
    off2 = pg.without_plan_gate(doc2)
    check(role(off2, "planner")["active"] is False and impl_stage(off2)["owners"] == ["impl-1", "impl-2"]
          and eb.is_enabled(off2),
          f"disable retires Planner without disturbing benches: {impl_stage(off2)['owners']}")

    # Contrast: persistent `main` owning the plan is refused by benches before producing an invalid doc (SYRD-1040).
    main_planned = pg.with_plan_gate(copy.deepcopy(SHIPPED), owner="main")
    why_main = refusal(lambda: eb.enable(main_planned, project="cerulean", concurrency=1))
    check("plan gate" in why_main and "main" in why_main and "Planner" in why_main,
          f"persistent implementer plan owner is refused under benches pointing to Planner: {why_main!r}")


def test_switchyard_new_onboarding_preview_and_projection() -> None:
    from scripts import team_launcher as launcher
    from scripts.project_design_payload import project_design_artifact_payload
    from documentation_gate_command_test import dataclass_replace, sample_artifact

    # Menu offers planner after existing owners, default stays off.
    field = onboarding.plan_field(["main", "ops"])
    check([c.value for c in field.choices] == ["off", "owner:main", "owner:ops", "planner"]
          and field.default == "off", f"plan_field choices: {[c.value for c in field.choices]}")

    # Guided prompt choosing planner walks model (which decides the runtime) -> effort (claude), or none (agy).
    out: list[str] = []
    answers = iter(["4", "1", "2"])  # 4=planner, 1=Claude Opus 5.6, 2=medium
    picked = onboarding.prompt_plan(["main", "ops"], input_func=lambda _p: next(answers), print_func=out.append)
    check(picked == RoleSelection("planner", "claude", "claude-opus-5-6", "medium"),
          f"prompt_plan picks Planner with the row's runtime, its model and effort: {picked}")

    answers_agy = iter(["4", "Gemini Neon", ""])  # 4=planner, agy family row, Enter=medium effort
    picked_agy = onboarding.prompt_plan(["main", "ops"], input_func=lambda _p: next(answers_agy), print_func=out.append)
    check(picked_agy == RoleSelection("planner", "agy", "gemini-4-neon-medium", ""),
          f"prompt_plan delay-selects effort on agy and takes Neon Medium: {picked_agy}")

    check("which the Planner needs" in refusal(
        lambda: onboarding.prompt_plan(["main", "planner"], input_func=lambda _p: "4", print_func=out.append)),
        "refuses Planner when an implementer is already named planner")

    # split_role_plan extracts Planner record and leaves regular roles.
    base_plan = [RoleSelection("director", "claude"), RoleSelection("main", "codex")]
    roles, record = onboarding.split_role_plan([*base_plan, picked])
    check(roles == tuple(base_plan)
          and record == (("owner", "planner"), ("runtime", "claude"), ("model", "claude-opus-5-6"), ("effort", "medium")),
          f"split_role_plan extracts Planner record: {record}")
    check(onboarding.is_planner(record) and not onboarding.is_planner((("owner", "main"),)),
          "is_planner distinguishes Planner from existing owner")

    # Artifact parsing & payload round-trip.
    path = Path("/x/p.project.json")
    parsed = onboarding.artifact_plan(
        {"owner": "planner", "runtime": "claude", "model": "claude-opus-5-5", "effort": "high"},
        path=path, owners=["main", "ops"], role_names=["director", "audit", "main", "ops"])
    check(parsed == (("owner", "planner"), ("runtime", "claude"), ("model", "claude-opus-5-5"), ("effort", "high")),
          f"artifact_plan parses Planner: {parsed}")
    payload = project_design_artifact_payload(dataclass_replace(sample_artifact(), plan=parsed))
    check(payload["project"]["plan"] == {"owner": "planner", "runtime": "claude", "model": "claude-opus-5-5",
                                         "effort": "high"},
          f"artifact payload preserves Planner record: {payload['project'].get('plan')}")

    for bad_raw, words in (
        ({"owner": "planner"}, "needs a runtime"),
        ({"owner": "main", "runtime": "claude"}, "only a Planner takes"),
        ({"owner": "off", "runtime": "claude"}, "remove them"),
        ({"owner": "planner", "runtime": "agy", "effort": "high"}, "does not take"),
        ({"owner": "planner", "runtime": "agy", "model": "gemini-4-hydrogen-high"}, "retired"),
    ):
        said = refusal(lambda: onboarding.artifact_plan(bad_raw, path=path, owners=["main", "ops"],
                                                        role_names=["director", "audit", "main", "ops"]))
        check(words in said, f"artifact_plan refuses {bad_raw!r}: {said}")
    check("which the Planner needs" in refusal(
        lambda: onboarding.artifact_plan({"owner": "planner", "runtime": "claude"}, path=path,
                                         owners=["main", "ops"], role_names=["director", "planner", "main", "ops"])),
        "artifact_plan refuses Planner colliding with an existing role")

    # Summary line and display slot calculation (visible slot vs detached when 6 slots full).
    five_roles = (("director", "claude"), ("audit", "claude"), ("main", "codex"), ("ops", "codex"))
    check(onboarding.planner_slot(five_roles) == 4
          and onboarding.planner_slot(five_roles, (("gate", "librarian"),), (("stage", "researcher"),)) is None,
          "planner_slot picks next free slot and None when all 6 are taken")
    check("display slot 4" in onboarding.summary_line(record, slot=4, project="demo")
          and "background" in onboarding.summary_line(record, slot=None, project="demo")
          and "switchyard attach demo planner" in onboarding.summary_line(record, slot=None, project="demo"),
          "summary_line reports display slot or background attach")

    # CLI gate settlement (switching Planner runtime from claude -> agy drops model & effort) + artifact writeback.
    with_cli = onboarding.with_planner_cli(five_roles, record)
    check(("planner", "claude") in with_cli, f"with_planner_cli appends Planner runtime: {with_cli}")
    switched_clis = (*five_roles, ("planner", "agy"))
    notices: list[str] = []
    after_roles, settled_plan = onboarding.settled(switched_clis, record, print_func=notices.append)
    check(after_roles == five_roles and settled_plan == (("owner", "planner"), ("runtime", "agy"))
          and any("now runs on agy" in line for line in notices),
          f"settled drops old model & effort on runtime switch: {settled_plan} {notices}")

    with tempfile.TemporaryDirectory(prefix="syrd1030-onboard.") as tmp:
        tmp_path = Path(tmp)
        art = tmp_path / "demo.project.json"
        art.write_text(json.dumps({"project": {"plan": dict(record)}}, indent=2) + "\n")
        onboarding.record_plan_choice(art, settled_plan)
        check(json.loads(art.read_text())["project"]["plan"] == {"owner": "planner", "runtime": "agy"},
              "record_plan_choice updates artifact after CLI settlement")

        # Preview / preflight: Planner composes with Router + Librarian + Researcher + ephemeral benches!
        composed = new_project_workflow.preflight(
            project="v2demo", project_name="V2 Demo", owner_user="v2demo-agent", repository=tmp_path,
            implementer_roles=("main", "ops"), include_designer=False, include_audit=True, audit_roles=("audit",),
            role_clis=five_roles,
            router=(("runtime", "claude"), ("model", "claude-haiku-5-5"), ("effort", "high")),
            documentation=(("gate", "librarian"), ("runtime", "claude")),
            research=(("stage", "researcher"), ("runtime", "agy")),
            plan_gate=record,
            benches=(("concurrency", "2"),),
        )
        wf = composed.workflow
        check(wf["plan"]["owner"] == "planner" and role(wf, "planner")["active"] is True
              and eb.is_enabled(wf) and pull_claimant_pool(wf) == ["impl-1", "impl-2"]
              and "planner" in impl_stage(wf)["owners"],
              f"switchyard new preflight composes Planner + Router + Librarian + Researcher + benches: {wf['plan']}")

        # record_planner_runtime writes Planner's own model/effort onto its projected launcher entry.
        cfg_path = tmp_path / "v2demo.json"
        cfg_path.write_text(json.dumps({
            "project": "v2demo",
            "roles": [{"role": "planner", "cli": ["claude"], "model": "template-model", "effort": "low"}],
        }, indent=2) + "\n")
        onboarding.record_planner_runtime(cfg_path, plan=record)
        entry = json.loads(cfg_path.read_text())["roles"][0]
        check(entry["model"] == "claude-opus-5-6" and entry["effort"] == "medium",
              f"record_planner_runtime applies Planner's own model and effort: {entry}")

        # runtime_projection keeps project.plan in sync when set-role-runtime changes Planner's model/runtime.
        proj_dir = tmp_path / ".switchyard" / "provision"
        proj_dir.mkdir(parents=True)
        p_art = tmp_path / ".switchyard" / "v2demo.project.json"
        p_art.write_text(json.dumps({"project": {"slug": "v2demo", "plan": dict(record)}}, indent=2) + "\n")
        p_cfg = proj_dir / "v2demo.json"
        raw_cfg = {"project": "v2demo", "roles": [{"role": "planner", "cli": ["agy"], "model": "gemini-4-neon-high"}]}
        updates = runtime_projection.artifact_role_records(p_cfg, raw_cfg, role_name="planner", runtime="agy")
        check(p_art in updates
              and json.loads(updates[p_art])["project"]["plan"] == {
                  "owner": "planner", "runtime": "agy", "model": "gemini-4-neon-high"},
              f"runtime_projection updates project.plan on set-role-runtime: {updates}")


def test_new_project_command_and_accounts_wire_planner() -> None:
    """P3: real `new_project_command` calls `record_planner_runtime`, and real `_prepare_new_project_accounts` calls
    `record_plan_choice` on `--from` when P1 switched the Planner's runtime."""
    from types import SimpleNamespace
    from unittest import mock
    from scripts import new_project_command, new_project_phases, team_launcher as launcher

    with tempfile.TemporaryDirectory(prefix="syrd1030-p3.") as tmp:
        tmp_path = Path(tmp)
        repo = tmp_path / "repo"
        repo.mkdir()
        (repo / ".git").mkdir()
        design_doc = repo / "PROJECT_DESIGN.md"
        design_doc.write_text("# plnew\n")
        art = repo / ".switchyard" / "plnew.project.json"
        art.parent.mkdir(parents=True)
        owner = launcher.current_user_name()
        art_payload = {
            "schema": launcher.PROJECT_DESIGN_ARTIFACT_SCHEMA,
            "design_document": str(design_doc),
            "project": {
                "slug": "plnew", "name": "Planner New", "ticket_prefix": "PLN", "owner_user": owner,
                "repository": str(repo), "roles": ["main", "ops"], "audit_roles": ["audit"],
                "include_designer": False, "include_audit": True,
                "role_clis": {"director": "claude", "audit": "claude", "main": "codex", "ops": "codex"},
                "role_models": {"main": "gpt-5.6-sol", "ops": "gpt-5.5"},
                "role_efforts": {"main": "high"},
                "plan": {"owner": "planner", "runtime": "claude", "model": "claude-opus-5-5", "effort": "medium"},
            },
        }
        art.write_text(json.dumps(art_payload, indent=2) + "\n")
        out_dir = tmp_path / "out"
        # 1. new_project_command dry-run must project Planner with its own model/effort, not main's codex model.
        with mock.patch.object(launcher, "precheck_new_project", lambda *a, **k: None), \
             mock.patch.object(launcher, "role_isolation_gaps", lambda *a, **k: ()):
            rc = new_project_command.new_project_command(
                "plnew", from_artifact=art, output_dir=out_dir, owner_home=tmp_path,
                execute=False, port_in_use=lambda _p: False, socket_exists=lambda _p: False,
                role_models={"main": "gpt-5.6-sol", "ops": "gpt-5.5"}, role_efforts={"main": "high"},
                print_func=lambda _s: None,
            )
        cfg = json.loads((out_dir / "plnew.json").read_text())
        planner_entry = next((r for r in cfg["roles"] if r["role"] == "planner"), None)
        check(rc == 0 and planner_entry is not None and planner_entry["cli"] == ["claude"]
              and planner_entry.get("model") == "claude-opus-5-5" and planner_entry.get("effort") == "medium",
              f"new_project_command records Planner's own model/effort: rc={rc} entry={planner_entry}")

        # 2. _prepare_new_project_accounts on --from must write back a P1-settled Planner runtime into the artifact.
        settled_plan = (("owner", "planner"), ("runtime", "agy"))
        noop = lambda *a, **k: SimpleNamespace(returncode=0, created=False, shell_path="/bin/bash")  # noqa: E731
        with mock.patch.object(launcher, "_ensure_board_service_user", noop), \
             mock.patch.object(launcher, "_ensure_board_service_peer_auth", noop), \
             mock.patch.object(launcher, "_ensure_owner_user_and_project_dir", noop), \
             mock.patch.object(launcher, "verify_agent_clis_for_owner", noop), \
             mock.patch.object(launcher, "_write_switchyard_onboarding_files", noop), \
             mock.patch.object(launcher, "_chown_switchyard_project_files", noop), \
             mock.patch.object(launcher, "_install_switchyard_onboarding_docs", noop), \
             mock.patch.object(launcher, "_ensure_project_git_repository", lambda *a, **k: False):
            new_project_phases._prepare_new_project_accounts(
                from_artifact=art, output_dir=tmp_path / "prov", home_base=tmp_path, git_init=True,
                print_func=lambda _s: None, agy_source_origin="unset", artifact_path=art,
                design_document=design_doc, director_onboarding=art.parent / "director.md",
                include_audit=True, include_designer=False, owner_shell="bash", owner_user=owner,
                project_dir=repo, resolved_agy_credential_source="", resolved_project_name="Planner New",
                resolved_slug="plnew", runner=noop, selected_audit_roles=("audit",),
                selected_desktop_policy={"mode": "headless"}, selected_implementer_roles=("main", "ops"),
                selected_benches=(), selected_role_efforts={}, selected_role_models={}, selected_commercial=True,
                stages=SimpleNamespace(begin=lambda _n: None), effective_source_repo=ROOT,
                precheck_plan=SimpleNamespace(service_user="svc"),
                selected_role_clis=(("director", "claude"), ("audit", "claude"), ("main", "codex"), ("ops", "codex")),
                selected_router=(), selected_documentation=(), selected_research=(), selected_plan=settled_plan, selected_detective=(),
                worktree_branch="main",
            )
        updated_plan = json.loads(art.read_text())["project"].get("plan")
        check(updated_plan == {"owner": "planner", "runtime": "agy"},
              f"_prepare_new_project_accounts writes settled Planner runtime back to artifact: {updated_plan}")


def test_docs_describe_planner_and_migration() -> None:
    plan_guide = " ".join((ROOT / "docs/onboarding/switchyard-plan-guide.md").read_text().split())
    for words in ("Planner", "Moving the plan from an implementer to a Planner",
                  "enable --owner planner --runtime", "ephemeral benches"):
        check(words in plan_guide, f"plan guide mentions {words!r}")
    director_guide = " ".join((ROOT / "docs/onboarding/switchyard-director-guide.md").read_text().split())
    for words in ("enable --owner planner --runtime", "move the plan from an implementer to a Planner"):
        check(words in director_guide, f"Director guide mentions {words!r}")
    launcher_doc = " ".join((ROOT / "docs/team-launcher.md").read_text().split())
    check("dedicated **Planner**" in launcher_doc and "Ephemeral benches neither copy nor deactivate a Planner" in launcher_doc,
          "team-launcher.md documents Planner and benches compatibility")


def sql_and_live_board(cluster) -> None:
    # 1. SQL validator accepts Planner alone, with all optional stages + benches, and disabled (retired).
    full = with_publisher(rs.with_research_stage(
        with_documentation_gate(with_router(copy.deepcopy(SHIPPED), runtime="claude"),
                                librarian={"runtime": "claude"}),
        researcher={"runtime": "agy"}))
    planned = pg.with_plan_gate(full, planner={"runtime": "claude", "slot": None})
    benched = eb.enable(planned, project="cerulean", concurrency=2).document
    disabled = pg.without_plan_gate(planned)
    docs = {"planner": pg.with_plan_gate(copy.deepcopy(SHIPPED), planner={"runtime": "claude"}),
            "planner+all+benches": benched,
            "planner retired": disabled}
    admin = fixture.conninfo(cluster.socket_dir, cluster.port, "syrd1030_val")
    fixture.run(["createdb", "-h", str(cluster.socket_dir), "-p", str(cluster.port), "-U", "postgres", "syrd1030_val"])
    fixture.psql(admin, (ROOT / "scripts/ticket_board/schema.sql").read_text())
    create_roles_once(admin)
    fixture.psql(admin, (ROOT / "scripts/ticket_board/rbac.sql").read_text())
    for what, doc in docs.items():
        done = subprocess.run(["psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "-v", f"doc={json.dumps(doc)}", "-d", admin],
                              input="SELECT ticket_board.validate_declared_workflow(:'doc'::jsonb);\n",
                              capture_output=True, text=True)
        check(done.returncode == 0, f"SQL validator accepts {what}: {done.stderr[-400:]}")

    # 2. Live board: move plan ownership from `main` to `planner`, preserving approved plan & deliverables;
    #    Router scopes `planner` to plan tickets; request_scope_change opens for `planner`; disable retires `planner`.
    with tempfile.TemporaryDirectory(prefix="syrd1030-live.") as tmp:
        tmp_path = Path(tmp)
        store = Store(tmp_path / "cache")
        base_sha = store.commit([], {"README.md": "project\n"}, "base")
        store.publish("main", base_sha)
        doc_main = pg.with_plan_gate(with_router(example(), runtime="claude"), owner="main")
        board = Board(cluster, "syrd1030_move", doc_main)
        try:
            board.app.commit_git_dirs = (store.path,)
            board.app.commit_git_dir = store.path
            # Approve initial plan owned by `main`.
            fixture.seed_postgres_ticket(board.admin, "PGU-10", title="Initial plan", state="analysis", assignee="director")
            check(short(board.act("PGU-10", "set_workflow_flags", "director",
                                  plan_change=True, needs_user_signoff=True, needs_audit=True)) == "ok",
                  "PGU-10 flagged as plan ticket")
            check(short(board.act("PGU-10", "route", "director", assignee="main")) == "ok", "PGU-10 routed to main")
            m1 = [{"id": "M1", "title": "Core", "detailed": True,
                   "deliverables": [{"id": "D1.1", "title": "Planner"}]}]
            plan_sha = store.commit([base_sha], {PLAN: "# Plan\n\n```plan-index\n" + json.dumps({"milestones": m1}) + "\n```\n"},
                                    "PGU-10: plan")
            store.publish("roles/main/pgu-10", plan_sha)
            check(short(board.act("PGU-10", "submit_to_audit", "main", commit_hash=plan_sha)) == "ok", "main submits plan")
            check(short(board.act("PGU-10", "audit_sign_off", "audit")) == "ok", "audit signs plan")
            check(short(board.act("PGU-10", "set_uat_instructions", "director",
                                  do_this="Review plan.", you_should_see="Valid M1.")) == "ok", "UAT instructions set")
            check(short(board.act("PGU-10", "director_dat_sign_off", "director")) == "ok", "director DAT signoff")
            check(short(board.act("PGU-10", "relay_user_sign_off", "director",
                                  commit_hash=plan_sha, reason="User accepted M1.")) == "ok", "user accepts plan")
            check(short(board.act("PGU-10", "mark_done", "director", commit_hash=plan_sha)) == "ok", "plan approved")

            # Seed an ordinary ticket serving D1.1.
            fixture.seed_postgres_ticket(board.admin, "PGU-11", title="Build thing", state="analysis", assignee="director")
            check(short(board.act("PGU-11", "set_ticket_deliverable", "director", deliverable="D1.1")) == "ok",
                  "PGU-11 assigned deliverable D1.1")

            # Move ownership from `main` to `planner`: disable, then enable with Planner.
            rev = board.app.workflow_document()["revision"]
            off_doc = pg.without_plan_gate(board.app.workflow_configuration())
            board.app.apply_workflow(off_doc, expected_revision=rev, dry_run=False, caller_role="director")
            rev = board.app.workflow_document()["revision"]
            planner_doc = pg.with_plan_gate(
                board.app.workflow_configuration(),
                planner={"runtime": "claude", "slot": free_visible_slot(board.app.workflow_configuration())})
            board.app.apply_workflow(planner_doc, expected_revision=rev, dry_run=False, caller_role="director")

            # Approved plan and PGU-11's deliverable survived the move.
            check(board.sql("SELECT deliverable FROM ticket_board.ticket_deliverables WHERE ticket_id = 'PGU-11';") == "D1.1",
                  "PGU-11 keeps its deliverable across main -> planner move")
            check(board.sql("SELECT commit_hash FROM ticket_board.plan_approvals ORDER BY id DESC LIMIT 1;") == plan_sha,
                  "approved plan commit survives main -> planner move")

            # Router refuses routing a non-plan ticket to `planner`.
            check(short(board.act("PGU-11", "route", "director", assignee="router")) == "ok", "PGU-11 sent to router")
            routing_rev = board.app.get_ticket("PGU-11")["routing"]["revision"]
            refused_router = short(board.act("PGU-11", "router_assign", "router", assignee="planner", revision=routing_rev))
            check("plan_change" in refused_router, f"Router refuses non-plan ticket to planner: {refused_router}")
            check(short(board.act("PGU-11", "router_assign", "router", assignee="main", revision=routing_rev)) == "ok",
                  "Router assigns ordinary ticket to main")

            # request_scope_change opens a plan ticket assigned to `planner`.
            fixture.seed_postgres_ticket(board.admin, "PGU-12", title="New scope", state="analysis", assignee="director")
            said_sc = short(board.act("PGU-12", "request_scope_change", "director", reason="Need D1.2"))
            plan_id = board.sql("SELECT id FROM ticket_board.tickets WHERE workflow_flags->>'plan_change' = 'true' "
                                "AND state NOT IN ('done', 'cancelled') ORDER BY ticket_number DESC LIMIT 1;")
            check(said_sc == "ok" and bool(plan_id) and board.where(plan_id) == ["in_progress", "planner"],
                  f"scope change opens plan ticket for planner: {said_sc} -> {plan_id} {board.where(plan_id) if plan_id else None}")

            # Close/cancel the plan ticket, then disable retires planner on the live board.
            check(short(board.act(plan_id, "cancel", "director")) == "ok", "plan ticket cancelled")
            rev = board.app.workflow_document()["revision"]
            retired_doc = pg.without_plan_gate(board.app.workflow_configuration())
            board.app.apply_workflow(retired_doc, expected_revision=rev, dry_run=False, caller_role="director")
            check(role(board.app.workflow_configuration(), "planner")["active"] is False,
                  "disabling plan gate on live board retires planner")
        finally:
            board.close()


def command(cluster) -> None:
    from research_stage_test import CommandBoard
    import research_stage_test

    slug = "rsx1030"
    research_stage_test.SLUG = slug
    board = CommandBoard(cluster)
    try:
        launcher_dir = cluster.root / "launcher1030"
        launcher_dir.mkdir()
        project_dir = cluster.root / "project1030"
        (project_dir / "docs" / "onboarding").mkdir(parents=True)
        (cluster.root / f"{slug}.project.json").write_text(json.dumps({"project": {"repository": str(project_dir)}}))
        config_path = launcher_dir / f"{slug}.json"
        config_path.write_text(json.dumps({
            "project": slug, "layout": "layout.json", "board_url": board.base,
            "roles": [{"role": "main", "cli": ["codex"], "slot": 2, "model": "gpt-5.6-sol", "effort": "high"}],
            "worktree_base": str(cluster.root / "worktrees1030"), "repository": str(project_dir)}))
        os.environ["TICKET_BOARD_WRITE_TOKEN"] = board.server.write_token
        os.environ["TICKET_BOARD_CALLER_ROLE"] = "director"
        importlib.reload(importlib.import_module("scripts.ticket_board.write_client"))
        importlib.reload(importlib.import_module("scripts.workflow_manage"))
        launcher = importlib.import_module("scripts.team_launcher")
        previous = launcher.DEFAULT_CONFIG_DIR
        launcher.DEFAULT_CONFIG_DIR = launcher_dir
        try:
            def run(*args: str) -> tuple[object, str, str]:
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    try:
                        code = launcher.switchyard_main(["plan-gate", *args])
                    except SystemExit as exc:
                        code = exc.code
                    except Exception as exc:
                        code = f"{type(exc).__name__}: {exc}"
                return code, out.getvalue(), err.getvalue()

            stored = lambda: json.loads(board.sql("SELECT document FROM ticket_board.workflow_configuration WHERE singleton;"))  # noqa: E731

            # Refusals
            code, _, err = run(slug, "enable", "--owner", "planner")
            check(code != 0 and "needs --runtime" in err, f"--owner planner without --runtime refused: {err[-200:]}")
            code, _, err = run(slug, "enable", "--owner", "main", "--runtime", "claude")
            check(code != 0 and "--owner planner --runtime" in err, f"--owner main --runtime refused: {err[-200:]}")
            code, _, err = run(slug, "enable", "--owner", "planner", "--runtime", "agy", "--effort", "high")
            check(code != 0 and "takes no effort" in err, f"effort on agy refused: {err[-200:]}")

            # Dry-run, then apply: enable --owner planner --runtime claude --model claude-opus-5-5 --effort medium
            before = stored()
            code, out, err = run(slug, "enable", "--owner", "planner", "--runtime", "claude",
                                 "--model", "claude-opus-5-5", "--effort", "medium", "--dry-run")
            check(code == 0 and '"planner"' in out and stored() == before,
                  f"dry-run previews Planner without changing board: {code} {err[-200:]}")

            # First enable on a DIFFERENT CLI than template `main` (codex/gpt-5.6-sol) with no --model:
            # must NOT inherit codex's gpt-5.6-sol or effort onto claude!
            code, _, err = run(slug, "enable", "--owner", "planner", "--runtime", "claude")
            cfg = json.loads(config_path.read_text())
            entry = next((r for r in cfg["roles"] if r["role"] == "planner"), None)
            check(code == 0 and stored()["plan"]["owner"] == "planner" and entry is not None
                  and entry["cli"] == ["claude"] and "model" not in entry and "effort" not in entry,
                  f"first enable on claude leaves model/effort unset instead of codex template's: {code} {err[-200:]} {entry}")

            # Disable retires Planner into retired_workflow_roles.
            code, _, err = run(slug, "disable")
            cfg = json.loads(config_path.read_text())
            check(code == 0 and "plan" not in stored() and role(stored(), "planner")["active"] is False
                  and not any(r["role"] == "planner" for r in cfg["roles"])
                  and "planner" in cfg.get("retired_workflow_roles", {}),
                  f"disable retires Planner from active roles: {code} {err[-200:]}")

            # Re-enable on agy (different runtime from both retired claude AND template codex): model & effort unset!
            code, _, err = run(slug, "enable", "--owner", "planner", "--runtime", "agy")
            cfg = json.loads(config_path.read_text())
            entry = next((r for r in cfg["roles"] if r["role"] == "planner"), None)
            check(code == 0 and entry is not None and entry["cli"] == ["agy"]
                  and "model" not in entry and "effort" not in entry,
                  f"re-enabling retired Planner on agy drops stale models/effort: {code} {err[-200:]} {entry}")

            # Disable and re-enable on codex (SAME CLI as template `main`): inherits compatible codex model/effort.
            check(run(slug, "disable")[0] == 0, "disable before codex re-enable")
            code, _, err = run(slug, "enable", "--owner", "planner", "--runtime", "codex")
            entry = next((r for r in json.loads(config_path.read_text())["roles"] if r["role"] == "planner"), None)
            check(code == 0 and entry is not None and entry["cli"] == ["codex"]
                  and entry.get("model") == "gpt-5.6-sol" and entry.get("effort") == "high",
                  f"same-CLI enable on codex inherits template's codex model/effort: {code} {err[-200:]} {entry}")

            # Explicit --model and --effort on claude, then disable and re-enable on claude keeps its own settings.
            check(run(slug, "disable")[0] == 0, "disable before explicit claude enable")
            code, _, err = run(slug, "enable", "--owner", "planner", "--runtime", "claude",
                               "--model", "claude-opus-5-5", "--effort", "medium")
            entry = next((r for r in json.loads(config_path.read_text())["roles"] if r["role"] == "planner"), None)
            check(code == 0 and entry is not None and entry["cli"] == ["claude"]
                  and entry.get("model") == "claude-opus-5-5" and entry.get("effort") == "medium",
                  f"explicit --model/--effort on claude: {code} {err[-200:]} {entry}")
            check(run(slug, "disable")[0] == 0, "disable before same-runtime claude re-enable")
            code, _, err = run(slug, "enable", "--owner", "planner", "--runtime", "claude")
            entry = next((r for r in json.loads(config_path.read_text())["roles"] if r["role"] == "planner"), None)
            check(code == 0 and entry is not None and entry["cli"] == ["claude"]
                  and entry.get("model") == "claude-opus-5-5" and entry.get("effort") == "medium",
                  f"re-enabling retired Planner on same runtime keeps its model/effort: {code} {err[-200:]} {entry}")
        finally:
            launcher.DEFAULT_CONFIG_DIR = previous
            os.environ.pop("TICKET_BOARD_WRITE_TOKEN", None)
            os.environ.pop("TICKET_BOARD_CALLER_ROLE", None)
    finally:
        board.close()


def main() -> int:
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    for key in [k for k in os.environ if k.startswith(("TICKET_BOARD_", "PGU_TICKET_BOARD_", "DIRECTORCTL"))]:
        os.environ.pop(key)
    with temporary_cluster(prefix="syrd1030-", shutdown="immediate") as cluster:
        sql_and_live_board(cluster)
        command(cluster)
    print(f"plan_gate_planner_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
