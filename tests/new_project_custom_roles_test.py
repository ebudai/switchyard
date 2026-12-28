#!/usr/bin/env python3
"""SYRD-934: a project's own implementer roles are composed into its workflow, and a plan that cannot be composed is
refused before "Proceed?".

What the User hit making rlg (roles designer, director, audit, gameplay, graphics, generalist, ops, router,
librarian): after "Proceed? y", phase 2 made the account, the repository and the docs, and phase 3 refused --
"roles ['gameplay', 'generalist', 'graphics'] act in this tenant's workflow but have no description in the shipped
workflow".

- **Described from a shipped implementer:** each of the plan's own implementer roles is a named copy of the first
  shipped implementer the project runs (ops, which every new project has): the same kind and capabilities, every
  transition right ops has, Implementation ownership, `template_role` naming the source, and its own runtime, target and
  slot. rlg's whole plan -- Router, Librarian and the plan gate included -- composes and validates.
- **Nothing invented:** a plan whose own roles have no shipped implementer to copy is refused, naming them; a role
  that is not one of the plan's implementers -- its own auditors, say -- is still refused as undescribed, never copied
  from ops, and named in sorted order. The candidate is checked under three fixed hash seeds and must answer the same
  under each, so no check passes by a lucky set order (SYRD-936, after Audit's OWNANYKIND survived by hash order).
- **Composed in order:** `new_project_workflow.compose` runs every chosen option, in order, and none that was not.
- **Refused before "Proceed?":** `switchyard new` composes the workflow from its choices (`new_project_workflow.preflight`)
  just before the confirmation. An artifact naming only roles of its own is refused there, with the confirmation never
  asked, phase 1 never reached and nothing created. The interactive picker's own roles (`c`, then
  `gameplay graphics generalist`) are composed and the run goes on.

Main (BEFORE) runs first from a git archive: rlg's plan is refused at composition, and the unusable artifact is asked
"Proceed?" and reaches phase 1. The real `switchyard_new_command` runs in a child with a fenced phase 1, a fake runner
and a temporary home, registry and config; nothing real is touched. Router assigning to a custom role on a real board is
`router_onboarding_test`'s; the provisioned panes registering is the VM proof's.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
BEFORE = "75472619ab4e8ea6395b9c31341954f385d9712e"
CHECKS = 0
RLG = ("gameplay", "graphics", "generalist", "ops")

PROBE = r'''
import json, sys, tempfile
from pathlib import Path
root, tests = sys.argv[1], sys.argv[2]
sys.path[:0] = [root]
from scripts import team_launcher as L  # first, so `scripts` is this tree's whatever the helper puts on the path
sys.path.append(tests)
from team_launcher_test_helpers import FakeRunner
assert str(Path(L.__file__).resolve()).startswith(str(Path(root).resolve())), L.__file__

def composer():
    """This tree's own composer. `scripts` has no __init__.py, so a tree from before there was one would find today's."""
    from scripts import new_project_workflow as nw
    if not str(Path(nw.__file__).resolve()).startswith(str(Path(root).resolve())):
        raise ImportError("this tree composes inline")
    return nw

def compose(roles, *, router=(), documentation=(), plan_gate=(), audit_roles=("audit",)):
    from scripts import router_onboarding as ro
    plan = L.build_plan(project="rlg", owner_user="rlg-agent", implementer_roles=roles, include_designer=True,
                        include_audit=True, audit_roles=audit_roles, project_repository=Path("/srv/rlg"))
    clis = (("designer", "claude"), ("director", "claude"), *((a, "claude") for a in audit_roles),
            *((r, "codex") for r in roles))
    try:
        try:
            nw = composer()
        except ImportError:
            nw = None
        if nw is None:  # main: the chain new_project_command ran, inline
            plan = ro.declared_by_default(plan, role_clis=clis, repository=Path("/srv/rlg"), print_func=lambda _l: None)
            if router:
                plan = ro.plan_with_router(plan, router=router, role_clis=clis, repository=Path("/srv/rlg"),
                                           print_func=lambda _l: None)
        else:
            plan, _ = nw.compose(plan, router=router, documentation=documentation, plan_gate=plan_gate, role_clis=clis,
                                 repository=Path("/srv/rlg"), print_func=lambda _l: None)
    except SystemExit as exc:
        return {"refused": str(exc)}
    except Exception as exc:  # an answer to judge, not a crash
        return {"raised": f"{type(exc).__name__}: {exc}"}
    return {"workflow": plan.workflow}

def chain():
    """Which composers `compose` runs, in order: every option chosen, and only those (Audit's RESEARCHOFF and kin)."""
    try:
        nw = composer()
    except ImportError:
        return None
    from scripts import (benches_onboarding, documentation_onboarding, plan_onboarding, research_onboarding,
                         router_onboarding)
    order = []
    def step(name, pair=False):
        def stand_in(plan, **_kw):
            order.append(name)
            return (plan, {"bench": True}) if pair else plan
        return stand_in
    seams = [(router_onboarding, "declared_by_default", step("declared")),
             (router_onboarding, "plan_with_router", step("router")),
             (documentation_onboarding, "plan_with_documentation_gate", step("documentation")),
             (research_onboarding, "plan_with_research_stage", step("research")),
             (plan_onboarding, "plan_with_plan_gate", step("plan gate")),
             (benches_onboarding, "plan_with_benches", step("benches", pair=True))]
    saved = [(module, attr, getattr(module, attr)) for module, attr, _ in seams]
    for module, attr, fn in seams:
        setattr(module, attr, fn)
    try:
        everything = nw.compose("PLAN", router=(("r", "1"),), documentation=(("d", "1"),), research=(("s", "1"),),
                                plan_gate=(("p", "1"),), benches=(("b", "1"),), role_clis=(), repository=Path("/x"),
                                print_func=lambda _l: None)
        everything_order, order[:] = list(order), []
        nothing = nw.compose("PLAN", role_clis=(), repository=Path("/x"), print_func=lambda _l: None)
    finally:
        for module, attr, fn in saved:
            setattr(module, attr, fn)
    return {"everything": everything_order, "everything record": everything[1], "nothing": list(order),
            "nothing record": nothing[1]}

def handed():
    """What the preflight hands the chain: every option chosen, the plan built from the choices."""
    try:
        nw = composer()
    except ImportError:
        return None
    seen = {}
    real = nw.compose
    nw.compose = lambda plan, **kw: (seen.update(kw, implementers=list(plan.implementer_roles)), (plan, {}))[1]
    try:
        nw.preflight(project="zz934", project_name="ZZ934", owner_user="zz934-agent", repository=Path("/srv/zz934"),
                     implementer_roles=("gameplay", "ops"), include_designer=True, include_audit=True,
                     audit_roles=("audit",), role_clis=(("director", "claude"),), router=(("runtime", "R"),),
                     documentation=(("gate", "D"),), research=(("stage", "S"),), plan_gate=(("owner", "P"),),
                     detective=(("runtime", "T"),), benches=(("ephemeral", "B"),))
    finally:
        nw.compose = real
    return {k: (list(map(list, v)) if isinstance(v, tuple) else v) for k, v in seen.items()
            if k not in ("print_func", "repository")}

class P1(SystemExit):
    pass

def new(*, artifact_roles=None, answers=None, proceed="y", workflow=False):
    log, answers = [], dict(answers or {})
    def ask(prompt):
        log.append(["ask", prompt])
        if prompt == "Proceed? [y/N]: ":
            return proceed
        for key, values in answers.items():
            if prompt.startswith(key) and values:
                return values.pop(0)
        return ""
    def fenced(**_kw):
        log.append(["phase", "P1"])
        raise P1("P1 reached")
    saved = L._check_new_project_preflight
    with tempfile.TemporaryDirectory(prefix="syrd934-new.") as raw:
        tmp = Path(raw)
        options = {}
        before = []
        if artifact_roles is not None:
            repo = tmp / "repo"
            repo.mkdir()
            (repo / "DESIGN.md").write_text("# zz934\n")
            path = repo / ".switchyard" / "zz934.project.json"
            L._write_initial_switchyard_project_artifact(
                project_name="ZZ934", slug="zz934", owner_user="zz934-agent", project_dir=repo, artifact_path=path,
                design_document=repo / "DESIGN.md", owner_shell="/bin/bash", implementer_roles=artifact_roles,
                role_clis=(("director", "claude"), *((r, "codex") for r in artifact_roles)), include_designer=False,
                include_audit=False, audit_roles=())
            options = {"from_artifact": path}
        else:
            options = {"slug": "zz934", "agent_name": "zz934-agent", "project_name": "ZZ934"}
        if workflow:  # a workflow of its own, as `--workflow-config` gives one: phase 3 starts from it
            doc = json.loads((Path(root) / "examples" / "workflows" / "inspection.json").read_text())
            doc["project"] = "zz934"
            for r in doc["roles"]:
                if (r.get("target") or "").startswith("cerulean-"):
                    r["target"] = "zz934" + r["target"][len("cerulean"):]
            (tmp / "workflow.json").write_text(json.dumps(doc))
            options["workflow_config"] = tmp / "workflow.json"
        before = sorted(str(p.relative_to(tmp)) for p in tmp.rglob("*"))
        L._check_new_project_preflight = fenced
        runner = FakeRunner()
        try:
            outcome = L.switchyard_new_command(
                desktop_policy=Path("headless"), source_repo=tmp / "src", yes=False, home_base=tmp / "home",
                euid_getter=lambda: 0, runner=runner, input_func=ask, print_func=lambda line: log.append(["say", line]),
                port_in_use=lambda _p: False, socket_exists=lambda _p: False, registry_dir=tmp / "registry",
                config_dir=tmp / "config", **options)
        except SystemExit as exc:
            outcome = str(exc)
        except Exception as exc:  # an answer to judge, not a crash
            outcome = f"raised {type(exc).__name__}: {exc}"
        finally:
            L._check_new_project_preflight = saved
        after = sorted(str(p.relative_to(tmp)) for p in tmp.rglob("*"))
    return {"log": log, "outcome": outcome if isinstance(outcome, str) else repr(outcome),
            "created": sorted(set(after) - set(before)), "calls": len(runner.calls)}

print(json.dumps({
    "rlg": compose(("gameplay", "graphics", "generalist", "ops"), router=(("runtime", "claude"),),
                   documentation=(("gate", "librarian"), ("runtime", "claude")), plan_gate=(("owner", "designer"),)),
    "rlg alone": compose(("gameplay", "graphics", "generalist", "ops")),
    "own only": compose(("gameplay", "graphics")),
    # SYRD-936: roles the workflow names that are not the plan's implementers -- here its own auditors -- are never
    # copied from ops; they are refused as undescribed, named in sorted order whatever the hash seed.
    "own auditors": compose(("ops",), audit_roles=("qa", "bravo")),
    "own auditor beside own implementers": compose(("gameplay", "ops"), audit_roles=("qa",)),
    "picker": new(answers={"Include designer role": ["n"], "Include audit role": ["n"],
                           "Other implementer roles": ["c", ""], "Your roles": ["gameplay graphics generalist"]}),
    "unusable artifact": new(artifact_roles=("gameplay",)),
    "unusable artifact, workflow given": new(artifact_roles=("gameplay",), workflow=True),
    "handed": handed(),
    "chain": chain(),
}))
'''


def check(condition: object, detail: object) -> None:
    global CHECKS
    assert condition, detail
    CHECKS += 1


def probe(root: Path, seed: str | None = None) -> dict:
    env = {"PATH": "/usr/bin:/bin", "HOME": os.environ.get("HOME", "/nonexistent"), "LANG": "C.UTF-8",
           "PYTHONDONTWRITEBYTECODE": "1", **({"PYTHONHASHSEED": seed} if seed is not None else {})}
    done = subprocess.run([sys.executable, "-c", PROBE, str(root), str(ROOT / "tests")], cwd=root, capture_output=True,
                          text=True, env=env, stdin=subprocess.DEVNULL, check=False)
    assert done.returncode == 0, f"the probe ran in {root}: {done.stderr[-3000:]}"
    return json.loads(done.stdout.strip().splitlines()[-1])


def tree_at(commit: str, into: Path) -> Path:
    archive = subprocess.run(["git", "-C", str(ROOT), "archive", commit, "scripts", "examples"], check=True,
                             capture_output=True).stdout
    into.mkdir(parents=True)
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(into, filter="data")
    return into


def asks(case: dict) -> list[str]:
    return [text for kind, text in case["log"] if kind == "ask"]


def before(got: dict) -> None:
    """Main: rlg's roles cannot be composed, and the refusal waits until after "Proceed?"."""
    check("have no description in the shipped workflow" in got["rlg alone"].get("refused", "")
          and "'gameplay'" in got["rlg alone"]["refused"],
          f"main: rlg's own roles are refused at composition: {got['rlg alone']}")
    unusable = got["unusable artifact"]
    check("Proceed? [y/N]: " in asks(unusable) and ["phase", "P1"] in unusable["log"],
          f"main: a plan that cannot be composed is asked Proceed and goes on to phase 1: {unusable['outcome']}")


def candidate(got: dict) -> None:
    workflow = got["rlg"].get("workflow")
    check(workflow is not None, f"rlg's whole plan composes: {got['rlg']}")
    roles = {r["name"]: r for r in workflow["roles"]}
    ops = roles["ops"]
    for name in ("gameplay", "graphics", "generalist"):
        role = roles.get(name) or {}
        check(role.get("kind") == "implementer" and role.get("capabilities") == ops["capabilities"]
              and role.get("template_role") == "ops" and role.get("active") is True
              and role.get("label") == name.capitalize() and "presentation_label" not in role,
              f"{name}: an implementer copied from ops, named as itself: {role}")
        check(role.get("target") == f"rlg-{name}:0.0" and role.get("runtime") == "codex",
              f"{name}: its own pane's target and runtime: {role}")
    slots = [roles[n].get("slot") for n in ("gameplay", "graphics", "generalist")]
    check(slots == [3, 4, 5], f"each its own slot, in the order chosen: {slots}")
    implementation = next(s for s in workflow["stages"] if s["name"] == "in_progress")
    check(set(RLG) <= set(implementation["owners"]), f"each owns Implementation: {implementation['owners']}")
    for transition in workflow["transitions"]:
        has_ops = "ops" in transition["actors"]
        mine = [n for n in ("gameplay", "graphics", "generalist") if n in transition["actors"]]
        check(mine == (["gameplay", "graphics", "generalist"] if has_ops else []),
              f"{transition['action']} {transition['from']}->{transition['to']}: the custom roles act exactly where "
              f"ops does: {transition['actors']}")
    check({"router", "librarian"} <= set(roles) and roles["router"]["template_role"] == "gameplay",
          f"Router and the Librarian compose onto it: {sorted(roles)}")
    from scripts.ticket_board.workflow_config import validate
    check(validate(workflow, project="rlg")["project"] == "rlg", "and the document validates")

    auditors = got["own auditors"]
    check("roles ['bravo', 'qa'] act in this tenant's workflow but have no description" in auditors.get("refused", "")
          and "workflow" not in auditors,
          f"a role that is not one of the plan's implementers -- its own auditors -- is refused as undescribed, named "
          f"in sorted order, never copied from ops: {auditors}")
    beside = got["own auditor beside own implementers"]
    check("roles ['qa'] act in this tenant's workflow but have no description" in beside.get("refused", "")
          and "gameplay" not in beside.get("refused", "") and "workflow" not in beside,
          f"beside the plan's own implementers, only the auditor is refused: {beside}")
    own = got["own only"].get("refused", "")
    check("implementer roles ['gameplay', 'graphics'] are this project's own" in own and "invented" in own,
          f"own roles with no shipped implementer to copy are refused, by name: {own}")

    picker = got["picker"]
    check(["phase", "P1"] in picker["log"] and "Proceed? [y/N]: " in asks(picker),
          f"the picker's own roles compose, and the run goes on: {picker['outcome']} {asks(picker)[-3:]}")
    unusable = got["unusable artifact"]
    check("could not be composed" in unusable["outcome"] and "['gameplay']" in unusable["outcome"],
          f"a plan that cannot be composed is refused, saying why: {unusable['outcome']}")
    check("Proceed? [y/N]: " not in asks(unusable) and ["phase", "P1"] not in unusable["log"]
          and unusable["created"] == [] and unusable["calls"] == 0,
          f"before the confirmation, with nothing created or run: {asks(unusable)[-2:]} {unusable['created']}")
    check(got["handed"] == {"router": [["runtime", "R"]], "documentation": [["gate", "D"]], "research": [["stage", "S"]],
                            "plan_gate": [["owner", "P"]], "detective": [["runtime", "T"]], "benches": [["ephemeral", "B"]],
                            "role_clis": [["director", "claude"]], "implementers": ["gameplay", "ops"]},
          f"the preflight hands the chain every option chosen, as phase 3 does: {got['handed']}")
    check(got["chain"] == {"everything": ["declared", "router", "documentation", "research", "plan gate", "benches"],
                           "everything record": {"bench": True}, "nothing": ["declared"], "nothing record": {}},
          f"compose runs every chosen option, in order, and nothing not chosen: {got['chain']}")
    given = got["unusable artifact, workflow given"]
    check(["phase", "P1"] in given["log"] and "Proceed? [y/N]: " in asks(given),
          f"with a workflow given, the preflight composes onto it as phase 3 will, and goes on: {given['outcome']}")


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="syrd934-") as tmp:
        base = probe(tree_at(BEFORE, Path(tmp) / "before"))
    before(base)
    # SYRD-936: under three fixed hash seeds, each run checked, and the undescribed-role answers identical across them,
    # so no check passes by a lucky set order.
    seeded = {seed: probe(ROOT, seed) for seed in ("0", "1", "4242")}
    for got in seeded.values():
        candidate(got)
    labels = ("own auditors", "own auditor beside own implementers", "own only")
    check(all(seeded[seed][label] == seeded["0"][label] for seed in seeded for label in labels),
          f"the refusals read the same under every hash seed: {[(s, seeded[s]['own auditors']) for s in seeded]}")
    print(f"new_project_custom_roles_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
