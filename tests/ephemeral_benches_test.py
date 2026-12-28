#!/usr/bin/env python3
"""SYRD-915: ephemeral benches -- the composition, the choice at `switchyard new`, and `switchyard ephemeral`.

The real board's acceptance of every composed document, its claims and its own refusals are
ephemeral_benches_postgres_test.py. Here, with no board:
- **the composition:** N implementers and N auditors, ephemeral, on demand, copied from the roles they replace and
  owning their stages; pull scheduling with the bench as the claim's actors; the persistent implementers and auditor
  deactivated, never deleted; the Director, Router, Librarian and Inspector untouched; growing past the persistent
  template, shrinking from the top, and switching back restoring the document exactly;
- **the defaults:** off unless chosen, N=1 when on; `--concurrency` only with `--ephemeral`; an artifact's record;
  the composed workflow a new tenant declares;
- **the command:** a dry run changes nothing and says what would; held work stops the change and is named; `--wait`
  drains and waits, never applies while work is held, and gives up leaving nothing applied; the launcher config
  records the concurrency and what disable restores; new workers are prepared, auditors started, and retired roles'
  sessions stopped.
"""

from __future__ import annotations

import copy
import io
import json
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.dont_write_bytecode = True

from scripts import benches_onboarding, ephemeral_benches as benches, ephemeral_command  # noqa: E402
from scripts import switchyard_commands, switchyard_parsers  # noqa: E402
from scripts.ticket_board import workflow_config  # noqa: E402

EXAMPLE = ROOT / "examples" / "workflows" / "inspection.json"
PROJECT = "stellaris"
CHECKS = 0


def check(condition: object, detail: object) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


def document() -> dict:
    doc = json.loads(EXAMPLE.read_text())
    doc["project"] = PROJECT
    for role in doc["roles"]:
        if role.get("target"):
            role["target"] = role["target"].replace("cerulean-", f"{PROJECT}-", 1)
    return workflow_config.validate(doc, project=PROJECT)


def role(doc: dict, name: str) -> dict:
    return next(r for r in doc["roles"] if r["name"] == name)


def stage(doc: dict, name: str) -> dict:
    return next(s for s in doc["stages"] if s["name"] == name)


def valid(doc: dict, what: str) -> dict:
    """The board's validator on a composed document: a refusal is a failed check, never a crash."""
    try:
        return workflow_config.validate(doc, project=PROJECT)
    except ValueError as refusal:
        raise AssertionError(f"FAILED CHECK: {what} is a document the board accepts: {refusal}") from None


def refused(call) -> str:
    try:
        call()
    except benches.BenchRefusal as refusal:
        return str(refusal)
    return ""


# --- the composition ---------------------------------------------------------------------------------------------


def test_enable_declares_n_of_each_and_leaves_everyone_else() -> None:
    for n in (1, 3):
        before = document()
        composed = benches.enable(before, project=PROJECT, concurrency=n)
        after = valid(composed.document, "the composed document")
        impl, auditors = benches.members(after, "impl"), benches.members(after, "auditor")
        check(impl == [f"impl-{i}" for i in range(1, n + 1)] and auditors == [f"auditor-{i}" for i in range(1, n + 1)],
              f"N={n}: exactly N implementers and N auditors: {impl} {auditors}")
        for name in impl + auditors:
            worker = role(after, name)
            check(worker["ephemeral"] is True and worker["slot"] is None and worker["serial"] is True
                  and worker["target"] == f"{PROJECT}-{name}:0.0",
                  f"{name} is ephemeral (a cleared session per ticket), on demand (no slot), one ticket at a time, "
                  f"at its own address: {worker}")
        check(all(role(after, n_)["kind"] == "implementer" and role(after, n_)["runtime"] == role(before, "main")["runtime"]
                  for n_ in impl), "the implementers are copied from main: its kind and runtime")
        check(all(role(after, n_)["kind"] == "reviewer" and role(after, n_)["runtime"] == role(before, "audit")["runtime"]
                  for n_ in auditors), "the auditors are copied from audit, not the inspector")
        check(stage(after, "in_progress")["owners"] == impl and stage(after, "audit")["owners"] == auditors,
              "the benches own the implementation and audit stages, and nobody else does now")
        for name in ("main", "app", "ops", "audit"):
            kept = role(after, name)
            check(kept["active"] is False and kept["slot"] is None and kept["runtime"] == role(before, name)["runtime"]
                  and kept["target"] == role(before, name)["target"],
                  f"{name} is deactivated, not deleted: its name, runtime and target stay")
        for name in ("director", "inspector", "user", "designer"):
            same = {k: v for k, v in role(after, name).items() if k != "serial"}
            check(same == {k: v for k, v in role(before, name).items() if k != "serial"},
                  f"{name} is untouched (serial aside: a lane the bench feeds is ordered)")
        claim = next(t for t in after["transitions"] if t["action"] == "claim")
        check(claim["from"] == "ready" and claim["to"] == "in_progress" and claim["actors"] == impl,
              "any free bench implementer claims the next admitted ticket; no Router or Director picks one")
        check(after["scheduling"] == {"mode": "pull", "ready_stage": "ready", "release_after": "audit",
                                      "cohorts": [{"runtime": role(before, "main")["runtime"], "ceiling": n}]}
              and after["queue"] == {"stage": "ready", "assignee": "unassigned"},
              f"pull scheduling, admitted work waiting in ready: {after.get('scheduling')} {after.get('queue')}")
        admit = next(t for t in after["transitions"] if t["action"] == "admit")
        check(admit["actors"] == ["director"], "only the Director admits work")
        check(set(composed.snapshot["roles"]) == {"main", "app", "ops", "audit"}
              and composed.snapshot["roles"]["main"]["slot"] == role(before, "main")["slot"],
              f"the snapshot keeps what each replaced role owned, and its slot: {composed.snapshot['roles'].keys()}")
        check(composed.added == impl + auditors and composed.retiring == [], "the members to prepare, none to retire")


def test_a_role_that_does_more_than_the_bench_is_left_alone() -> None:
    before = document()
    stage(before, "audit")["owners"].append("inspector")  # as a new tenant's workflow has it: Inspector audits too
    before = valid(before, "the example with the Inspector also owning audit")
    after = valid(benches.enable(before, project=PROJECT, concurrency=1).document, "the composed document")
    check(role(after, "inspector")["active"] is True and "inspector" in stage(after, "audit")["owners"]
          and stage(after, "inspection")["owners"] == ["inspector"],
          "the Inspector, which owns its own stage as well as audit, stays active and an owner of both")
    check(role(after, "audit")["active"] is False, "audit, which owns only the audit stage, is replaced")
    for name in benches.members(after, "impl") + benches.members(after, "auditor"):
        check(len(role(after, name).get("onboarding_prompt", "")) > 100,
              f"{name} has its bench's remit, so the board will start it (SYRD-36)")
    check("auditors" in role(after, "auditor-1")["onboarding_prompt"]
          and "implementers" in role(after, "impl-1")["onboarding_prompt"], "each bench has its own remit")


def test_the_benches_copy_main_and_audit_by_name_whatever_their_order() -> None:
    """`--audit-role` is repeatable, so another reviewer may be listed before audit at the audit stage (Audit's
    reproduction: inspector, then audit). The auditors are still copied from audit, and the implementers from main."""
    import copy as _copy
    before = document()
    qa = {**_copy.deepcopy(role(before, "audit")), "name": "qa", "label": "QA", "runtime": "codex",
          "target": f"{PROJECT}-qa:0.0", "slot": None, "onboarding_prompt": "QA's own remit."}
    before["roles"].append(qa)
    stage(before, "audit")["owners"].insert(0, "qa")
    for transition in before["transitions"]:
        if "audit" in transition["actors"]:
            transition["actors"].insert(0, "qa")
    in_progress = stage(before, "in_progress")
    in_progress["owners"].remove("main")
    in_progress["owners"].append("main")  # main listed last among the implementers
    before = valid(before, "the example with qa listed before audit, and main after app and ops")
    composed = benches.enable(before, project=PROJECT, concurrency=2)
    after = valid(composed.document, "the composed document")
    check(role(after, "auditor-1")["runtime"] == role(before, "audit")["runtime"] != "codex"
          and role(after, "auditor-1")["onboarding_prompt"] != "QA's own remit.",
          f"the auditors are audit's copies, not qa's, though qa is listed first: {role(after, 'auditor-1')}")
    check(role(after, "impl-1")["runtime"] == role(before, "main")["runtime"] != role(before, "app")["runtime"],
          "the implementers are main's copies, though main is listed last")
    check(any("copied from audit" in c.detail for c in composed.changes)
          and any("copied from main" in c.detail for c in composed.changes),
          "the dry run names the role each bench is copied from")
    check(role(after, "qa")["active"] is False and role(after, "audit")["active"] is False,
          "both single-stage reviewers are replaced, and disable restores both")
    without = valid(benches.disable(after, composed.snapshot).document, "the restored document")
    check(role(without, "qa")["active"] is True and stage(without, "audit")["owners"][:2] == ["qa", "audit"],
          "restored, in their order")


def test_resize_grows_past_the_template_and_shrinks_from_the_top() -> None:
    on = benches.enable(document(), project=PROJECT, concurrency=1).document
    grown = benches.set_concurrency(on, 3, project=PROJECT)
    after = valid(grown.document, "the composed document")
    check(benches.members(after, "impl") == ["impl-1", "impl-2", "impl-3"] and grown.added
          == ["impl-2", "impl-3", "auditor-2", "auditor-3"],
          "growing copies a live member, since the persistent template is inactive now")
    check(role(after, "impl-3")["runtime"] == role(after, "impl-1")["runtime"]
          and next(t for t in after["transitions"] if t["action"] == "claim")["actors"] == ["impl-1", "impl-2", "impl-3"],
          "a new implementer can claim, like the others")
    check(after["scheduling"]["cohorts"] == [{"runtime": role(after, "impl-1")["runtime"], "ceiling": 3}],
          "the implementer cohort's ceiling follows the concurrency (and makes a worker drainable)")
    shrunk = benches.set_concurrency(after, 1, project=PROJECT)
    small = valid(shrunk.document, "the composed document")
    check(shrunk.retiring == ["impl-3", "impl-2", "auditor-3", "auditor-2"], f"from the top: {shrunk.retiring}")
    check(small["scheduling"]["cohorts"][0]["ceiling"] == 1, "and shrinks with it")
    check(role(small, "impl-3")["active"] is False and "impl-3" not in stage(small, "in_progress")["owners"],
          "a retired member keeps its name and stops owning work")
    regrown = benches.set_concurrency(small, 2, project=PROJECT)
    check(regrown.added == ["impl-4", "auditor-4"], f"a retired number is never reissued: {regrown.added}")
    check(benches.set_concurrency(small, 1, project=PROJECT).changes[0].subject == "benches",
          "the same size changes nothing")


def test_disable_restores_the_document_exactly() -> None:
    before = document()
    on = benches.enable(before, project=PROJECT, concurrency=2)
    resized = benches.set_concurrency(benches.set_concurrency(on.document, 3, project=PROJECT).document, 1,
                                      project=PROJECT).document
    back = valid(benches.disable(resized, on.snapshot).document, "the composed document")

    def shape(doc):
        persistent = [r for r in doc["roles"] if benches.worker_pool.member_index("impl", r["name"]) is None
                      and benches.worker_pool.member_index("auditor", r["name"]) is None]
        return (persistent, {s["name"]: s["owners"] for s in doc["stages"]},
                sorted((t["from"], t["to"], t["action"], tuple(sorted(t["actors"]))) for t in doc["transitions"]),
                doc.get("queue"), doc.get("scheduling"))
    check(shape(back)[:2] == shape(before)[:2], "every persistent role, its slot and serial flag, and every stage's "
                                                "owners are as before")
    check(shape(back)[2] == shape(before)[2], "every transition and its actors are as before")
    check(back.get("queue") == before.get("queue") and "scheduling" not in back
          and back.get("remove_stages") == ["ready"] and not any(s["name"] == "ready" for s in back["stages"]),
          "the queue is restored, pull scheduling is out, and the ready stage it added is named for removal")
    check(all(r["active"] is False for r in back["roles"] if r["name"].startswith(("impl-", "auditor-"))),
          "every bench member is retired, its name kept")
    again = benches.enable(back, project=PROJECT, concurrency=1)
    check("remove_stages" not in again.document and benches.members(again.document, "impl") == ["impl-4"],
          "switching to benches again works on the restored document")


def test_an_auditor_that_also_reviews_research_is_replaced_with_both_duties() -> None:
    """v2gap: `switchyard new` with the research stage and the benches refused, because the research stage's review
    belongs to audit's owner and the bench only replaced a reviewer owning `audit` alone."""
    from scripts.ticket_board.research_stage import REVIEW_STAGE, with_research_stage

    before = valid(with_research_stage(document(), researcher={"runtime": "agy", "template_role": "main",
                                                               "slot": None}), "the example with a Researcher")
    check(stage(before, REVIEW_STAGE)["owners"] == ["audit"], "the research review is audit's, as SYRD-842 makes it")
    try:
        on = benches.enable(before, project=PROJECT, concurrency=2)
    except benches.BenchRefusal as refusal:
        raise AssertionError(f"FAILED CHECK: the benches compose over the research stage: {refusal}") from None
    after = valid(on.document, "the benches over the research stage")
    check(stage(after, REVIEW_STAGE)["owners"] == ["auditor-1", "auditor-2"]
          and stage(after, "audit")["owners"] == ["auditor-1", "auditor-2"],
          f"the auditors take both reviews: {[(s['name'], s['owners']) for s in after['stages']]}")
    check(role(after, "audit")["active"] is False and set(on.snapshot["roles"]["audit"]["stages"])
          == {"audit", REVIEW_STAGE}, f"audit is deactivated and its restore names both: {on.snapshot['roles']}")
    research_moves = [t for t in after["transitions"] if t["from"] == REVIEW_STAGE and t["actors"] != ["director"]]
    check(research_moves and all(t["actors"] == ["auditor-1", "auditor-2"] for t in research_moves),
          f"the research review's sign-off and kick-back are the auditors': {research_moves}")
    back = valid(benches.disable(after, on.snapshot).document, "the restored document")
    check(stage(back, REVIEW_STAGE)["owners"] == ["audit"] and role(back, "audit")["active"] is True,
          "disable gives both reviews back to audit")
    other = copy.deepcopy(before)
    stage(other, "analysis")["owners"].append("audit")  # a reviewer that does more than review still stays
    check("no active reviewer owns audit" in refused(lambda: benches.enable(other, project=PROJECT)),
          "a reviewer owning any other stage is still not one the bench replaces")


def test_librarian_composes_with_benches_without_becoming_serial() -> None:
    """SYRD-1040 (1): the Librarian never holds a serial slot; serialise_review_lanes skips it so Librarian + benches
    composes, validates, and disables cleanly."""
    from scripts.ticket_board.documentation_gate import with_documentation_gate

    with_lib = valid(with_documentation_gate(document(), librarian={"runtime": "claude", "template_role": "main",
                                                                    "slot": None}), "with Librarian")
    on = benches.enable(with_lib, project=PROJECT, concurrency=2)
    after = valid(on.document, "Librarian + benches")
    check(role(after, "librarian")["serial"] is False and role(after, "librarian")["active"] is True
          and "librarian" not in (on.snapshot.get("serialised") or []),
          f"Librarian stays active and non-serial under benches: {role(after, 'librarian')} {on.snapshot}")
    back = valid(benches.disable(after, on.snapshot).document, "Librarian after benches disable")
    check(role(back, "librarian")["serial"] is False and role(back, "audit")["active"] is True,
          "disable restores audit and leaves Librarian non-serial")

    with_dir_gate = valid(with_documentation_gate(document()), "with Director documentation gate")
    valid(benches.enable(with_dir_gate, project=PROJECT, concurrency=1).document, "Director documentation gate + benches")


def test_implementer_owned_plan_and_research_refused_with_benches() -> None:
    """SYRD-1040 (2, 3): implementer-owned plan gate and implementer-owned research stage are refused with benches
    (pointing to the Planner / Researcher), both in enable() and at the switchyard new question."""
    from scripts import new_project_workflow, plan_onboarding, research_onboarding, role_plan_prompt, team_launcher
    from scripts.ticket_board.plan_gate import with_plan_gate
    from scripts.ticket_board.research_stage import with_research_stage

    # (2) Plan gate owned by an implementer vs Planner / designer.
    impl_plan = valid(with_plan_gate(document(), owner="main"), "main-owned plan")
    why_plan = refused(lambda: benches.enable(impl_plan, project=PROJECT, concurrency=1))
    check("plan gate" in why_plan and "main" in why_plan and "Planner" in why_plan,
          f"enable refuses implementer-owned plan pointing to Planner: {why_plan!r}")

    planner_plan = valid(with_plan_gate(document(), planner={"runtime": "claude", "template_role": "main",
                                                             "slot": None}), "Planner-owned plan")
    after_planner = valid(benches.enable(planner_plan, project=PROJECT, concurrency=2).document,
                          "Planner-owned plan + benches")
    check(role(after_planner, "planner")["active"] is True and after_planner["plan"]["owner"] == "planner"
          and benches.members(after_planner, "impl") == ["impl-1", "impl-2"],
          "Planner survives ephemeral benches")

    designer_plan = valid(with_plan_gate(document(), designer={"runtime": "claude", "template_role": "main",
                                                               "slot": None}), "designer-owned plan")
    after_designer = valid(benches.enable(designer_plan, project=PROJECT, concurrency=1).document,
                           "designer-owned plan + benches")
    check(role(after_designer, "designer")["active"] is True and after_designer["plan"]["owner"] == "designer",
          "designer-owned plan survives ephemeral benches")

    # (3) Research stage owned by an implementer:
    # - With two or more implementers, the research owner stays active in Implementation + Research while the bench
    #   replaces the remaining persistent implementers (the documented status() rule).
    impl_research_multi = valid(with_research_stage(document(), role="main"), "main-owned research (multi-impl)")
    on_multi = benches.enable(impl_research_multi, project=PROJECT, concurrency=2)
    after_multi = valid(on_multi.document, "main-owned research (multi-impl) + benches")
    check(role(after_multi, "main")["active"] is True
          and stage(after_multi, "research")["owners"] == ["main"]
          and "main" in stage(after_multi, "in_progress")["owners"]
          and benches.members(after_multi, "impl") == ["impl-1", "impl-2"]
          and role(after_multi, "app")["active"] is False and role(after_multi, "ops")["active"] is False,
          f"multi-impl research owner stays active while other implementers become the bench: {after_multi['roles']}")
    valid(benches.disable(after_multi, on_multi.snapshot).document, "disable restores multi-impl research doc")

    # An implementer that owns BOTH research and the plan also stays active when another implementer feeds the bench.
    both_multi = valid(with_plan_gate(impl_research_multi, owner="main"), "main-owned research + plan (multi-impl)")
    after_both = valid(benches.enable(both_multi, project=PROJECT, concurrency=1).document,
                       "main-owned research + plan + benches")
    check(role(after_both, "main")["active"] is True and after_both["plan"]["owner"] == "main"
          and benches.members(after_both, "impl") == ["impl-1"],
          "implementer owning both research and plan stays active alongside the bench")

    # - With only one implementer, nobody is left for the bench to replace -> refused pointing to Researcher.
    single_impl = copy.deepcopy(document())
    for extra in ("app", "ops"):
        single_impl["roles"] = [r for r in single_impl["roles"] if r["name"] != extra]
        for s in single_impl["stages"]:
            s["owners"] = [o for o in s["owners"] if o != extra]
        for t in single_impl["transitions"]:
            t["actors"] = [a for a in t["actors"] if a != extra]
    impl_research_single = valid(with_research_stage(single_impl, role="main"), "main-owned research (single-impl)")
    why_res_single = refused(lambda: benches.enable(impl_research_single, project=PROJECT, concurrency=1))
    check("research stage" in why_res_single and "main" in why_res_single and "Researcher" in why_res_single,
          f"enable refuses single-implementer research pointing to Researcher: {why_res_single!r}")

    def sys_refusal(fn) -> str:
        try:
            fn()
        except SystemExit as exc:
            return str(exc)
        return ""

    # What the question refuses, and which answer is in the way.
    def conflict(**kwargs):
        return benches_onboarding.owner_conflict((("concurrency", "1"),), **kwargs)

    answer, why = conflict(implementer_roles=("main", "ops"), plan=(("owner", "main"),)) or ("", "")
    check(answer == "plan" and "Planner" in why and "main" in why, f"an implementer's plan is in the way: {why!r}")
    answer, why = conflict(implementer_roles=("main",), research=(("stage", "role"), ("role", "main"))) or ("", "")
    check(answer == "research" and "Researcher" in why and "main" in why,
          f"the only implementer's research is in the way: {why!r}")
    # Compatible: Planner + Researcher; designer-owned plan; multi-impl research (with or without same-owner plan);
    # benches off.
    check(conflict(implementer_roles=("main", "ops"), plan=(("owner", "planner"), ("runtime", "claude")),
                   research=(("stage", "researcher"), ("runtime", "agy"))) is None, "Planner and Researcher")
    check(conflict(implementer_roles=("main", "ops"), plan=(("owner", "designer"),)) is None, "designer's plan")
    check(conflict(implementer_roles=("main", "ops"), research=(("stage", "role"), ("role", "main"))) is None,
          "research by one of two implementers")
    check(conflict(implementer_roles=("main", "ops"), research=(("stage", "role"), ("role", "main")),
                   plan=(("owner", "main"),)) is None, "research and plan by one of two implementers")
    check(benches_onboarding.owner_conflict(
        (), implementer_roles=("main",), plan=(("owner", "main"),),
        research=(("stage", "role"), ("role", "main"))) is None, "benches off")

    # Selecting "off" (default, Enter) does not refuse even with implementer-owned plan/research.
    off_answers = iter([""])
    held_plan = team_launcher.RoleSelection(plan_onboarding.GATE_MARKER, "main")
    held_research = team_launcher.RoleSelection(research_onboarding.STAGE_MARKER, "main")
    check(benches_onboarding.prompt_selection(
        implementers=("main",), plan_gate=held_plan, research=held_research,
        ask_research=lambda: None, ask_plan=lambda: None,
        input_func=lambda _p: next(off_answers), print_func=lambda _s: None,
    ) == (held_research, held_plan, None), "choosing off at the benches question accepts implementer-owned plan and research")

    wiz_ok, _said = run_wizard(implementers="", tail=["2", "2", "2"])  # main owns both, ops feeds the bench
    check(any(s.role == benches_onboarding.MARKER and s.cli == "1" for s in wiz_ok),
          f"wizard accepts research+plan by main when ops feeds the bench: {wiz_ok}")

    # preflight matches enable: refuses impl plan and single-impl research, composes multi-impl research.
    with tempfile.TemporaryDirectory(prefix="syrd1040-refuse.") as tmp:
        base_pf = dict(
            project="v2ref", project_name="V2 Ref", owner_user="v2ref-agent", repository=Path(tmp),
            implementer_roles=("main", "ops"), include_designer=False, include_audit=True, audit_roles=("audit",),
            role_clis=(("director", "claude"), ("audit", "claude"), ("main", "codex"), ("ops", "codex")),
            benches=(("concurrency", "1"),),
        )
        pf_plan = sys_refusal(lambda: new_project_workflow.preflight(**base_pf, plan_gate=(("owner", "main"),)))
        check("Planner" in pf_plan and "main" in pf_plan, f"preflight refuses impl plan: {pf_plan!r}")
        pf_res_single = sys_refusal(lambda: new_project_workflow.preflight(
            **{**base_pf, "implementer_roles": ("main",),
               "role_clis": (("director", "claude"), ("audit", "claude"), ("main", "codex"))},
            research=(("stage", "role"), ("role", "main"))))
        check("Researcher" in pf_res_single and "main" in pf_res_single,
              f"preflight refuses single-impl research: {pf_res_single!r}")
        pf_res_multi = new_project_workflow.preflight(
            **base_pf, research=(("stage", "role"), ("role", "main")))
        check(role(pf_res_multi.workflow, "main")["active"] is True
              and role(pf_res_multi.workflow, "ops")["active"] is False
              and benches.members(pf_res_multi.workflow, "impl") == ["impl-1"],
              "preflight composes two-implementer research by main with benches")


def run_wizard(*, implementers: str, tail: list[str], audit: str = "y", ask_benches: bool = True,
               ends: bool = False) -> tuple[tuple | str, list[str]]:
    """The real wizard: designer=n, `audit` as answered, `implementers` ("" for main and ops, "ops" for ops alone),
    defaults for every role's runtime, model and effort, router, detective and documentation off, then `tail` from the research
    question on. Returns the plan and what was printed. Every answer must be asked for: the wizard ending is a failed
    check, unless `ends`, which returns what it ended with in place of the plan."""
    from scripts import role_plan_prompt

    single = implementers == "ops"
    fixed = 2 if audit == "y" else 1  # director, and audit
    scripted = iter([
        "n", audit, implementers,
        *(["", "", ""] * (fixed + (1 if single else 2))),  # then ops, or main and ops
        *([] if single else [""]), "", "",  # router (only asked with two implementers), detective (SYRD-1231), documentation
        *tail,
    ])
    said: list[str] = []

    def answer(prompt: str) -> str:
        try:
            return next(scripted)
        except StopIteration:
            raise AssertionError(f"FAILED CHECK: the wizard asked more than was answered: {prompt!r}") from None

    try:
        plan = role_plan_prompt._prompt_switchyard_role_plan(
            input_func=answer, print_func=said.append, ask_benches=ask_benches)
    except SystemExit as exc:
        if not ends:
            raise AssertionError(f"FAILED CHECK: the wizard ended instead of asking again: {exc}") from None
        plan = str(exc)
    except Exception as exc:
        raise AssertionError(f"FAILED CHECK: a traceback out of the wizard: {exc!r}") from None
    else:
        check(not ends, f"the wizard ends: {plan}")
    left = list(scripted)
    check(not left, f"the wizard asked every scripted question; unused answers: {left}")
    return plan, said


def test_a_refused_benches_choice_is_asked_again() -> None:
    """SYRD-1077 (1): a refusal is printed and asked about again; the conflicting plan or research answer can be
    changed without starting over, and the wizard ends with a complete plan."""
    from scripts import benches_onboarding, new_project_workflow, plan_onboarding, research_onboarding

    def records(plan):
        roles, plan_record = plan_onboarding.split_role_plan(plan)
        roles, research_record = research_onboarding.split_role_plan(roles)
        roles, bench_record = benches_onboarding.split_role_plan(roles)
        return [entry.role for entry in roles], plan_record, research_record, bench_record

    def refusals(said, needle):
        return sum(1 for line in said if "ephemeral benches cannot run" in line and needle in line)

    def composes(plan, implementers):
        roles, plan_record, research_record, bench_record = records(plan)
        with tempfile.TemporaryDirectory(prefix="syrd1077-again.") as tmp:
            composed = new_project_workflow.preflight(
                project=PROJECT, project_name="V2 Gap", owner_user=f"{PROJECT}-agent", repository=Path(tmp),
                implementer_roles=implementers, include_designer=False, include_audit=True, audit_roles=("audit",),
                role_clis=tuple((entry.role, entry.cli) for entry in plan if entry.role in roles),
                plan_gate=plan_record, research=research_record, benches=bench_record)
        check(composed.workflow is None or valid(composed.workflow, "the re-asked choices"), "it composes")

    # The plan gate owned by main: refused; the benches are asked again and turned off, keeping the plan.
    plan, said = run_wizard(implementers="", tail=["", "2", "2", "", "off"])
    roles, plan_record, research_record, bench_record = records(plan)
    check(refusals(said, "'main'") == 1 and plan_record == (("owner", "main"),) and research_record == ()
          and bench_record == () and roles == ["director", "audit", "main", "ops"],
          f"benches asked again and left off keep the plan as chosen: {plan_record} {research_record} {bench_record}")

    # The same refusal, answered by changing the plan: every earlier answer is kept.
    plan, said = run_wizard(implementers="", tail=["", "2", "2", "2", "off", "2"])
    roles, plan_record, research_record, bench_record = records(plan)
    check(refusals(said, "'main'") == 1 and plan_record == () and bench_record == (("concurrency", "1"),)
          and roles == ["director", "audit", "main", "ops"],
          f"the plan answer changed, then benches accepted: {plan_record} {bench_record} {roles}")
    composes(plan, ("main", "ops"))

    # Refused twice: changing the plan to another implementer's is refused again, then a Planner is allowed.
    plan, said = run_wizard(implementers="", tail=["", "2", "2", "2", "owner:ops", "2",
                                                  "2", "planner", "", "", "", "3"])
    _roles, plan_record, _research, bench_record = records(plan)
    check(refusals(said, "'main'") == 1 and refusals(said, "'ops'") == 1
          and dict(plan_record).get("owner") == "planner" and bench_record == (("concurrency", "2"),),
          f"each refused plan is asked again until one composes: {plan_record} {bench_record}")
    composes(plan, ("main", "ops"))

    # Research owned by the only implementer: refused, changed to a dedicated Researcher, then benches accepted.
    plan, said = run_wizard(implementers="ops", tail=["2", "", "2", "2", "researcher", "", "", "2"])
    roles, plan_record, research_record, bench_record = records(plan)
    check(refusals(said, "research is owned by 'ops'") == 1 and dict(research_record).get("stage") == "researcher"
          and bench_record == (("concurrency", "1"),) and plan_record == ()
          and roles == ["director", "audit", "ops"],
          f"research changed to a Researcher, then benches accepted: {research_record} {bench_record} {roles}")
    check([e.role for e in plan if e.role in (research_onboarding.STAGE_MARKER, research_onboarding.RESEARCHER_ROLE)]
          == [research_onboarding.RESEARCHER_ROLE], f"the replaced research answer is gone: {plan}")
    composes(plan, ("ops",))


def test_disable_keeps_the_owner_order() -> None:
    """SYRD-1077 (2): with a Planner, benches on and off leave every stage's owners in their original order, so the
    first Implementation owner (the template for roles enabled later) is not the Planner."""
    from scripts import new_project_workflow
    from scripts.ticket_board.plan_gate import with_plan_gate

    before = valid(with_plan_gate(document(), planner={"runtime": "claude", "template_role": "main", "slot": None}),
                   "Planner-owned plan")

    def owners(doc):
        return {s["name"]: s["owners"] for s in doc["stages"]}

    check(owners(before)["in_progress"][-1] == "planner", f"the Planner starts last: {owners(before)}")
    doc = before
    for turn in (1, 2):
        on = benches.enable(doc, project=PROJECT, concurrency=2)
        recorded = json.loads(json.dumps(on.snapshot, sort_keys=True))  # as the launcher config holds it
        doc = valid(benches.disable(valid(on.document, "benches on"), recorded).document, "benches off")
        check(owners(doc) == owners(before), f"turn {turn}: {owners(doc)} != {owners(before)}")

    # The same from `switchyard new`: its composition, and the record its launcher config keeps.
    from scripts.ticket_board.project_provision import build_plan

    with tempfile.TemporaryDirectory(prefix="syrd1077-order.") as tmp:
        plan = build_plan(project=PROJECT, project_name="V2 Gap", workflow=None, owner_user=f"{PROJECT}-agent",
                          project_repository=Path(tmp), implementer_roles=("main", "ops"), include_designer=False,
                          include_audit=True, audit_roles=("audit",))
        choices = dict(
            plan_gate=(("owner", "planner"), ("runtime", "claude")), repository=Path(tmp),
            role_clis=(("director", "claude"), ("audit", "claude"), ("main", "codex"), ("ops", "codex")),
            print_func=lambda _line: None)
        persistent = new_project_workflow.compose(plan, **choices)[0].workflow
        composed, record = new_project_workflow.compose(plan, **choices, benches=(("concurrency", "1"),))
        back = benches.disable(composed.workflow, record["ephemeral"]["restore"]).document
    check(owners(back)["in_progress"] == owners(persistent)["in_progress"] == ["main", "ops", "planner"],
          f"new on benches, then off: {owners(back)['in_progress']}")

    # A role that joined while the benches were on keeps its place after the recorded ones.
    on = benches.enable(before, project=PROJECT, concurrency=1)
    joined = copy.deepcopy(on.document)
    stage(joined, "in_progress")["owners"].insert(0, "inspector")
    order = owners(benches.disable(joined, on.snapshot).document)["in_progress"]
    check(order == [*owners(before)["in_progress"], "inspector"], f"a later owner stays, last: {order}")

    # One removed while they were on stays removed.
    left = copy.deepcopy(on.document)
    stage(left, "in_progress")["owners"].remove("planner")
    order = owners(benches.disable(left, on.snapshot).document)["in_progress"]
    check(order == ["main", "app", "ops"], f"a removed owner is not put back: {order}")

    # A record from before the order was kept still restores every role.
    old = {key: value for key, value in on.snapshot.items() if key != "owners"}
    restored = owners(benches.disable(on.document, old).document)["in_progress"]
    check(sorted(restored) == sorted(owners(before)["in_progress"]), f"an older record restores: {restored}")


def test_benches_without_audit_are_asked_again() -> None:
    """SYRD-1088 (1): benches chosen after answering no to the audit role are refused at the question, not after the
    wizard; the benches can be turned off or audit included, and every other answer is kept."""
    from scripts import benches_onboarding, new_project_workflow, plan_onboarding

    def refusals(said):
        return sum(1 for line in said if "ephemeral benches need Audit" in line)

    def split(plan):
        roles, plan_record = plan_onboarding.split_role_plan(plan)
        roles, bench_record = benches_onboarding.split_role_plan(roles)
        return roles, plan_record, bench_record

    # Turned off: the benches are asked again and the role plan stays without audit.
    plan, said = run_wizard(implementers="", audit="n", tail=["", "", "2", "", "off"])
    roles, _plan, bench_record = split(plan)
    check(refusals(said) == 1 and bench_record == () and [e.role for e in roles] == ["director", "main", "ops"],
          f"benches without audit turned off: {bench_record} {roles}")

    # Audit included: the same plan as having answered yes, its own questions answered now.
    plan, said = run_wizard(implementers="", audit="n", tail=["", "planner", "", "", "", "2", "2", "", "", "", "3"])
    yes, _said = run_wizard(implementers="", tail=["", "planner", "", "", "", "3"])
    roles, plan_record, bench_record = split(plan)
    check(refusals(said) == 1 and plan == yes and [e.role for e in roles][:4] == ["director", "audit", "main", "ops"]
          and dict(plan_record).get("owner") == "planner" and bench_record == (("concurrency", "2"),),
          f"audit included keeps every other answer: {plan} != {yes}")
    with tempfile.TemporaryDirectory(prefix="syrd1088-audit.") as tmp:
        composed = new_project_workflow.preflight(
            project=PROJECT, project_name="V2 Gap", owner_user=f"{PROJECT}-agent", repository=Path(tmp),
            implementer_roles=("main", "ops"), include_designer=False, include_audit=True, audit_roles=("audit",),
            role_clis=tuple((entry.role, entry.cli) for entry in roles), plan_gate=plan_record, benches=bench_record)
    check(benches.members(composed.workflow, "auditor") == ["auditor-1", "auditor-2"], "it composes with auditors")

    # Audit and the plan both in the way: each asked about once, one after the other.
    plan, said = run_wizard(implementers="", audit="n", tail=["", "2", "2", "2", "", "", "", "2", "2", "off", "2"])
    roles, plan_record, bench_record = split(plan)
    check(refusals(said) == 1 and sum("plan gate owned by implementer 'main'" in line for line in said) == 1
          and plan_record == () and bench_record == (("concurrency", "1"),)
          and [e.role for e in roles] == ["director", "audit", "main", "ops"],
          f"audit, then the plan: {plan_record} {bench_record} {roles}")

    # `--ephemeral` chose already: not asked about here, and the command still refuses.
    plan, said = run_wizard(implementers="", audit="n", ask_benches=False, tail=["", ""])
    check(refusals(said) == 0 and "audit" not in [e.role for e in plan], f"flags are not asked about: {plan}")
    try:
        benches_onboarding.require_audit(benches_onboarding.from_flags(True, None), include_audit=False)
    except SystemExit as exc:
        check("ephemeral benches need Audit" in str(exc), str(exc))
    else:
        check(False, "--ephemeral without audit is refused")


def test_a_cancel_after_a_refused_choice_creates_nothing() -> None:
    """SYRD-1088 (2): `cancel` at "Which answer to change", or at an audit question it leads to, ends with the
    cancel's own message and no traceback."""
    ended, _said = run_wizard(implementers="", tail=["", "2", "2", "cancel"], ends=True)
    check("nothing was created" in ended, f"cancel at which answer to change: {ended!r}")
    ended, _said = run_wizard(implementers="", audit="n", tail=["", "", "2", "2", "cancel"], ends=True)
    check("nothing was created" in ended, f"cancel at an audit question: {ended!r}")


def test_ephemeral_flags_keep_the_research_and_plan_answers() -> None:
    """SYRD-1088 (2): with `--ephemeral` the benches are not asked about, and the guided wizard still returns the
    research and plan answers, so the preflight refuses the conflict instead of composing without them."""
    from scripts import benches_onboarding, new_project_workflow, plan_onboarding, research_onboarding

    for implementers, tail, needle in (("", ["", "2"], "plan gate"), ("ops", ["2", ""], "research")):
        plan, _said = run_wizard(implementers=implementers, tail=tail, ask_benches=False)
        roles, plan_record = plan_onboarding.split_role_plan(plan)
        roles, research_record = research_onboarding.split_role_plan(roles)
        with tempfile.TemporaryDirectory(prefix="syrd1088-flags.") as tmp:
            try:
                new_project_workflow.preflight(
                    project=PROJECT, project_name="V2 Gap", owner_user=f"{PROJECT}-agent", repository=Path(tmp),
                    implementer_roles=("ops",) if implementers else ("main", "ops"), include_designer=False,
                    include_audit=True, audit_roles=("audit",),
                    role_clis=tuple((entry.role, entry.cli) for entry in roles),
                    plan_gate=plan_record, research=research_record,
                    benches=benches_onboarding.from_flags(True, None))
                why = ""
            except SystemExit as exc:
                why = str(exc)
        check("ephemeral benches" in why and needle in why, f"the {needle} conflict is still refused: {why!r}")


def test_disable_keeps_the_order_of_an_auditors_stage() -> None:
    """SYRD-1088 (2): a stage no implementer owns, where an auditor came before an owner that stays: benches on and
    off put the auditor first again."""
    before = document()
    stage(before, "audit")["owners"] = ["audit", "inspector"]  # the Inspector owns inspection too, so it stays
    before = valid(before, "two reviewers own the audit stage")
    on = benches.enable(before, project=PROJECT, concurrency=1)
    during = valid(on.document, "benches on")
    check(stage(during, "audit")["owners"] == ["inspector", "auditor-1"], f"{stage(during, 'audit')['owners']}")
    back = valid(benches.disable(during, json.loads(json.dumps(on.snapshot, sort_keys=True))).document, "benches off")
    check(stage(back, "audit")["owners"] == ["audit", "inspector"], f"the order: {stage(back, 'audit')['owners']}")


def test_preflight_composes_all_options_together() -> None:
    """SYRD-1040 acceptance: Router + Librarian gate + Researcher stage + Planner-owned plan gate + ephemeral benches
    all compose together in new_project_workflow.preflight."""
    from scripts import new_project_workflow
    from scripts.ticket_board.research_stage import RESEARCH_STAGE, REVIEW_STAGE

    with tempfile.TemporaryDirectory(prefix="syrd1040-all.") as tmp:
        for include_designer in (False, True):
            clis = (("designer", "claude"),) if include_designer else ()
            clis += (("director", "claude"), ("audit", "claude"), ("main", "codex"), ("ops", "codex"))
            composed = new_project_workflow.preflight(
                project=PROJECT, project_name="V2 Gap", owner_user=f"{PROJECT}-agent", repository=Path(tmp),
                implementer_roles=("main", "ops"), include_designer=include_designer, include_audit=True,
                audit_roles=("audit",), role_clis=clis,
                router=(("runtime", "claude"), ("model", "claude-haiku-5-5"), ("effort", "high")),
                documentation=(("gate", "librarian"), ("runtime", "claude")),
                research=(("stage", "researcher"), ("runtime", "agy")),
                plan_gate=(("owner", "planner"), ("runtime", "claude")),
                benches=(("concurrency", "2"),),
            )
            wf = valid(composed.workflow, f"all options together (designer={include_designer})")
            check(benches.is_enabled(wf)
                  and benches.members(wf, "impl") == ["impl-1", "impl-2"]
                  and benches.members(wf, "auditor") == ["auditor-1", "auditor-2"],
                  f"both benches active at concurrency 2 (designer={include_designer})")
            check(role(wf, "router")["active"] is True
                  and role(wf, "librarian")["active"] is True and role(wf, "librarian")["serial"] is False
                  and role(wf, "researcher")["active"] is True
                  and role(wf, "planner")["active"] is True and wf["plan"]["owner"] == "planner",
                  f"Router, non-serial Librarian, Researcher, and Planner all active (designer={include_designer})")
            check(stage(wf, RESEARCH_STAGE)["owners"] == ["researcher"]
                  and stage(wf, REVIEW_STAGE)["owners"] == ["auditor-1", "auditor-2"]
                  and stage(wf, "audit")["owners"] == ["auditor-1", "auditor-2"]
                  and stage(wf, "documentation")["owners"] == ["librarian"],
                  f"stage owners composed cleanly (designer={include_designer})")
            check(role(wf, "main")["active"] is False and role(wf, "ops")["active"] is False
                  and role(wf, "audit")["active"] is False,
                  f"persistent implementers and auditor deactivated (designer={include_designer})")
            if include_designer:
                check(role(wf, "designer")["active"] is True, "designer stays active alongside all options")


def test_refusals_say_why() -> None:
    doc = document()
    on = benches.enable(doc, project=PROJECT, concurrency=1).document
    check("already on" in refused(lambda: benches.enable(on, project=PROJECT)), "enable twice")
    check("are off" in refused(lambda: benches.set_concurrency(doc, 2, project=PROJECT)), "resize while off")
    check("are off" in refused(lambda: benches.disable(doc, {"roles": {"main": {}}})), "disable while off")
    check("launcher config" in refused(lambda: benches.disable(on, {})), "disable with no record to restore")
    for bad in (0, 65, True, "2", 1.5):
        check("concurrency must be" in refused(lambda: benches.enable(doc, project=PROJECT, concurrency=bad)),
              f"concurrency {bad!r} is refused")
    pulled = copy.deepcopy(doc)
    pulled["scheduling"] = {"mode": "pull", "ready_stage": "x", "release_after": "audit"}
    check("worker-pool" in refused(lambda: benches.enable(pulled, project=PROJECT)),
          "a project with its own scheduling is left to worker-pool")
    no_audit = copy.deepcopy(doc)
    no_audit["stages"] = [s for s in no_audit["stages"] if s["name"] != "audit"]
    check("no review stage named 'audit'" in refused(lambda: benches.enable(no_audit, project=PROJECT)),
          "no audit stage, no auditor bench")


# --- the choice at `switchyard new` ------------------------------------------------------------------------------


def test_new_is_off_by_default_and_one_of_each_when_on() -> None:
    parsed = switchyard_parsers._build_switchyard_new_parser().parse_args([])
    check(parsed.ephemeral is False and parsed.concurrency is None, "switchyard new: no flag, no benches")
    check(benches_onboarding.from_flags(False, None) is None, "no flags: ask (or keep the artifact's)")
    check(benches_onboarding.from_flags(True, None) == (("concurrency", "1"),), "--ephemeral alone: one of each")
    check(benches_onboarding.from_flags(True, 3) == (("concurrency", "3"),), "--ephemeral --concurrency 3")
    for bad in ((False, 3), (True, 0), (True, 65)):
        try:
            benches_onboarding.from_flags(*bad)
            check(False, f"{bad} is refused")
        except SystemExit as refusal:
            check("concurrency" in str(refusal), f"{bad}: {refusal}")
    check(benches_onboarding.benches_field().default == "off", "the interactive question defaults to off")
    asked = iter(["", ""])
    out = io.StringIO()
    with redirect_stdout(out):
        answer = benches_onboarding.prompt_benches(input_func=lambda _p: next(asked), print_func=print)
    check(answer == (), f"pressing enter at the question keeps the benches off: {answer}")
    check("off" in benches_onboarding.summary_line(()) and "concurrency 2" in benches_onboarding.summary_line(
        (("concurrency", "2"),)), "the summary says which")
    try:
        benches_onboarding.require_audit((("concurrency", "1"),), include_audit=False)
        check(False, "benches without Audit are refused")
    except SystemExit as refusal:
        check("need Audit" in str(refusal), f"benches need Audit: {refusal}")


def test_the_artifact_records_it() -> None:
    path = Path("/x/project.json")
    check(benches_onboarding.artifact_benches(None, path=path) == (), "absent: off")
    check(benches_onboarding.artifact_benches({"ephemeral": False}, path=path) == (), "ephemeral false: off")
    check(benches_onboarding.artifact_benches({"ephemeral": True}, path=path) == (("concurrency", "1"),), "N=1")
    check(benches_onboarding.artifact_benches({"ephemeral": True, "concurrency": 3}, path=path)
          == (("concurrency", "3"),), "N=3")
    for bad in ({"ephemeral": "yes"}, {"ephemeral": True, "concurrency": 0}, {"ephemeral": True, "size": 2}, [1]):
        try:
            benches_onboarding.artifact_benches(bad, path=path)
            check(False, f"{bad} is refused")
        except SystemExit as refusal:
            check("project.benches" in str(refusal), f"{bad}: {refusal}")
    from scripts.project_design_payload import ProjectDesignArtifact, project_design_artifact_payload
    fields = {f: None for f in ProjectDesignArtifact.__dataclass_fields__}
    artifact = ProjectDesignArtifact(**{**fields, "project": "p", "project_name": "p", "ticket_prefix": "P",
                                        "owner_user": "p-agent", "repository": Path("/srv/p"), "remote": "origin",
                                        "default_branch": "main", "worktree_policy": "shared",
                                        "design_document": Path("/d.md"), "implementer_roles": ("main",),
                                        "audit_roles": ("audit",), "role_clis": (("main", "codex"),),
                                        "role_models": (), "role_efforts": (), "catalog_version": 0,
                                        "include_designer": False, "include_audit": True,
                                        "push_policy": "director-main-only", "gates": {}, "capability_grants": {},
                                        "router": (), "documentation": (), "research": (), "plan": (),
                                        "benches": (("concurrency", "3"),), "local_qwen_roles": ()})
    check(project_design_artifact_payload(artifact)["project"]["benches"] == {"ephemeral": True, "concurrency": 3},
          "the artifact writes the record the loader reads")
    off = project_design_artifact_payload(SimpleNamespace(**{**artifact.__dict__, "benches": ()}))
    check("benches" not in off["project"], "off writes nothing: what every earlier artifact means")


def test_a_new_tenant_declares_the_benches_and_keeps_its_director() -> None:
    plan = SimpleNamespace(project=PROJECT, workflow=document())
    import dataclasses

    @dataclasses.dataclass
    class Plan:
        project: str
        workflow: dict
    try:
        composed, record = benches_onboarding.plan_with_benches(Plan(PROJECT, plan.workflow),
                                                                benches=(("concurrency", "3"),), role_clis=(),
                                                                repository=Path("/srv/x"))
    except SystemExit as refusal:
        raise AssertionError(f"FAILED CHECK: a new tenant's benches compose into a workflow: {refusal}") from None
    check(benches.status(composed.workflow).implementers == ["impl-1", "impl-2", "impl-3"],
          "the declared workflow carries three of each")
    check(role(composed.workflow, "director") == role(plan.workflow, "director"), "the persistent Director stays")
    check(record["worker_pool"] == {"name": "impl", "runtime": role(plan.workflow, "main")["runtime"], "size": 3,
                                    "kind": "implementer", "presentation": "on-demand", "ephemeral": True}
          and record["ephemeral"]["concurrency"] == 3 and set(record["ephemeral"]["restore"]["roles"])
          == {"main", "app", "ops", "audit"},
          f"the launcher config records the implementer pool, the concurrency and what disable restores: {record}")


def test_the_command_is_unprivileged() -> None:
    check("ephemeral" in switchyard_commands.SWITCHYARD_COMMANDS
          and "ephemeral" in switchyard_commands.SWITCHYARD_UNPRIVILEGED_COMMANDS,
          "switchyard ephemeral runs as typed, from the Director's pane, never through sudo")


# --- the command -------------------------------------------------------------------------------------------------


class Tenant:
    """A project config the launcher resolves, a board stand-in, and records of every session action."""

    def __init__(self, tmp: Path, doc: dict, tickets: list[dict] | list[list[dict]]) -> None:
        from scripts.workflow_launcher import project_roles
        self.tmp, self.doc = tmp, doc
        self.config_dir, self.registry = tmp / "configs", tmp / "registry"
        self.config_dir.mkdir()
        self.registry.mkdir()
        (tmp / "layout.json").write_text(json.dumps({"Orientation": "Horizontal", "Widgets": []}))
        (tmp / "repo").mkdir()
        payload = {"project": PROJECT, "ticket_prefix": "STL", "layout": str(tmp / "layout.json"),
                   "repository": str(tmp / "repo"), "session_dir": str(tmp / "sessions"),
                   "board_url": "http://127.0.0.1:9", "board_socket": "/run/stellaris/board.sock",
                   "worktree_base": str(tmp / "worktrees"), "roles": []}
        self.path = self.config_dir / f"{PROJECT}.json"
        self.path.write_text(json.dumps(project_roles(payload, doc), indent=2))
        self.path.chmod(0o600)
        self.ticket_reads = tickets if tickets and isinstance(tickets[0], list) else [tickets]
        self.applied: list[dict] = []
        self.log: list[str] = []
        self.now = [0.0]

    def snapshot(self, _config):
        reads = self.ticket_reads
        return {"tickets": reads.pop(0) if len(reads) > 1 else reads[0]}

    def apply(self, config, document, *, config_path, print_func):
        from scripts.workflow_launcher import project_roles
        valid(document, "the document the command applies")  # the board's own validation, as workflow_manage's
        self.applied.append(document)
        self.doc = document
        payload = json.loads(Path(config_path).read_text())
        Path(config_path).write_text(json.dumps(project_roles(payload, document), indent=2))
        return 0

    def run(self, action: str, **kwargs) -> tuple[int, str]:
        tenant = self

        class Drains:
            def begin(self, role):
                tenant.log.append(f"drain {role}")

            def end(self, role):
                tenant.log.append(f"undrain {role}")

        def sleep(seconds):
            self.now[0] += seconds
        out = io.StringIO()
        with redirect_stdout(out):
            code = ephemeral_command.run(
                PROJECT, action, config_dir=self.config_dir, registry_dir=self.registry,
                board_reader=lambda _c: self.doc, snapshot_reader=self.snapshot, applier=self.apply,
                preparer=lambda _p, m: (self.log.append(f"prepare {m}") or True, "ok"),
                starter=lambda _c, _pool, m, _r: (self.log.append(f"start {m}")
                                                  or SimpleNamespace(action="started", detail="live")),
                stopper=lambda _c, name: self.log.append(f"stop {name}") or SimpleNamespace(action="stopped"),
                role_starter=lambda _c, name, config_path: (self.log.append(f"restore {name}") or "started", "live"),
                drainer_factory=Drains, sleep=sleep, clock=lambda: self.now[0],
                readiness_reader=lambda *_a, **_k: [], **kwargs)
        return code, out.getvalue()

    def config(self) -> dict:
        return json.loads(self.path.read_text())


def ticket(ident: str, state: str, assignee: str, **more) -> dict:
    return {"id": ident, "state": state, "assignee": assignee, **more}


def test_a_dry_run_changes_nothing_and_says_what_would() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tenant = Tenant(Path(tmp), document(), [ticket("STL-1", "done", "main")])
        code, out = tenant.run("enable", concurrency=2)
        check(code == 0 and not tenant.applied and not tenant.log, f"a dry run applies nothing: {code} {tenant.log}")
        for said in ("2 codex implementer worker(s) declared on the impl bench", "main is deactivated, not deleted",
                     "would   prepare impl-1", "would   prepare auditor-1 (worktree, pane hooks, folder trust) and "
                     "start it now", "would   stop main's session", "Run this again with --apply to enable"):
            check(said in out, f"the dry run says {said!r}:\n{out}")
        check("ephemeral" not in tenant.config(), "and the launcher config is untouched")
        code, out = tenant.run("status")
        check(code == 0 and "ephemeral benches off" in out and "main, app, ops" in out, f"status: {out}")


def test_held_work_stops_the_change_and_is_named() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        held = [ticket("STL-7", "in_progress", "main"), ticket("STL-8", "audit", "audit"),
                ticket("STL-9", "ready", "unassigned", queued_for_assignee="ops")]
        tenant = Tenant(Path(tmp), document(), held)
        code, out = tenant.run("enable")
        check(code == 1 and "BLOCKER main still holds work: STL-7 (is assigned it, in in_progress)" in out
              and "BLOCKER audit still holds work: STL-8" in out and "BLOCKER ops still holds work: STL-9 (is queued for it"
              in out, f"each role still holding work is named with its tickets:\n{out}")
        code, out = tenant.run("enable", apply_changes=True)
        check(code == 1 and not tenant.applied and "nothing was changed: finish, move or withdraw" in out
              and "--wait SECONDS" in out and not tenant.log,
              f"--apply alone refuses at once, drains nobody, and says how to wait instead:\n{out}")


def test_wait_drains_and_applies_only_once_the_work_is_done() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        busy, free = [ticket("STL-7", "in_progress", "main")], [ticket("STL-7", "done", "main")]
        tenant = Tenant(Path(tmp), document(), [busy, busy, busy, free])
        code, out = tenant.run("enable", apply_changes=True, wait=600)
        check(code == 0 and len(tenant.applied) == 1, f"applied once the work was done:\n{out}")
        check(not any(e.startswith(("drain", "undrain")) for e in tenant.log),
              f"a persistent implementer claims nothing on its own, so it is waited for, not drained: {tenant.log}")
        check(tenant.now[0] >= 2 * ephemeral_command.WAIT_POLL_SECONDS, "it waited for the work")
        record = tenant.config()
        check(record["ephemeral"]["concurrency"] == 1 and record["worker_pool"]["name"] == "impl"
              and set(record["ephemeral"]["restore"]["roles"]) == {"main", "app", "ops", "audit"},
              f"the launcher config records the concurrency, the pool and what disable restores: {record.get('ephemeral')}")
        check([e for e in tenant.log if e.startswith("stop")] == ["stop app", "stop audit", "stop main", "stop ops"]
              and "prepare impl-1" in tenant.log and "prepare auditor-1" in tenant.log
              and "start auditor-1" in tenant.log and "start impl-1" not in tenant.log,
              f"the replaced roles' sessions stop, new workers are prepared, auditors start: {tenant.log}")
        check(any(r["role"] == "impl-1" for r in record["roles"]), "the projection carries the new workers")


def test_a_shrink_that_outwaits_its_wait_applies_nothing() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        on = benches.enable(document(), project=PROJECT, concurrency=3)
        tenant = Tenant(Path(tmp), on.document, [ticket("STL-4", "in_progress", "impl-3")])
        raw = tenant.config()
        raw.update(benches_onboarding.launcher_record(on.document, on.snapshot))
        tenant.path.write_text(json.dumps(raw))
        code, out = tenant.run("set-concurrency", concurrency=1, apply_changes=True, wait=60)
        check(code == 1 and not tenant.applied and "still held after the wait: impl-3: STL-4" in out,
              f"a busy worker is never retired; the wait ends with nothing applied:\n{out}")
        check(tenant.log == ["drain impl-3", "undrain impl-3"], f"its drain is lifted again: {tenant.log}")
        tenant.ticket_reads = [[ticket("STL-4", "done", "impl-3")]]
        code, out = tenant.run("set-concurrency", concurrency=1, apply_changes=True)
        check(code == 0 and benches.status(tenant.applied[-1]).implementers == ["impl-1"]
              and tenant.config()["ephemeral"]["concurrency"] == 1 and tenant.config()["worker_pool"]["size"] == 1,
              f"once free, it shrinks, and the record follows:\n{out}")
        check({"stop impl-2", "stop impl-3", "stop auditor-2", "stop auditor-3"} <= set(tenant.log),
              f"the retired workers' sessions stop: {tenant.log}")


def test_disable_restores_and_refuses_to_strand_ready_work() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        on = benches.enable(document(), project=PROJECT, concurrency=1)
        tenant = Tenant(Path(tmp), on.document, [ticket("STL-5", "ready", "unassigned")])
        raw = tenant.config()
        raw.update(benches_onboarding.launcher_record(on.document, on.snapshot))
        tenant.path.write_text(json.dumps(raw))
        code, out = tenant.run("disable", apply_changes=True, wait=600)
        check(code == 1 and not tenant.applied and "STL-5 waits in ready, which switching back removes" in out,
              f"admitted work waiting in ready is never stranded by removing the stage:\n{out}")
        tenant.ticket_reads = [[ticket("STL-5", "done", "impl-1")]]
        code, out = tenant.run("disable", apply_changes=True)
        check(code == 0 and "ephemeral" not in tenant.config() and "worker_pool" not in tenant.config(),
              f"switched back: the records are gone:\n{out}")
        check({"restore main", "restore app", "restore ops", "restore audit"} <= set(tenant.log)
              and "stop impl-1" in tenant.log, f"the persistent roles are started, the bench stopped: {tenant.log}")
        check(benches.status(tenant.applied[-1]).persistent_implementers == ["main", "app", "ops"],
              "the document gives the work back to the persistent implementers")


def test_add_role_and_worker_pool_send_a_bench_project_to_switchyard_ephemeral() -> None:
    import subprocess
    from scripts import declared_role_guidance, team_launcher, worker_pool_command
    with tempfile.TemporaryDirectory() as tmp:
        on = benches.enable(document(), project=PROJECT, concurrency=2)
        tenant = Tenant(Path(tmp), on.document, [])
        raw = tenant.config()
        raw.update(benches_onboarding.launcher_record(on.document, on.snapshot))
        tenant.path.write_text(json.dumps(raw))
        config = team_launcher.load_project_config(PROJECT, tenant.path)
        said = declared_role_guidance.declared_workflow_add_role_refusal(config, config_path=tenant.path,
                                                                          role_name="luna-7")
        check("runs ephemeral benches (2 implementer(s)" in said
              and f"switchyard ephemeral {PROJECT} set-concurrency <N> --apply" in said
              and "worker_pool.size" not in said and "worker-pool" not in said,
              f"add-role names the bench command, never a hand edit of the pool:\n{said}")
        def pool_verb(action: str, out: list, **more) -> int:
            try:
                return worker_pool_command.switchyard_worker_pool_command(
                    PROJECT, action=action, config_dir=tenant.config_dir, registry_dir=tenant.registry,
                    board_reader=lambda _c: tenant.doc, print_func=out.append, **more)
            except Exception as crash:  # noqa: BLE001 - what the Librarian saw: a bench expanded from no template
                raise AssertionError(f"FAILED CHECK: worker-pool {action} on a bench project fails as a refusal, "
                                     f"never a crash: {type(crash).__name__}: {crash}") from None
        for action in ("apply", "retire", "replace", "plan", "admission"):
            out: list[str] = []
            code = pool_verb(action, out, member="impl-2")
            check(code == 1 and "changed only with `switchyard ephemeral`" in out[0]
                  and any("set-concurrency <N> --apply" in line for line in out),
                  f"worker-pool {action} on a bench project refuses and names switchyard ephemeral: {out}")
        out = []
        code = pool_verb("preflight", out, runner=lambda *a, **k: subprocess.CompletedProcess(a, 0, "", ""))
        check(code in (0, 1) and not any("modelled on" in line for line in out),
              f"preflight on a bench project reports, and does not try to expand the bench from its inactive "
              f"template: {out[-3:]}")
        (Path(tmp) / "plain").mkdir()
        plain = Tenant(Path(tmp) / "plain", document(), [])
        raw = plain.config()
        raw["worker_pool"] = {"name": "impl", "runtime": "codex", "size": 2}
        plain.path.write_text(json.dumps(raw))
        said = declared_role_guidance.declared_workflow_add_role_refusal(
            team_launcher.load_project_config(PROJECT, plain.path), config_path=plain.path, role_name="luna-7")
        check("raise worker_pool.size" in said and "runs ephemeral benches" not in said,
              "a pool of the project's own -- even one named impl -- keeps the worker-pool path")


def test_an_unreadable_board_is_a_blocker() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tenant = Tenant(Path(tmp), document(), [])
        tenant.snapshot = lambda _c: None
        code, out = tenant.run("enable")
        check(code == 1 and "could not be read" in out, f"unknown holdings refuse: {out}")


def main() -> int:
    for name, case in sorted(globals().items()):
        if name.startswith("test_") and callable(case):
            case()
    print(f"ephemeral_benches_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
