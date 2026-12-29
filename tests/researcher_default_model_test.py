"""SYRD-889 / SYRD-1034: a new Researcher defaults to agy with Gemini Neon (Low), and Gemini Hydrogen is retired.

The User, 2026-12-20/21: "hydrogen has been superceded by helium", "thinking researcher should be neon low", and
"hydrogen is being superceded by helium so it should be retired". Pinned here, wherever Switchyard supplies the
Researcher default or refuses a retired Hydrogen model:

* **the agy fallback catalog** records `gemini-4-neon-low` as the Researcher's default and `gemini-helium-high` as
  the Hydrogen replacement, removes Hydrogen, keeps `gemini-3.7-flash-high` first so every other agy role's default
  does not move, and bumps the catalog version and date;
* **`switchyard new`'s Research stage question**: choosing a Researcher offers agy first and preselects
  `gemini-4-neon-low`, from the recorded catalog and from a live `agy models` that lists it anywhere (while hiding
  and refusing any Hydrogen model even when live `agy models` still lists it); no effort is asked on agy; any other
  runtime is offered as before (Claude: Opus 5.5 at high; Codex: its own first model); the plan's record carries
  the choice;
* **`team-launcher <project> design --researcher-runtime agy`** without a model records `gemini-4-neon-low`;
* **the launcher settings `research-stage enable` gives a new Researcher**: Neon Low on agy, effort removed; a named
  model wins; on any other runtime with no model, nothing (the template's stay, as before); and a Researcher turned
  back on on another runtime than its retired entry ran starts from the template's model and effort again;
* **sign-in**: a Researcher projected on agy, the tenant's only agy role, gets agy's sign-in step in `switchyard
  new`'s first-run phase, and `new`'s CLI checks are handed its runtime;
* **retire Hydrogen**: all four Hydrogen levels map to their Helium counterparts in `RETIRED_MODELS` and
  `RETIRED_DEFAULT_MODELS`, are NOT exempted by `RETIRED_DEFAULT_SINCE_CATALOG`, and are refused (naming the exact
  Helium replacement) on every new-configuration path: `switchyard new` (interactive recorded & live catalog, preset,
  design artifact, `new_project_command`, `design`), `research-stage enable --model`, `set-role-runtime --model`
  (plus `role_runtime` preflight, `reconcile-role-models --model`, and stopped-project model repair), and a workflow
  document's `fallbacks`.

The real `switchyard research-stage` command is also driven in research_stage_test.py, and the upgrade migration of
an explicitly-chosen Hydrogen Researcher is driven in role_model_selection_test.py.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

from scripts import project_role_runtime  # noqa: E402
from scripts import research_onboarding as onboarding  # noqa: E402
from scripts import role_model_selection, role_runtime, stopped_project_model_repair  # noqa: E402
from scripts import team_launcher as launcher  # noqa: E402
from scripts import workflow_manage  # noqa: E402
from scripts.ticket_board import research_stage as rs  # noqa: E402
from scripts.ticket_board import router_setup  # noqa: E402
from scripts.ticket_board import runtime_catalog as catalog  # noqa: E402
from scripts.ticket_board import workflow_config  # noqa: E402
import offline_model_list  # noqa: E402,F401  (no public model list is fetched, SYRD-1096)

CHECKS = 0
NEON_LOW = "gemini-4-neon-low"
HELIUM_HIGH = "gemini-helium-high"
HYDROGEN_TO_HELIUM = (
    ("gemini-4-hydrogen-low", "gemini-helium-low"),
    ("gemini-4-hydrogen-medium", "gemini-helium-medium"),
    ("gemini-4-hydrogen-high", "gemini-helium-high"),
    ("gemini-4-hydrogen-xhigh", "gemini-helium-xhigh"),
)


def check(condition: object, detail: object) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


def test_the_agy_catalog_records_the_researcher_default_and_retires_hydrogen() -> None:
    agy = [choice.value for choice in catalog.RECORDED_MODELS["agy"]]
    check(NEON_LOW in agy, f"agy's recorded catalog has {NEON_LOW}: {agy}")
    check(HELIUM_HIGH in agy, f"agy's recorded catalog has {HELIUM_HIGH}: {agy}")
    check(not any("hydrogen" in m for m in agy), f"Hydrogen is removed from agy's recorded catalog: {agy}")
    neon_choice = next(c for c in catalog.RECORDED_MODELS["agy"] if c.value == NEON_LOW)
    helium_choice = next(c for c in catalog.RECORDED_MODELS["agy"] if c.value == HELIUM_HIGH)
    check(neon_choice.label == "Gemini Neon (Low)" and "Researcher's default" in neon_choice.description,
          f"Neon Low entry label and description: {neon_choice}")
    check(helium_choice.label == "Gemini Helium (High)", f"Helium High entry label: {helium_choice}")
    check(agy[0] == "gemini-4-neon-medium", f"and agy's first model is now Gemini Neon (Medium) (SYRD-1042): {agy}")
    check(rs.RESEARCHER_DEFAULT_RUNTIME == "agy" and rs.RESEARCHER_DEFAULT_MODEL == NEON_LOW,
          f"the Researcher's defaults: {rs.RESEARCHER_DEFAULT_RUNTIME} {rs.RESEARCHER_DEFAULT_MODEL}")
    check(not catalog.runtime_takes_effort("agy"), "agy takes no effort, so 'low' is part of the model id")
    check(catalog.CATALOG_VERSION == 8 and catalog.CATALOG_RECORDED == "2026-12-28",
          f"the recorded tables changed, so their version and date did: v{catalog.CATALOG_VERSION} "
          f"{catalog.CATALOG_RECORDED}")
    check(catalog.default_model("claude") == "claude-opus-5-6"
          and catalog.default_model("agy") == ""
          and catalog.picker_default_model("agy") == "gemini-4-neon-medium",
          "SYRD-1042 defaults: Opus 5.6 on Claude, Neon Medium in agy picker, agy's own in add-role")
    for old, new in HYDROGEN_TO_HELIUM:
        check(catalog.RETIRED_MODELS.get("agy", {}).get(old) == new,
              f"RETIRED_MODELS maps {old} -> {new}: {catalog.RETIRED_MODELS}")
        check(catalog.RETIRED_DEFAULT_MODELS.get("agy", {}).get(old) == new,
              f"RETIRED_DEFAULT_MODELS also maps {old} -> {new}: {catalog.RETIRED_DEFAULT_MODELS}")
        check(catalog.retired_model_replacement("agy", old) == new,
              f"retired_model_replacement('agy', {old!r}) == {new!r}")
        check(catalog.retired_default_replacement("agy", old) == new,
              f"retired_default_replacement('agy', {old!r}) == {new!r}")
        check(old not in catalog.RETIRED_DEFAULT_SINCE_CATALOG,
              f"RETIRED_DEFAULT_SINCE_CATALOG must not exempt retired model {old}")
        refusal = catalog.retired_model_refusal("agy", old)
        check(old in refusal and new in refusal, f"refusal names {old} and {new}: {refusal}")
    check(catalog.retired_model_replacement("claude", "claude-opus-5") == ""
          and catalog.retired_default_replacement("claude", "claude-opus-5") == "claude-opus-5-6"
          and catalog.retired_model_refusal("claude", "claude-opus-5") == "",
          "Opus 5 remains a retired default, never a retired model: explicit distinction holds")


def test_the_launcher_settings() -> None:
    check(rs.researcher_default_model("agy") == NEON_LOW, "on agy, Neon Low")
    check(rs.researcher_default_model("claude") == "" and rs.researcher_default_model("codex") == "",
          "on any other runtime, none of the Researcher's own")
    check(onboarding.researcher_launcher_settings("agy") == {"model": NEON_LOW, "effort": ""},
          f"enable on agy: Neon Low, and no effort: {onboarding.researcher_launcher_settings('agy')}")
    check(onboarding.researcher_launcher_settings("agy", model="gemini-helium-xhigh")
          == {"model": "gemini-helium-xhigh", "effort": ""}, "a named Helium model wins")
    check(onboarding.researcher_launcher_settings("claude") == {} and onboarding.researcher_launcher_settings("codex") == {},
          "another runtime with no model keeps the template's model and effort")
    check(onboarding.researcher_launcher_settings("claude", model=" claude-opus-5-5 ") == {"model": "claude-opus-5-5"},
          "a model named for Claude is set, its effort left alone")
    agy_entry = {"cli": ["agy"], "model": NEON_LOW}
    main_entry = {"cli": ["codex"], "model": "gpt-5.6-sol", "effort": "high"}
    claude_entry = {"cli": ["claude"], "model": "claude-opus-5-5", "effort": "high"}
    entry = onboarding.researcher_entry_settings
    check(entry("claude", retired=agy_entry, template=main_entry) == {"model": "", "effort": ""},
          "turned on again on Claude after agy with codex template: model and effort cleared, never codex's or Neon Low")
    check(entry("claude", retired=agy_entry, template=claude_entry) == {"model": "claude-opus-5-5", "effort": "high"},
          "turned on again on Claude after agy with claude template: same-CLI template's model and effort")
    check(entry("claude", model="claude-opus-5-5", retired=agy_entry, template=main_entry)
          == {"model": "claude-opus-5-5", "effort": ""},
          "a named model with another-CLI template clears template's effort")
    check(entry("claude", model="claude-sonnet-5", retired=agy_entry, template=claude_entry)
          == {"model": "claude-sonnet-5", "effort": "high"},
          "a named model over a same-CLI template's effort")
    check(entry("agy", retired={"cli": ["claude"], "model": "claude-opus-5-5", "effort": "high"}, template=main_entry)
          == {"model": NEON_LOW, "effort": ""}, "back on agy after Claude: Neon Low and no effort")
    check(entry("codex", retired={"cli": ["codex"], "model": "kept"}, template=main_entry) == {},
          "the same runtime as its retired entry keeps its own settings")
    check(entry("agy", retired={"cli": ["agy"], "model": "gemini-helium-high"}, template=main_entry) == {"effort": ""},
          "the same runtime on agy keeps its retired model and clears effort")
    check(entry("codex", retired=None, template=main_entry) == {"model": "gpt-5.6-sol", "effort": "high"},
          "first enable on same CLI as template takes template's model and effort")
    check(entry("claude", retired=None, template=main_entry) == {"model": "", "effort": ""},
          "first enable on another CLI than template clears model and effort")


class Asked:
    """The answers a person types, in order, and every prompt they were shown."""

    def __init__(self, *answers: str) -> None:
        self.answers = list(answers)
        self.prompts: list[str] = []

    def __call__(self, prompt: str) -> str:
        self.prompts.append(prompt)
        if not self.answers:
            raise AssertionError(f"FAILED CHECK: a question nobody expected: {prompt!r}")
        return self.answers.pop(0)


def choose(asked: Asked, *, runner=None):
    out: list[str] = []
    chosen = onboarding.prompt_research(["main", "ops"], runner=runner, owner_args=(),
                                        unverified_because="" if runner else "not yet", input_func=asked,
                                        print_func=out.append)
    return chosen, out


def test_new_offers_agy_and_neon_low_first() -> None:
    field = onboarding.research_field(["main", "ops"])
    researcher = next(choice for choice in field.choices if choice.value == "researcher")
    check("agy" in researcher.description and "Gemini Neon (Low)" in researcher.description,
          f"the menu says where a Researcher starts: {researcher.description}")
    check(onboarding.RESEARCHER_DEFAULT_CLI == "agy", "agy is the runtime offered first")

    asked = Asked("4", "")
    chosen, out = choose(asked)
    check(chosen == launcher.RoleSelection(rs.RESEARCHER_ROLE, "agy", model=NEON_LOW, effort=""),
          f"Enter, Enter: a Researcher on agy with Neon Low and no effort: {chosen}")
    check(len(asked.prompts) == 2 and not any("effort" in p for p in asked.prompts),
          f"no effort is asked on agy: {asked.prompts}")
    check(asked.prompts[1] == "researcher model [Gemini Neon (Low)]: ",
          f"one question, Enter's answer shown in it: agy's Neon Low (SYRD-1096): {asked.prompts}")
    rest, record = onboarding.split_role_plan([chosen])
    check(rest == () and record == (("stage", "researcher"), ("runtime", "agy"), ("model", NEON_LOW)),
          f"and the plan records it: {record}")

    # A live `agy models` in the owner's account, listing Neon Low after others and still listing Hydrogen:
    # Neon Low is preselected, and Hydrogen is hidden from the offered menu.
    listing = (
        "gemini-3.7-flash-high  Gemini 3.7 Flash\n"
        "gemini-4-hydrogen-low  Gemini 4 Hydrogen (Low)\n"
        "gemini-4-hydrogen-high  Gemini 4 Hydrogen (High)\n"
        f"{NEON_LOW}  Gemini Neon (Low)\n"
        f"{HELIUM_HIGH}  Gemini Helium (High)\n"
    )

    def runner(argv, **_kwargs):
        return subprocess.CompletedProcess(argv, 0 if argv[-2:] == ["agy", "models"] else 1, listing, "")

    chosen, out = choose(Asked("4", ""), runner=runner)
    check(chosen.model == NEON_LOW and any("lists read in this account" in line and "Antigravity" in line for line in out),
          f"from the account's own list too: {chosen} {out[-2:]}")
    check(not any("gemini-4-hydrogen" in line for line in out),
          f"live agy models listing Hydrogen still hides it from the picker: {out}")

    chosen, _ = choose(Asked("4", "Claude Opus 5.6", ""))
    check(chosen == launcher.RoleSelection(rs.RESEARCHER_ROLE, "claude", model="claude-opus-5-6", effort="high"),
          f"choosing Claude offers Opus 5.6 at high (SYRD-1042): {chosen}")
    chosen, _ = choose(Asked("4", catalog.RECORDED_MODELS["codex"][0].label, ""))
    check(chosen.cli == "codex" and chosen.model == catalog.RECORDED_MODELS["codex"][0].value,
          f"and Codex its own first model: {chosen}")
    chosen, _ = choose(Asked("4", HELIUM_HIGH))
    check(chosen.model == HELIUM_HIGH, f"Helium High is offered and selectable: {chosen}")


def test_design_records_the_default() -> None:
    from scripts import project_design_command as design

    def no_input(prompt: str) -> str:
        raise AssertionError(f"FAILED CHECK: design asked {prompt!r} with every answer given")

    with tempfile.TemporaryDirectory(prefix="syrd1034-design.") as tmp:
        recorded = {}
        repo = Path(tmp) / "repo"
        repo.mkdir()
        for name, model in (("plain", None), ("named", "gemini-helium-medium")):
            artifact = Path(tmp) / f"{name}.project.json"
            code = design.design_project_command(
                "rsd", artifact_path=artifact, design_document=Path(tmp) / f"{name}-design.md", design_title="RSD",
                design_body="A project.", repository=repo, remote="origin", default_branch="main",
                worktree_policy="shared", owner_user="rsd-agent", ticket_prefix="RSD", implementer_roles=["main", "ops"],
                push_policy="director-main-only", audit_signoff=True, needs_inspection=False, needs_user_signoff=False,
                board_service_traversal=True, supplementary_groups=[], linger=True, owner_shell="fish",
                researcher_runtime="agy", researcher_model=model, input_func=no_input, print_func=lambda _l: None)
            check(code == 0, f"design {name} succeeds: {code}")
            recorded[name] = json.loads(artifact.read_text())["project"].get("research")
    check(recorded["plain"] == {"stage": "researcher", "runtime": "agy", "model": NEON_LOW},
          f"--researcher-runtime agy alone records Neon Low: {recorded['plain']}")
    check(recorded["named"]["model"] == "gemini-helium-medium", f"a named Helium model wins: {recorded['named']}")


def test_an_agy_researcher_signs_in() -> None:
    from team_launcher_test_helpers import FirstRunAuthRunner, _write_first_run_auth_config
    from scripts.workflow_launcher import project_roles
    from documentation_gate_board_test import example

    # The projection `new` and `enable` write: the Researcher's entry runs agy, whatever its template ran.
    raw = {"project": "pgu", "roles": [{"role": "main", "cli": ["codex"], "model": "gpt-5.6-sol", "effort": "high"}]}
    projected = project_roles(raw, rs.with_research_stage(example(), researcher={"runtime": "agy", "slot": None}))
    entry = next(r for r in projected["roles"] if r["role"] == rs.RESEARCHER_ROLE)
    check(entry["cli"] == ["agy"], f"the projected Researcher runs agy: {entry['cli']}")

    with tempfile.TemporaryDirectory(prefix="syrd1034-signin.") as tmp:
        tmp_path = Path(tmp)
        home = tmp_path / "home" / "otto-agent"
        home.mkdir(parents=True)
        config = launcher.load_project_config("otto", _write_first_run_auth_config(
            tmp_path, roles=[("director", "claude"), ("main", "codex"), (rs.RESEARCHER_ROLE, "agy")],
            role_models={rs.RESEARCHER_ROLE: NEON_LOW}))
        runner = FirstRunAuthRunner(unauthenticated_clis={"agy"}, model_catalogs={"agy": [NEON_LOW]})
        manifest = launcher.build_first_run_setup_manifest(config, owner_user="otto-agent", owner_home=home,
                                                           runner=runner)
    agy = [step for step in manifest.login_steps if step.cli == "agy"]
    check(len(agy) == 1 and agy[0].roles == (rs.RESEARCHER_ROLE,) and list(agy[0].command) == ["agy"],
          f"the tenant's only agy role, the Researcher, gets agy's sign-in step: {manifest.login_steps}")
    research = (("stage", "researcher"), ("runtime", "agy"), ("model", NEON_LOW))
    check(onboarding.with_researcher_cli((("director", "claude"), ("main", "codex")), research)[-1]
          == (rs.RESEARCHER_ROLE, "agy"), "and new's CLI checks are handed its runtime")


def test_new_configuration_refuses_hydrogen_everywhere() -> None:
    """SYRD-1034: every new-configuration path refuses Hydrogen and names its Helium replacement."""
    from documentation_gate_board_test import example
    from scripts import documentation_onboarding, project_design_command as design, router_onboarding

    # 1. `switchyard new` interactive picker (recorded and live catalog, direct entry, custom entry, and preset).
    live_with_hydrogen = "\n".join([
        "gemini-3.7-flash-high",
        NEON_LOW,
        *(old for old, _ in HYDROGEN_TO_HELIUM),
        *(new for _, new in HYDROGEN_TO_HELIUM),
    ]) + "\n"

    def live_runner(argv, **_kwargs):
        return subprocess.CompletedProcess(argv, 0 if argv[-2:] == ["agy", "models"] else 1, live_with_hydrogen, "")

    for runner_label, r in (("recorded", None), ("live", live_runner)):
        # Typing Hydrogen directly at the model prompt refuses naming Helium, then accepting Helium succeeds.
        chosen, out = choose(Asked("4", "gemini-4-hydrogen-high", "gemini-helium-high"), runner=r)
        check(chosen.model == "gemini-helium-high"
              and any("gemini-4-hydrogen-high" in l and "gemini-helium-high" in l for l in out),
              f"new ({runner_label}) direct Hydrogen entry refused naming Helium: {chosen} {out}")
        # Typing Hydrogen through `c` (custom) refuses naming Helium, then typing Helium succeeds.
        # A typed name the recorded list has not got also asks which way runs it (SYRD-1096).
        chosen, out = choose(Asked("4", "c", "gemini-4-hydrogen-low", "gemini-helium-low", "Antigravity"), runner=r)
        check(chosen.model == "gemini-helium-low"
              and any("gemini-4-hydrogen-low" in l and "gemini-helium-low" in l for l in out),
              f"new ({runner_label}) custom Hydrogen entry refused naming Helium: {chosen} {out}")
    # Preset on `_model_field` refuses Hydrogen naming Helium.
    field = launcher._model_field("main", runner=live_runner, print_func=lambda _l: None)
    for old, new in HYDROGEN_TO_HELIUM:
        try:
            launcher.terminal_select.select_one(field, {"runtime": "agy"}, preset=old, interactive=False,
                                                print_func=lambda _l: None)
            refused = ""
        except ValueError as exc:
            refused = str(exc)
        check(old in refused and new in refused, f"new preset {old} refused naming {new}: {refused!r}")

    # 2. `switchyard new --from` (design artifact) and `team-launcher design` and `new_project_command`.
    with tempfile.TemporaryDirectory(prefix="syrd1034-refuse.") as tmp:
        tmp_path = Path(tmp)
        repo = tmp_path / "repo"
        repo.mkdir()
        (tmp_path / "design.md").write_text("# d\n")
        # 2a. `team-launcher design --researcher-runtime agy --researcher-model gemini-4-hydrogen-*`
        for old, new in HYDROGEN_TO_HELIUM:
            art = tmp_path / f"design-{old}.project.json"
            try:
                design.design_project_command(
                    "rsd", artifact_path=art, design_document=tmp_path / "design.md", design_title="RSD",
                    design_body="A project.", repository=repo, remote="origin", default_branch="main",
                    worktree_policy="shared", owner_user="rsd-agent", ticket_prefix="RSD",
                    implementer_roles=["main", "ops"], push_policy="director-main-only", audit_signoff=True,
                    needs_inspection=False, needs_user_signoff=False, board_service_traversal=True,
                    supplementary_groups=[], linger=True, owner_shell="fish",
                    researcher_runtime="agy", researcher_model=old,
                    input_func=lambda p: (_ for _ in ()).throw(AssertionError(p)), print_func=lambda _l: None)
                refused = ""
            except SystemExit as exc:
                refused = str(exc)
            check(old in refused and new in refused and not art.exists(),
                  f"design refuses {old} naming {new} and writes nothing: {refused!r}")

        # 2b. Artifact loader refuses Hydrogen in role_models, research, router, documentation.
        base_artifact = {
            "schema": launcher.PROJECT_DESIGN_ARTIFACT_SCHEMA,
            "design_document": str(tmp_path / "design.md"),
            "project": {
                "slug": "p1034", "name": "P1034", "ticket_prefix": "P1034", "owner_user": "p1034-agent",
                "repository": str(repo), "roles": ["main", "ops"], "audit_roles": ["audit"],
                "role_clis": {"main": "agy", "ops": "codex", "audit": "claude", "director": "claude"},
            },
        }
        artifact_cases = [
            ("role_models", {"role_models": {"main": "gemini-4-hydrogen-low"}}, "gemini-4-hydrogen-low", "gemini-helium-low"),
            ("research", {"research": {"stage": "researcher", "runtime": "agy", "model": "gemini-4-hydrogen-high"}},
             "gemini-4-hydrogen-high", "gemini-helium-high"),
            ("router", {"router": {"enabled": True, "runtime": "agy", "model": "gemini-4-hydrogen-medium"}},
             "gemini-4-hydrogen-medium", "gemini-helium-medium"),
            ("documentation", {"documentation": {"gate": "librarian", "runtime": "agy", "model": "gemini-4-hydrogen-xhigh"}},
             "gemini-4-hydrogen-xhigh", "gemini-helium-xhigh"),
        ]
        for label, extra, old, new in artifact_cases:
            doc = json.loads(json.dumps(base_artifact))
            doc["project"].update(extra)
            art = tmp_path / f"{label}.project.json"
            art.write_text(json.dumps(doc))
            try:
                launcher.load_project_design_artifact(art, expected_project="p1034")
                refused = ""
            except SystemExit as exc:
                refused = str(exc)
            check(old in refused and new in refused,
                  f"new --from artifact ({label}) refuses {old} naming {new}: {refused!r}")

        # 2c. Direct `new_project_command` with `role_models` on agy refuses Hydrogen before creating anything.
        ok_art = tmp_path / "clean.project.json"
        ok_art.write_text(json.dumps(base_artifact))
        try:
            launcher.new_project_command(
                "p1034", from_artifact=ok_art, role_models={"main": "gemini-4-hydrogen-high"},
                dry_run=True, print_func=lambda _l: None)
            refused = ""
        except SystemExit as exc:
            refused = str(exc)
        check("gemini-4-hydrogen-high" in refused and "gemini-helium-high" in refused,
              f"new_project_command refuses Hydrogen role_models naming Helium: {refused!r}")

    # 3. `research-stage enable --model` (and `researcher_launcher_settings`, `router_launcher_settings`).
    for old, new in HYDROGEN_TO_HELIUM:
        try:
            onboarding.researcher_launcher_settings("agy", model=old)
            refused = ""
        except ValueError as exc:
            refused = str(exc)
        check(old in refused and new in refused, f"researcher_launcher_settings refuses {old} naming {new}: {refused!r}")
        try:
            router_setup.router_launcher_settings("agy", model=old)
            refused = ""
        except ValueError as exc:
            refused = str(exc)
        check(old in refused and new in refused, f"router_launcher_settings refuses {old} naming {new}: {refused!r}")

    # Through `_document_with_research_stage` (what `switchyard research-stage <p> enable --model` invokes before any write):
    import argparse

    class RefusalParser(argparse.ArgumentParser):
        def error(self, message: str) -> None:
            raise ValueError(message)

    for old, new in HYDROGEN_TO_HELIUM:
        parser = RefusalParser()
        args = argparse.Namespace(
            operation="enable-research-stage", role=None, runtime=None, template_role=None,
            research_directory=None, model=old,
        )
        try:
            workflow_manage._document_with_research_stage({"document": example()}, args, parser)
            refused = ""
        except ValueError as exc:
            refused = str(exc)
        check(old in refused and new in refused,
              f"research-stage enable --model {old} refused naming {new}: {refused!r}")

    # 4. `set-role-runtime --model` (even when live `agy models` still lists Hydrogen!), plus preflight, reconcile,
    #    and stopped-project repair.
    with tempfile.TemporaryDirectory(prefix="syrd1034-srr.") as tmp:
        tmp_path = Path(tmp)
        cfg_path = tmp_path / "p1034.json"
        cfg_path.write_text(json.dumps({
            "project": "p1034",
            "roles": [
                {"role": "director", "cli": ["claude"], "model": "claude-opus-5-5", "slot": 0,
                 "workdir": str(tmp_path / "wt-director")},
                {"role": "researcher", "cli": ["agy"], "model": NEON_LOW, "detached": True,
                 "workdir": str(tmp_path / "wt-researcher")},
            ],
        }))
        cfg = launcher.load_project_config("p1034", cfg_path)
        for old, new in HYDROGEN_TO_HELIUM:
            switch_calls: list[dict] = []

            def fake_switch(*_a, **kw):
                switch_calls.append(kw)
                return SimpleNamespace(configured_changed=False, forced=False, reason="", describe=lambda: "ok")

            with mock.patch.object(role_runtime, "switch_role_runtime", side_effect=fake_switch):
                try:
                    project_role_runtime.set_project_role_runtime_command(
                        cfg, config_path=cfg_path, role_name="researcher", runtime="agy", model=old,
                        runner=live_runner, interactive=False, print_func=lambda _l: None)
                    refused = ""
                except SystemExit as exc:
                    refused = str(exc)
            check(not switch_calls and old in refused and new in refused,
                  f"set-role-runtime --model {old} refused naming {new} (even when live agy lists it): {refused!r} calls={switch_calls}")
        # Direct `role_runtime.preflight` also blocks Hydrogen naming Helium.
        preflight, _doc = role_runtime.preflight(
            cfg, config_path=cfg_path, role_name="researcher", runtime="agy", model="gemini-4-hydrogen-medium",
            runner=live_runner, workflow_reader=lambda **_k: ({}, 0), busy_check=lambda *_a, **_k: False)
        check(not preflight.ok
              and any("gemini-4-hydrogen-medium" in b and "gemini-helium-medium" in b for b in preflight.blockers),
              f"role_runtime preflight blocks Hydrogen naming Helium: {preflight.blockers}")
        # `reconcile-role-models --model` refuses Hydrogen naming Helium.
        try:
            role_model_selection.reconcile_role_models_command(
                cfg, config_path=cfg_path, roles=["researcher"], model="gemini-4-hydrogen-xhigh",
                runner=live_runner, print_func=lambda _l: None)
            refused = ""
        except SystemExit as exc:
            refused = str(exc)
        check("gemini-4-hydrogen-xhigh" in refused and "gemini-helium-xhigh" in refused,
              f"reconcile-role-models --model refuses Hydrogen naming Helium: {refused!r}")
        # Stopped-project model repair refuses Hydrogen naming Helium.
        checks = role_runtime.RuntimePreflight(
            project="p1034", role="researcher", current_runtime="agy", requested_runtime="agy",
            visible_slots=(), detached=True, busy=False, workflow_revision=0,
            current_model=NEON_LOW, requested_model="gemini-4-hydrogen-low",
        )
        with mock.patch.object(stopped_project_model_repair, "session_problem", return_value=""):
            try:
                stopped_project_model_repair.check_repair(
                    cfg, checks, effort=None, force=False, runner=live_runner)
                refused = ""
            except role_runtime.RoleRuntimeRefusal as exc:
                refused = str(exc)
        check("gemini-4-hydrogen-low" in refused and "gemini-helium-low" in refused,
              f"stopped-project model repair refuses Hydrogen naming Helium: {refused!r}")

    # 5. Workflow document's `fallbacks`: reading/validating a stored document with Hydrogen succeeds (so the
    #    listener and projection never crash on pre-existing workflows), while every new-document submission path
    #    refuses every Hydrogen level naming its Helium replacement and accepts Helium / Neon Low.
    from scripts import new_project_workflow
    from scripts.ticket_board import provider_fallback

    base_wf = example()
    for r in base_wf["roles"]:
        if r["name"] == "main":
            r["runtime"] = "agy"
            r["ephemeral"] = True
    for old, new in HYDROGEN_TO_HELIUM:
        bad = json.loads(json.dumps(base_wf))
        next(r for r in bad["roles"] if r["name"] == "main")["fallbacks"] = [{"runtime": "agy", "model": old}]
        workflow_config.validate(bad)
        try:
            provider_fallback.refuse_retired_role_fallbacks(bad)
            refused = ""
        except ValueError as exc:
            refused = str(exc)
        check(old in refused and new in refused,
              f"new workflow fallbacks refusal catches {old} naming {new}: {refused!r}")
    with tempfile.TemporaryDirectory(prefix="syrd1034-wfval.") as tmp:
        bad = json.loads(json.dumps(base_wf))
        next(r for r in bad["roles"] if r["name"] == "main")["fallbacks"] = [
            {"runtime": "agy", "model": "gemini-4-hydrogen-high"}
        ]
        bad_file = Path(tmp) / "wf.json"
        bad_file.write_text(json.dumps(bad))
        try:
            workflow_manage.main(["validate", "--document", str(bad_file)])
            refused = ""
        except ValueError as exc:
            refused = str(exc)
        check("gemini-4-hydrogen-high" in refused and "gemini-helium-high" in refused,
              f"workflow_manage validate refuses Hydrogen fallback naming Helium: {refused!r}")
        # `switchyard new` workflow composition refuses Hydrogen fallbacks before creating anything.
        fake_plan = SimpleNamespace(workflow=bad, project="p1034", implementer_roles=("main", "ops"))
        try:
            new_project_workflow.compose(fake_plan, role_clis=(("director", "claude"), ("main", "agy")),
                                         repository=Path(tmp), print_func=lambda _l: None)
            refused = ""
        except SystemExit as exc:
            refused = str(exc)
        check("gemini-4-hydrogen-high" in refused and "gemini-helium-high" in refused,
              f"new_project_workflow refuses Hydrogen fallback naming Helium: {refused!r}")
    good = json.loads(json.dumps(base_wf))
    next(r for r in good["roles"] if r["name"] == "main")["fallbacks"] = [
        {"runtime": "agy", "model": NEON_LOW},
        {"runtime": "agy", "model": HELIUM_HIGH},
    ]
    workflow_config.validate(good)
    provider_fallback.refuse_retired_role_fallbacks(good)
    check(True, "workflow fallbacks accepts Neon Low and Helium High")


def test_stored_hydrogen_fallback_listener_and_board_migration() -> None:
    """SYRD-1034 (Audit F1): a workflow already stored with a Hydrogen fallback never crashes the listener or
    projection or blocks unrelated workflow edits; adding a new Hydrogen fallback is refused; and
    `migrate-director-onboarding` (run by `switchyard finish-upgrade`) moves the board's stored fallback to Helium."""
    import contextlib
    import io
    import os
    import threading
    import time
    import psycopg
    import ticket_board_write_api_test as fixture
    from assigned_implementation_queue_test import build_board, workflow
    from scripts import project_onboarding
    from scripts.ticket_board import notify_listener as nl
    from scripts.workflow_launcher import project_roles, projection_files
    from temporary_cluster import temporary_cluster

    for key in [k for k in os.environ if k.startswith(("TICKET_BOARD_", "PGU_TICKET_BOARD_", "DIRECTORCTL"))]:
        os.environ.pop(key)

    doc = workflow(ROOT)
    for role in doc["roles"]:
        if role["name"] == "main":
            role["runtime"] = "agy"
            role["ephemeral"] = True
            role["fallbacks"] = [{"runtime": "agy", "model": "gemini-4-hydrogen-high"}]
    doc["migrations"] = {project_onboarding.DIRECTOR_ONBOARDING_MIGRATION: True}
    doc = workflow_config.validate(doc, project="pgu")

    with tempfile.TemporaryDirectory(prefix="syrd1034-livefb.") as tmp_str:
        tmp = Path(tmp_str)
        with temporary_cluster(prefix="syrd1034-pg-", shutdown="immediate") as cluster:
            admin = build_board(fixture, cluster, ROOT, "board")
            service_url = fixture.conninfo(cluster.socket_dir, cluster.port, "board", fixture.SERVICE_ROLE)
            listener_url = fixture.conninfo(cluster.socket_dir, cluster.port, "board", "ticket_board_listener")
            # Store the pre-existing Hydrogen fallback workflow directly in Postgres, as main accepted before SYRD-1034.
            with psycopg.connect(service_url) as sconn:
                sconn.execute("SELECT set_config('ticket_board.caller_role', 'director', true)")
                sconn.execute("SELECT set_config('ticket_board.project', 'pgu', true)")
                sconn.execute(
                    "SELECT ticket_board.apply_declared_workflow(%s::jsonb, 0)",
                    (json.dumps(doc),),
                )
            app = fixture.TicketBoardApp(
                cluster.root / "frames", cluster.root / "assets",
                project="pgu", ticket_prefix="PGU", database_url=service_url,
            )
            server = fixture.TicketBoardServer(("127.0.0.1", 0), app, director_notifier=fixture.QuietNotifier(),
                                               write_token="syrd1034-test-token")
            fixture.TEST_WRITE_TOKEN = server.write_token
            threading.Thread(target=server.serve_forever, daemon=True).start()
            base_url = f"http://127.0.0.1:{server.server_port}"
            try:
                # 1. Listener reads the stored workflow without crashing and delivers "PGU-1 entered Analysis".
                fixture.post_json(
                    base_url, "/api/tickets/actions/create_ticket",
                    {"title": "Stored fallback delivery check", "body": "Verify listener runs", "assignee": "director"},
                    caller="user", expect=201,
                )
                state_dir = tmp / "pane-state"
                state_dir.mkdir()
                store = nl.PaneHookStateStore(state_dir)
                store.write("pgu-director:0.0", "idle", source="claude.Stop", now=time.time())
                delivered: list[tuple[str, str]] = []
                listener = nl.TicketBoardNotifyListener(
                    conninfo=listener_url,
                    sender=lambda target, message: delivered.append((target, message)),
                    activity_gate=lambda _t: False,
                    target_exists=lambda _t: True,
                    poll_seconds=0,
                )
                listener.listen_once(max_notifications=1)
                check(listener.workflow is not None, "listener loaded stored Hydrogen fallback workflow")
                check(any("PGU-1" in msg for _t, msg in delivered),
                      f"listener delivered PGU-1 notice despite stored Hydrogen fallback: {delivered}")

                # 2. `project_roles` succeeds on the stored Hydrogen fallback document.
                provision = tmp / ".switchyard" / "provision"
                provision.mkdir(parents=True)
                (tmp / "repo").mkdir()
                config_path = provision / "pgu.json"
                layout_path = provision / "pgu-konsole-layout.json"
                layout_path.write_text(json.dumps(launcher._new_project_layout_payload(3), indent=2, sort_keys=True) + "\n")
                raw_cfg = {
                    "project": "pgu", "board_url": base_url, "repository": str(tmp / "repo"),
                    "layout": str(layout_path),
                    "roles": [
                        {"role": "director", "cli": ["claude"], "slot": 0, "workdir": str(tmp / "wt-director")},
                        {"role": "main", "cli": ["agy"], "model": "gemini-4-neon-high", "slot": 1,
                         "workdir": str(tmp / "wt-main")},
                        {"role": "audit", "cli": ["claude"], "slot": 2, "workdir": str(tmp / "wt-audit")},
                    ],
                }
                projected = project_roles(raw_cfg, doc)
                check(any(r["role"] == "main" for r in projected["roles"]),
                      "workflow_launcher.project_roles succeeds on stored Hydrogen fallback")
                config_path.write_text(json.dumps(projected, indent=2, sort_keys=True) + "\n")
                for p, text in projection_files(config_path, doc, raw=projected).items():
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text(text)

                # 3. Unrelated workflow change succeeds; adding a NEW Hydrogen fallback is refused naming Helium.
                unrelated = json.loads(json.dumps(doc))
                next(r for r in unrelated["roles"] if r["name"] == "main")["onboarding_prompt"] = "Updated remit."
                try:
                    applied_unrelated = app.apply_workflow(unrelated, expected_revision=1, dry_run=False,
                                                           caller_role="director")
                    unrelated_err = ""
                except ValueError as exc:
                    applied_unrelated = {}
                    unrelated_err = str(exc)
                check(not unrelated_err and applied_unrelated.get("revision") == 2,
                      f"unrelated workflow edit succeeds with stored Hydrogen fallback: {applied_unrelated} {unrelated_err!r}")

                new_fb = json.loads(json.dumps(unrelated))
                next(r for r in new_fb["roles"] if r["name"] == "main")["fallbacks"].append(
                    {"runtime": "agy", "model": "gemini-4-hydrogen-low"}
                )
                try:
                    app.apply_workflow(new_fb, expected_revision=2, dry_run=False, caller_role="director")
                    refused = ""
                except ValueError as exc:
                    refused = str(exc)
                check("gemini-4-hydrogen-low" in refused and "gemini-helium-low" in refused,
                      f"adding new Hydrogen fallback is refused naming Helium: {refused!r}")

                # 4. `director_onboarding_state` flags pending, and `migrate-director-onboarding` moves it to Helium.
                cfg = launcher.load_project_config("pgu", config_path)
                state, reason = project_onboarding.director_onboarding_state(cfg, config_path=config_path)
                check(state == "pending" and "gemini-4-hydrogen-high" in reason and "gemini-helium-high" in reason,
                      f"director_onboarding_state reports pending retired fallback: {state!r} {reason!r}")

                proc = subprocess.run(
                    [sys.executable, "-B", str(ROOT / "scripts" / "workflow_manage.py"),
                     "migrate-director-onboarding", "--board-url", base_url,
                     "--config", str(config_path), "--caller-role", "director"],
                    cwd=ROOT, capture_output=True, text=True,
                    env={"PATH": "/usr/bin:/bin", "HOME": str(tmp), "LANG": "C.UTF-8",
                         "TICKET_BOARD_WRITE_TOKEN": server.write_token,
                         "TICKET_BOARD_CALLER_ROLE": "director"},
                )
                check(proc.returncode == 0
                      and "moved pgu's main fallback (agy) from gemini-4-hydrogen-high, a retired model, to gemini-helium-high"
                      in proc.stderr,
                      f"migrate-director-onboarding moved stored fallback and reported it: rc={proc.returncode} "
                      f"out={proc.stdout!r} err={proc.stderr!r}")
                live_doc = app.workflow_configuration()
                main_fb = next(r for r in live_doc["roles"] if r["name"] == "main")["fallbacks"]
                check(main_fb == [{"runtime": "agy", "model": "gemini-helium-high"}],
                      f"board workflow fallback moved to Helium: {main_fb}")
                saved_cfg = json.loads(config_path.read_text())
                check(any(m["from"] == "gemini-4-hydrogen-high" and m["to"] == "gemini-helium-high"
                          for m in (saved_cfg.get("retired_fallbacks_moved") or [])),
                      f"move recorded in config retired_fallbacks_moved: {saved_cfg.get('retired_fallbacks_moved')}")
                state_after, reason_after = project_onboarding.director_onboarding_state(cfg, config_path=config_path)
                check(state_after == "done",
                      f"director_onboarding_state is done after fallback migration: {state_after!r} {reason_after!r}")

                # 5. Now that the board no longer holds Hydrogen, re-adding it is refused naming Helium.
                re_add = json.loads(json.dumps(live_doc))
                next(r for r in re_add["roles"] if r["name"] == "main")["fallbacks"] = [
                    {"runtime": "agy", "model": "gemini-4-hydrogen-high"}
                ]
                try:
                    app.apply_workflow(re_add, expected_revision=3, dry_run=False, caller_role="director")
                    refused = ""
                except ValueError as exc:
                    refused = str(exc)
                check("gemini-4-hydrogen-high" in refused and "gemini-helium-high" in refused,
                      f"re-adding Hydrogen fallback after migration is refused naming Helium: {refused!r}")
            finally:
                server.shutdown()
                server.server_close()


def main() -> int:
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print(f"researcher_default_model_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
