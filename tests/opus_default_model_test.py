#!/usr/bin/env python3
"""SYRD-886: a new Claude role nobody chose a model for is configured with Opus 5.5, not Opus 5.

The User, 2026-11-26: "I would like the default version for opus to be 5.5 instead of 5". SYRD-778 had already put
`claude-opus-5-5` first in the runtime catalog, so `switchyard new` offered it. Two places still said Opus 5: the
bundled `config/team-launcher/pgu.json` (director, research and audit), and the catalog's description of Opus 5
("configured for director, research and audit"). `switchyard add-role` configured no model at all, so its Claude role
ran whatever the installed claude picked.

* **One default.** `runtime_catalog.default_model("claude")` is the catalog's first Claude model, `claude-opus-5-5`.
  Every other runtime keeps its own default (""). Opus 5 is still offered, as an explicit choice only.
* **`switchyard new`.** Its real role question (`_prompt_role_runtime_plan`) records `claude-opus-5-5` for a Claude
  role, both with Enter at a terminal and with nobody to ask. The real config writer then writes that model.
* **`switchyard add-role`.** The real command, against a real generated config in a temporary directory, writes
  `claude-opus-5-5` for a Claude role, and still no model for a Codex one.
* **The bundled config.** The real loader reads `config/team-launcher/pgu.json`, and every Claude role in it (director,
  research, audit) runs `claude-opus-5-5`. Nothing in it names Opus 5.

Guard-only (SYRD-808): `host_state_guard` refuses any read or exec of this host's Switchyard state and privileged
tools, and the last check fails on any reach. Files are written only under temporary directories; every command
add-role would run goes to a recording fake. Run it as an ordinary account, never as root.
"""

from __future__ import annotations

import sys as _sys
from pathlib import Path as _Path

_sys.path.insert(0, str(_Path(__file__).resolve().parent))
import host_state_guard  # noqa: E402  - before any production module: no host state (SYRD-808)

host_state_guard.install()

import json  # noqa: E402
import tempfile  # noqa: E402
from contextlib import redirect_stdout  # noqa: E402
from io import StringIO  # noqa: E402
from pathlib import Path  # noqa: E402

from team_launcher_test_helpers import KeywordRecordingFakeRunner, load_project_config, team_launcher  # noqa: E402

from model_policy_fixture import no_records  # noqa: E402
import offline_model_list  # noqa: E402,F401  (no public model list is fetched, SYRD-1096)

no_records()  # SYRD-1092: add-role and new read a project's record; this suite reads none of the host's

ROOT = Path(__file__).resolve().parents[1]
OPUS_5_6, OPUS_5_5, OPUS_5 = "claude-opus-5-6", "claude-opus-5-5", "claude-opus-5"
NEON_MEDIUM, NEON_LOW, FLASH_HIGH = "gemini-4-neon-medium", "gemini-4-neon-low", "gemini-3.7-flash-high"
CHECKS = 0


def check(condition: object, detail: str) -> None:
    global CHECKS
    CHECKS += 1
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")


def test_the_catalog_names_claude_and_agy_defaults() -> None:
    catalog = team_launcher.runtime_catalog
    check(catalog.CATALOG_VERSION == 8 and catalog.CATALOG_RECORDED == "2026-12-28",
          f"catalog bumped for SYRD-1231: v{catalog.CATALOG_VERSION} {catalog.CATALOG_RECORDED}")
    check(catalog.default_model("claude") == OPUS_5_6, f"Claude's default is Opus 5.6: {catalog.default_model('claude')!r}")
    offered_claude = catalog.model_catalog("claude").choices
    check(offered_claude[0].value == OPUS_5_6,
          f"Opus 5.6 is offered first for Claude: {[c.value for c in offered_claude]}")
    opus_5_5 = [c for c in offered_claude if c.value == OPUS_5_5]
    check(len(opus_5_5) == 1, f"Opus 5.5 is still offered as an explicit choice: {offered_claude}")
    opus_5 = [c for c in offered_claude if c.value == OPUS_5]
    check(len(opus_5) == 1 and "configured for" not in opus_5[0].description,
          f"Opus 5 is still offered, described as no role's configuration: {opus_5}")

    check(catalog.default_model("agy") == "",
          f"add-role leaves agy without a hardcoded model so accounts without Neon Medium never fail launch: {catalog.default_model('agy')!r}")
    check(catalog.picker_default_model("claude") == OPUS_5_6
          and catalog.picker_default_model("agy") == NEON_MEDIUM,
          f"picker defaults for switchyard new: claude={catalog.picker_default_model('claude')!r}, agy={catalog.picker_default_model('agy')!r}")
    offered_agy = catalog.model_catalog("agy").choices
    check(offered_agy[0].value == NEON_MEDIUM,
          f"Neon Medium is offered first for agy: {[c.value for c in offered_agy]}")
    check(any(c.value == FLASH_HIGH for c in offered_agy),
          f"gemini-3.7-flash-high is still offered as an explicit choice: {offered_agy}")
    check(catalog.retired_default_replacement("claude", OPUS_5) == OPUS_5_6,
          f"stale Opus 5 moves to Opus 5.6: {catalog.RETIRED_DEFAULT_MODELS}")
    check(catalog.retired_default_replacement("claude", OPUS_5_5) == ""
          and catalog.retired_model_replacement("claude", OPUS_5_5) == "",
          f"Opus 5.5 is not retired: {catalog.RETIRED_DEFAULT_MODELS} {catalog.RETIRED_MODELS}")
    check(catalog.retired_default_replacement("agy", FLASH_HIGH) == ""
          and catalog.retired_model_replacement("agy", FLASH_HIGH) == "",
          f"gemini-3.7-flash-high is not retired: {catalog.RETIRED_DEFAULT_MODELS} {catalog.RETIRED_MODELS}")
    others = {runtime: catalog.default_model(runtime) for runtime in ("codex", "agy", "hermes", "copilot", "")}
    check(set(others.values()) == {""}, f"every non-Claude runtime keeps its own default in add-role: {others}")
    other_pickers = {runtime: catalog.picker_default_model(runtime) for runtime in ("codex", "hermes", "copilot", "")}
    check(set(other_pickers.values()) == {""}, f"other runtimes keep catalog order in picker: {other_pickers}")


def test_new_configures_claude_and_agy_roles_from_recorded_and_live_catalogs() -> None:
    import subprocess
    from unittest import mock

    chosen = {}
    for role, interactive in (("director", True), ("audit", True), ("designer", False)):
        asked: list[str] = []
        plan = team_launcher._prompt_role_runtime_plan(
            role, default_cli="claude", interactive=interactive,
            input_func=lambda prompt: asked.append(prompt) or "", print_func=lambda _line: None)
        how = "Enter at a terminal" if interactive else "nobody to ask"
        check(plan.cli == "claude" and plan.model == OPUS_5_6,
              f"new, {role}, {how}: the role question records {OPUS_5_6}: {plan} {asked}")
        chosen[role] = plan.model

    # Recorded catalog: agy implementer and agy Inspector both take Gemini Neon (Medium).
    for role, interactive in (("app", True), ("inspector", True), ("inspector", False)):
        plan = team_launcher._prompt_role_runtime_plan(
            role, default_cli="agy", interactive=interactive,
            input_func=lambda _prompt: "", print_func=lambda _line: None)
        check(plan.cli == "agy" and plan.model == NEON_MEDIUM and plan.effort == "",
              f"new recorded, {role}, interactive={interactive}: records {NEON_MEDIUM}: {plan}")

    # Live catalog (`agy models` returning Neon Medium NOT first, even past page 1): Enter still takes Neon Medium.
    live_stdout = "\n".join([
        f"{FLASH_HIGH}  Gemini 3.7 Flash High",
        "gemini-3.7-pro  Gemini 3.7 Pro",
        *(f"gemini-filler-{i}  Filler {i}" for i in range(12)),
        f"{NEON_LOW}  Gemini Neon (Low)",
        f"{NEON_MEDIUM}  Gemini Neon (Medium)",
        "gemini-helium-high  Gemini Helium (High)",
    ]) + "\n"

    def live_runner(argv, **_kwargs):
        return subprocess.CompletedProcess(argv, 0, stdout=live_stdout, stderr="")

    for role, interactive in (("app", True), ("inspector", True), ("inspector", False)):
        shown: list[str] = []
        plan = team_launcher._prompt_role_runtime_plan(
            role, default_cli="agy", runner=live_runner, interactive=interactive,
            input_func=lambda _prompt: "", print_func=shown.append)
        check(plan.cli == "agy" and plan.model == NEON_MEDIUM and plan.effort == "",
              f"new live, {role}, interactive={interactive}: records {NEON_MEDIUM}: {plan}")

    # Live catalog without Neon Medium falls back to the first live model rather than inventing one.
    def live_without_neon(argv, **_kwargs):
        return subprocess.CompletedProcess(argv, 0, stdout=f"{FLASH_HIGH}\ngemini-3.7-pro\n", stderr="")

    fallback_plan = team_launcher._prompt_role_runtime_plan(
        "inspector", default_cli="agy", runner=live_without_neon, interactive=True,
        input_func=lambda _prompt: "", print_func=lambda _line: None)
    check(fallback_plan.model == FLASH_HIGH,
          f"live catalog lacking Neon Medium falls back to first live model: {fallback_plan}")

    # Whole `switchyard new` plan (recorded & live): Claude -> Opus 5.6, agy implementer -> Neon Medium,
    # Researcher -> Neon Low, Router -> Haiku 5.5 at high.
    for mode, runner in (("recorded", None), ("live", live_runner)):
        answers = iter([
            "n",                   # no designer
            "off",                 # ephemeral benches: off (SYRD-1259)
            "n",                   # no audit
            "1",                   # main (+ ops)
            "", "",                # director: Enter (Opus 5.6), high
            NEON_MEDIUM,           # main: the agy row, by name (SYRD-1096)
            NEON_MEDIUM,           # ops: the same
            "on", "", "",          # router: on, Enter (Haiku 5.5), high
            "off",                 # detective: off (SYRD-1231)
            "off",                 # documentation gate: off
            "researcher", "",      # research stage: researcher, Enter (Neon Low)
            "off",                 # plan gate: off
        ])
        with mock.patch.object(team_launcher, "_owner_account_exists", return_value=(runner is not None)):
            full_plan = team_launcher._prompt_switchyard_role_plan(
                runner=runner, owner_user="o1042-agent", owner_home=Path("/tmp/o1042"),
                input_func=lambda _p: next(answers), print_func=lambda _l: None)
        by_role = {sel.role: (sel.cli, sel.model, sel.effort) for sel in full_plan}
        check(by_role["director"] == ("claude", OPUS_5_6, "high"), f"{mode}: director -> Opus 5.6: {by_role}")
        check(by_role["main"] == ("agy", NEON_MEDIUM, ""), f"{mode}: main -> Neon Medium: {by_role}")
        check(by_role["ops"] == ("agy", NEON_MEDIUM, ""), f"{mode}: ops -> Neon Medium: {by_role}")
        check(by_role["router"] == ("claude", "claude-haiku-5-5", "high"), f"{mode}: router unchanged: {by_role}")
        check(by_role["researcher"] == ("agy", NEON_LOW, ""), f"{mode}: researcher -> Neon Low: {by_role}")

    with tempfile.TemporaryDirectory(prefix="syrd886-new.") as tmp:
        tmp_path = Path(tmp)
        (tmp_path / "source").mkdir()
        plan = team_launcher.build_plan(project="o886", owner_user=team_launcher.current_user_name(), port=18886,
                                        source_repo=tmp_path / "source", implementer_roles=("main",))
        payload = team_launcher._new_project_launcher_config_payload(
            plan, repository=tmp_path / "repo", implementer_roles=("main",),
            role_clis=(("designer", "claude"), ("director", "claude"), ("audit", "claude"), ("main", "codex")),
            role_models=chosen)
        config_path = tmp_path / "o886.json"
        config_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        loaded = {role.role: role.model for role in load_project_config("o886", config_path).roles}
    check(loaded == {"designer": OPUS_5_6, "director": OPUS_5_6, "audit": OPUS_5_6, "main": ""},
          f"new: the written config runs each Claude role on {OPUS_5_6}: {loaded}")


def added_role(cli: str) -> tuple[dict, str]:
    """`switchyard add-role o886 ops --cli <cli>`, the real command against a real generated config."""
    current_user = team_launcher.current_user_name()
    with tempfile.TemporaryDirectory(prefix="syrd886-add-role.") as tmp:
        tmp_path = Path(tmp)
        provision_dir = tmp_path / "project" / ".switchyard" / "provision"
        provision_dir.mkdir(parents=True)
        (tmp_path / "source").mkdir()
        (tmp_path / "repo").mkdir()
        plan = team_launcher.build_plan(project="o886", owner_user=current_user, port=18886,
                                        source_repo=tmp_path / "source", implementer_roles=("app", "main"))
        (provision_dir / "plan.json").write_text(json.dumps(plan.__dict__, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        (provision_dir / plan.board_unit).write_text(team_launcher.render_board_unit(plan), encoding="utf-8")
        config_path = provision_dir / "o886.json"
        config_path.write_text(json.dumps(team_launcher._new_project_launcher_config_payload(
            plan, repository=tmp_path / "repo", implementer_roles=("app", "main")), indent=2, sort_keys=True) + "\n",
            encoding="utf-8")
        (provision_dir / "o886-konsole-layout.json").write_text(
            json.dumps(team_launcher._new_project_layout_payload(5), indent=2, sort_keys=True) + "\n", encoding="utf-8")
        stdout = StringIO()
        with redirect_stdout(stdout):
            code = team_launcher.add_project_role_command(
                load_project_config("o886", config_path), account_exists=lambda _account: True,
                config_path=config_path, role_name="ops", cli=cli, script_path=ROOT / "scripts" / "team-launcher",
                runner=KeywordRecordingFakeRunner(existing_sessions={"o886-director", "o886-main"}), interactive=False)
        check(code == 0, f"add-role --cli {cli} succeeds: {code} {stdout.getvalue()[-600:]}")
        entry = json.loads(config_path.read_text(encoding="utf-8"))["roles"][-1]
        model = next(role.model for role in load_project_config("o886", config_path).roles if role.role == "ops")
    return entry, model


def test_add_role_configures_claude_default_and_leaves_agy_and_codex_to_runtime() -> None:
    entry, model = added_role("claude")
    check(entry["role"] == "ops" and entry["cli"] == ["claude"] and entry.get("model") == OPUS_5_6 and model == OPUS_5_6,
          f"add-role --cli claude, no model named: the new role is configured with {OPUS_5_6}: {entry} {model!r}")
    entry, model = added_role("agy")
    check(entry["role"] == "ops" and entry["cli"] == ["agy"] and "model" not in entry and model == "",
          f"add-role --cli agy: no model written so agy uses its own default on any account: {entry} {model!r}")
    entry, model = added_role("codex")
    check(entry["role"] == "ops" and entry["cli"] == ["codex"] and "model" not in entry and model == "",
          f"add-role --cli codex: still no model, so Codex's own default: {entry} {model!r}")


def test_ticket_complexity_claude_fallback_is_5_6_and_agy_claude_stays_5_5() -> None:
    from scripts.ticket_board import ticket_complexity as tc

    with tempfile.TemporaryDirectory(prefix="syrd1042-tc.") as empty:
        models, aliases = tc.read_claude_available_models(Path(empty))
    check(models == ["claude-haiku-5-5", "claude-sonnet-5-6", "claude-opus-5-6"] and aliases == {},
          f"Claude fallback models when catalog cannot be read: {models} {aliases}")
    r2 = tc.resolve_for_role("claude", OPUS_5_6, 2, available_models=[])
    r3 = tc.resolve_for_role("claude", OPUS_5_6, 3, available_models=[])
    check(r2.model == "claude-sonnet-5-6" and r3.model == OPUS_5_6,
          f"Claude complexity fallback L2/L3: {r2} {r3}")
    a2 = tc.resolve_for_role("agy", "claude-opus-5-5-high", 2, available_models=[])
    a3 = tc.resolve_for_role("agy", "claude-opus-5-5-high", 3, available_models=[])
    check(a2.model == "claude-sonnet-5-5-high" and a3.model == "claude-opus-5-5-high",
          f"agy:claude complexity fallback stays 5.5: {a2} {a3}")


def test_the_bundled_config_runs_its_claude_roles_on_opus_5_5() -> None:
    path = ROOT / "config" / "team-launcher" / "pgu.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    claude = {role.role: role.model for role in load_project_config("pgu", path).roles if role.cli[:1] == ["claude"]}
    check(claude == {"director": OPUS_5_5, "research": OPUS_5_5, "audit": OPUS_5_5},
          f"the bundled pgu.json: director, research and audit run {OPUS_5_5}: {claude}")
    named = [role["role"] for role in raw["roles"] if role.get("model") == OPUS_5]
    check(not named, f"and no role in it names {OPUS_5}: {named}")


def main() -> int:
    try:
        for name, case in list(globals().items()):
            if name.startswith("test_") and callable(case):
                case()
    finally:  # a reach that also broke a case is reported as the reach
        host_state_guard.assert_untouched("opus_default_model_test")
    print(f"opus_default_model_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
