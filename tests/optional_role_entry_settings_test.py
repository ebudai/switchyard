#!/usr/bin/env python3
"""SYRD-1062: enabling a Librarian, Researcher, Designer, Planner, or Router never gives it another CLI's model.

Drives the shared `workflow_launcher.role_entry_settings` rule and the real `switchyard` commands
(`documentation-gate`, `research-stage`, `plan-gate` for both Designer and Planner, and `router-role`) against a real
Postgres board and tenant projection:

* first enable on a different CLI from the template role leaves model and effort absent (or applies the role's own
  CLI default, such as Researcher's `gemini-4-neon-low` on agy or Router's `claude-haiku-5-5` at `high` on claude);
* first enable on the same CLI as the template role inherits the template's model and effort (except Router, which
  never inherits its template's);
* re-enable on a different CLI drops the retired entry's incompatible model and effort (inheriting template settings
  only when the template runs the new CLI);
* re-enable on the same CLI keeps the retired role's own model and effort;
* explicit `--model` / `--effort` always win.
"""

from __future__ import annotations

import contextlib
import importlib
import io
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests"), str(ROOT / "scripts")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

from scripts import plan_onboarding, research_onboarding, workflow_launcher  # noqa: E402
from scripts.ticket_board import research_stage as rs  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402

CHECKS = 0
SLUG = "rsx1062"


def check(condition: object, detail: object) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


def test_shared_role_entry_settings_rule() -> None:
    fn = workflow_launcher.role_entry_settings
    codex_tpl = {"cli": ["/usr/local/bin/codex"], "model": "gpt-5.6-sol", "effort": "high"}
    claude_tpl = {"cli": ["claude"], "model": "claude-opus-5-5", "effort": "medium"}
    agy_tpl = {"cli": ["agy"], "model": "gemini-4-neon-medium", "effort": "bogus"}

    # First enable: same CLI vs different CLI
    check(fn("codex", template=codex_tpl) == {"model": "gpt-5.6-sol", "effort": "high"},
          "same-CLI template (matching basename) copies model and effort")
    check(fn("claude", template=codex_tpl) == {"model": "", "effort": ""},
          "different-CLI template clears model and effort")
    check(fn("agy", template=codex_tpl) == {"model": "", "effort": ""},
          "different-CLI template on agy clears model and effort")
    check(fn("agy", template=agy_tpl) == {"model": "gemini-4-neon-medium", "effort": ""},
          "same-CLI template on agy copies model and clears effort")

    # Re-enable: same CLI keeps retired settings; different CLI resets from compatible template or clears
    retired_claude = {"cli": ["/opt/bin/claude"], "model": "claude-sonnet-5", "effort": "low"}
    check(fn("claude", retired=retired_claude, template=codex_tpl) == {},
          "same-CLI re-enable keeps retired entry's own settings")
    check(fn("codex", retired=retired_claude, template=codex_tpl) == {"model": "gpt-5.6-sol", "effort": "high"},
          "different-CLI re-enable matching template takes template's model and effort")
    check(fn("agy", retired=retired_claude, template=codex_tpl) == {"model": "", "effort": ""},
          "different-CLI re-enable not matching template clears model and effort")

    # Explicit overrides and default_model
    check(fn("claude", model="claude-opus-5-6", effort="high", retired=retired_claude, template=codex_tpl)
          == {"model": "claude-opus-5-6", "effort": "high"},
          "explicit model and effort win over same-CLI retired entry")
    check(fn("claude", model="claude-opus-5-6", template=codex_tpl) == {"model": "claude-opus-5-6", "effort": ""},
          "explicit model with different-CLI template leaves effort unset")
    check(fn("claude", model="claude-opus-5-6", template=claude_tpl) == {"model": "claude-opus-5-6", "effort": "medium"},
          "explicit model with same-CLI template keeps template effort")
    check(fn("agy", default_model=rs.RESEARCHER_DEFAULT_MODEL, template=codex_tpl)
          == {"model": rs.RESEARCHER_DEFAULT_MODEL, "effort": ""},
          "default_model applies on first enable")
    check(fn("agy", default_model=rs.RESEARCHER_DEFAULT_MODEL,
             retired={"cli": ["agy"], "model": "gemini-helium-high"}, template=codex_tpl) == {"effort": ""},
          "same-CLI retired entry on agy keeps its own model over default_model")
    check(fn("agy", default_model=rs.RESEARCHER_DEFAULT_MODEL,
             retired={"cli": ["agy"], "model": "gemini-4-hydrogen-high"}, template=codex_tpl)
          == {"model": rs.RESEARCHER_DEFAULT_MODEL, "effort": ""},
          "same-CLI retired entry holding a retired model falls back to default_model when given")
    check(fn("agy", retired={"cli": ["agy"], "model": "gemini-4-hydrogen-high"}, template=codex_tpl)
          == {"model": "gemini-helium-high", "effort": ""},
          "same-CLI retired entry holding a retired model uses retired_model_replacement without default_model")

    # Delegation from planner_entry_settings and researcher_entry_settings
    check(plan_onboarding.planner_entry_settings("claude", template=codex_tpl) == {"model": "", "effort": ""},
          "planner_entry_settings shares the rule")
    check(research_onboarding.researcher_entry_settings("claude", template=codex_tpl) == {"model": "", "effort": ""},
          "researcher_entry_settings shares the rule")

    # Refusals
    try:
        fn("agy", effort="high", template=codex_tpl)
        refused = ""
    except ValueError as exc:
        refused = str(exc)
    check("takes no effort level" in refused, f"effort on agy refused: {refused!r}")
    try:
        fn("agy", model="gemini-4-hydrogen-high", template=codex_tpl)
        refused = ""
    except ValueError as exc:
        refused = str(exc)
    check("gemini-4-hydrogen-high" in refused, f"retired model refused: {refused!r}")


def command_checks(cluster) -> None:
    import research_stage_test
    from research_stage_test import CommandBoard

    research_stage_test.SLUG = SLUG
    board = CommandBoard(cluster)
    try:
        launcher_dir = cluster.root / "launcher1062"
        launcher_dir.mkdir()
        project_dir = cluster.root / "project1062"
        (project_dir / "docs" / "onboarding").mkdir(parents=True)
        (cluster.root / f"{SLUG}.project.json").write_text(json.dumps({"project": {"repository": str(project_dir)}}))
        config_path = launcher_dir / f"{SLUG}.json"
        config_path.write_text(json.dumps({
            "project": SLUG,
            "layout": "layout.json",
            "board_url": board.base,
            "roles": [
                {"role": "main", "cli": ["codex"], "slot": 1, "model": "gpt-5.6-sol", "effort": "high"},
                {"role": "audit", "cli": ["claude"], "slot": 2, "model": "claude-opus-5-5", "effort": "medium"},
            ],
            "worktree_base": str(cluster.root / "worktrees1062"),
            "repository": str(project_dir),
        }))
        os.environ["TICKET_BOARD_WRITE_TOKEN"] = board.server.write_token
        os.environ["TICKET_BOARD_CALLER_ROLE"] = "director"
        importlib.reload(importlib.import_module("scripts.ticket_board.write_client"))
        importlib.reload(importlib.import_module("scripts.workflow_manage"))
        launcher = importlib.import_module("scripts.team_launcher")
        previous = launcher.DEFAULT_CONFIG_DIR
        launcher.DEFAULT_CONFIG_DIR = launcher_dir
        try:
            def run(cmd: str, *args: str) -> tuple[object, str, str]:
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    try:
                        code = launcher.switchyard_main([cmd, SLUG, *args])
                    except SystemExit as exc:
                        code = exc.code
                    except Exception as exc:  # noqa: BLE001
                        code = f"{type(exc).__name__}: {exc}"
                return code, out.getvalue(), err.getvalue()

            def role_entry(name: str) -> dict | None:
                data = json.loads(config_path.read_text())
                return next((r for r in data["roles"] if r["role"] == name), None)

            def set_role_model_effort(name: str, model: str, effort: str = "") -> None:
                data = json.loads(config_path.read_text())
                entry = next(r for r in data["roles"] if r["role"] == name)
                entry["model"] = model
                if effort:
                    entry["effort"] = effort
                else:
                    entry.pop("effort", None)
                config_path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")

            # --- 1. Librarian (`switchyard documentation-gate`) ---
            # First enable on claude (different CLI from default template `main` on codex): model & effort absent.
            code, _, err = run("documentation-gate", "enable", "--runtime", "claude")
            entry = role_entry("librarian")
            check(code == 0 and entry is not None and entry["cli"] == ["claude"]
                  and "model" not in entry and "effort" not in entry,
                  f"librarian first enable on claude leaves model/effort absent: {code} {err[-200:]} {entry}")
            # Record custom claude settings, disable, re-enable on claude (same CLI): keeps its own settings.
            set_role_model_effort("librarian", "claude-sonnet-5", "low")
            check(run("documentation-gate", "disable")[0] == 0, "librarian disable before same-CLI re-enable")
            code, _, err = run("documentation-gate", "enable", "--runtime", "claude")
            entry = role_entry("librarian")
            check(code == 0 and entry is not None and entry["cli"] == ["claude"]
                  and entry.get("model") == "claude-sonnet-5" and entry.get("effort") == "low",
                  f"librarian same-CLI re-enable keeps its own settings: {code} {err[-200:]} {entry}")
            # Disable, re-enable on agy (different CLI from retired claude and template codex): model & effort absent.
            check(run("documentation-gate", "disable")[0] == 0, "librarian disable before agy re-enable")
            code, _, err = run("documentation-gate", "enable", "--runtime", "agy")
            entry = role_entry("librarian")
            check(code == 0 and entry is not None and entry["cli"] == ["agy"]
                  and "model" not in entry and "effort" not in entry,
                  f"librarian re-enable on agy clears retired claude model/effort: {code} {err[-200:]} {entry}")
            # Retired Librarian on agy holding a retired Hydrogen model: same-CLI re-enable moves to Helium replacement.
            set_role_model_effort("librarian", "gemini-4-hydrogen-high")
            check(run("documentation-gate", "disable")[0] == 0, "librarian disable with retired hydrogen model")
            code, _, err = run("documentation-gate", "enable", "--runtime", "agy")
            entry = role_entry("librarian")
            check(code == 0 and entry is not None and entry["cli"] == ["agy"]
                  and entry.get("model") == "gemini-helium-high" and "effort" not in entry,
                  f"librarian same-CLI re-enable replaces retired hydrogen with helium: {code} {err[-200:]} {entry}")
            # Disable, re-enable on codex (same CLI as template `main`): inherits template's codex model & effort.
            check(run("documentation-gate", "disable")[0] == 0, "librarian disable before codex re-enable")
            code, _, err = run("documentation-gate", "enable", "--runtime", "codex")
            entry = role_entry("librarian")
            check(code == 0 and entry is not None and entry["cli"] == ["codex"]
                  and entry.get("model") == "gpt-5.6-sol" and entry.get("effort") == "high",
                  f"librarian re-enable on codex inherits codex template's settings: {code} {err[-200:]} {entry}")
            # Disable, re-enable on claude with `--template-role audit` (same CLI): inherits audit's claude settings.
            check(run("documentation-gate", "disable")[0] == 0, "librarian disable before audit-template re-enable")
            code, _, err = run("documentation-gate", "enable", "--runtime", "claude", "--template-role", "audit")
            entry = role_entry("librarian")
            check(code == 0 and entry is not None and entry["cli"] == ["claude"]
                  and entry.get("model") == "claude-opus-5-5" and entry.get("effort") == "medium",
                  f"librarian re-enable on claude with claude template inherits it: {code} {err[-200:]} {entry}")
            check(run("documentation-gate", "disable")[0] == 0, "librarian final disable")

            # --- 2. Researcher (`switchyard research-stage`) ---
            # First enable on claude (different CLI from `main` on codex): model & effort absent.
            code, _, err = run("research-stage", "enable", "--runtime", "claude")
            entry = role_entry("researcher")
            check(code == 0 and entry is not None and entry["cli"] == ["claude"]
                  and "model" not in entry and "effort" not in entry,
                  f"researcher first enable on claude leaves model/effort absent: {code} {err[-200:]} {entry}")
            # Disable, re-enable on agy (plain enable): gets agy default Neon Low and no effort.
            check(run("research-stage", "disable")[0] == 0, "researcher disable before agy re-enable")
            code, _, err = run("research-stage", "enable")
            entry = role_entry("researcher")
            check(code == 0 and entry is not None and entry["cli"] == ["agy"]
                  and entry.get("model") == rs.RESEARCHER_DEFAULT_MODEL and "effort" not in entry,
                  f"researcher re-enable on agy gets Neon Low and no effort: {code} {err[-200:]} {entry}")
            # Disable, re-enable on agy with explicit model, disable, re-enable on agy (same CLI): keeps explicit model.
            check(run("research-stage", "disable")[0] == 0, "researcher disable before explicit agy")
            code, _, err = run("research-stage", "enable", "--runtime", "agy", "--model", "gemini-helium-high")
            entry = role_entry("researcher")
            check(code == 0 and entry is not None and entry.get("model") == "gemini-helium-high"
                  and "effort" not in entry, f"researcher explicit agy model: {code} {err[-200:]} {entry}")
            check(run("research-stage", "disable")[0] == 0, "researcher disable before same-CLI agy re-enable")
            code, _, err = run("research-stage", "enable", "--runtime", "agy")
            entry = role_entry("researcher")
            check(code == 0 and entry is not None and entry["cli"] == ["agy"]
                  and entry.get("model") == "gemini-helium-high" and "effort" not in entry,
                  f"researcher same-CLI re-enable on agy keeps its own model: {code} {err[-200:]} {entry}")
            # Retired Researcher on agy holding a retired Hydrogen model: plain enable moves to Neon Low, never Hydrogen.
            set_role_model_effort("researcher", "gemini-4-hydrogen-high")
            check(run("research-stage", "disable")[0] == 0, "researcher disable with retired hydrogen model")
            code, _, err = run("research-stage", "enable")
            entry = role_entry("researcher")
            check(code == 0 and entry is not None and entry["cli"] == ["agy"]
                  and entry.get("model") == rs.RESEARCHER_DEFAULT_MODEL and "effort" not in entry,
                  f"researcher same-CLI re-enable replaces retired hydrogen with Neon Low: {code} {err[-200:]} {entry}")
            # Disable, re-enable on claude (different CLI from retired agy and template codex): model & effort absent.
            check(run("research-stage", "disable")[0] == 0, "researcher disable before claude re-enable")
            code, _, err = run("research-stage", "enable", "--runtime", "claude")
            entry = role_entry("researcher")
            check(code == 0 and entry is not None and entry["cli"] == ["claude"]
                  and "model" not in entry and "effort" not in entry,
                  f"researcher re-enable on claude clears agy model and ignores codex template: {code} {err[-200:]} {entry}")
            # Disable, re-enable on claude with explicit --model (different CLI from template codex): effort stays absent.
            check(run("research-stage", "disable")[0] == 0, "researcher disable before explicit claude")
            code, _, err = run("research-stage", "enable", "--runtime", "claude", "--model", "claude-opus-5-6")
            entry = role_entry("researcher")
            check(code == 0 and entry is not None and entry["cli"] == ["claude"]
                  and entry.get("model") == "claude-opus-5-6" and "effort" not in entry,
                  f"researcher explicit claude model does not inherit codex template effort: {code} {err[-200:]} {entry}")
            # Disable, re-enable on codex (same CLI as template `main`): inherits codex model & effort.
            check(run("research-stage", "disable")[0] == 0, "researcher disable before codex re-enable")
            code, _, err = run("research-stage", "enable", "--runtime", "codex")
            entry = role_entry("researcher")
            check(code == 0 and entry is not None and entry["cli"] == ["codex"]
                  and entry.get("model") == "gpt-5.6-sol" and entry.get("effort") == "high",
                  f"researcher re-enable on codex inherits codex template: {code} {err[-200:]} {entry}")
            check(run("research-stage", "disable")[0] == 0, "researcher final disable")

            # --- 3. Designer (`switchyard plan-gate enable --runtime <cli>`) ---
            # First enable on claude (different CLI from template `main` on codex): model & effort absent.
            code, _, err = run("plan-gate", "enable", "--runtime", "claude")
            entry = role_entry("designer")
            check(code == 0 and entry is not None and entry["cli"] == ["claude"]
                  and "model" not in entry and "effort" not in entry,
                  f"designer first enable on claude leaves model/effort absent: {code} {err[-200:]} {entry}")
            # Retire designer (plan-gate disable leaves designer active; retire it via workflow + projection to
            # exercise re-enable of a retired Designer on another CLI and on the same CLI).
            set_role_model_effort("designer", "claude-opus-5-5", "medium")
            check(run("plan-gate", "disable")[0] == 0, "plan-gate disable after designer")

            def retire_designer() -> None:
                from scripts.workflow_launcher import projection_files

                doc = board.app.workflow_configuration()
                for r in doc["roles"]:
                    if r["name"] == "designer":
                        r["active"] = False
                        r.pop("slot", None)
                for s in doc["stages"]:
                    s["owners"] = [o for o in s["owners"] if o != "designer"]
                for tr in doc["transitions"]:
                    tr["actors"] = [a for a in tr["actors"] if a != "designer"]
                rev = board.app.workflow_document()["revision"]
                board.app.apply_workflow(doc, expected_revision=rev, dry_run=False, caller_role="director")
                for p, text in projection_files(config_path, doc).items():
                    p.write_text(text)

            retire_designer()
            # Re-enable retired claude Designer on agy (different CLI): model & effort absent.
            code, _, err = run("plan-gate", "enable", "--runtime", "agy")
            entry = role_entry("designer")
            check(code == 0 and entry is not None and entry["cli"] == ["agy"]
                  and "model" not in entry and "effort" not in entry,
                  f"designer re-enable on agy clears retired claude model/effort: {code} {err[-200:]} {entry}")
            # Record custom agy model, retire, re-enable on agy (same CLI): keeps its own model.
            set_role_model_effort("designer", "gemini-4-neon-medium")
            check(run("plan-gate", "disable")[0] == 0, "plan-gate disable before same-CLI designer re-enable")
            retire_designer()
            code, _, err = run("plan-gate", "enable", "--runtime", "agy")
            entry = role_entry("designer")
            check(code == 0 and entry is not None and entry["cli"] == ["agy"]
                  and entry.get("model") == "gemini-4-neon-medium" and "effort" not in entry,
                  f"designer same-CLI re-enable on agy keeps its own model: {code} {err[-200:]} {entry}")
            # Retire and re-enable on codex (same CLI as template `main`): inherits codex model & effort.
            check(run("plan-gate", "disable")[0] == 0, "plan-gate disable before codex designer re-enable")
            retire_designer()
            code, _, err = run("plan-gate", "enable", "--runtime", "codex")
            entry = role_entry("designer")
            check(code == 0 and entry is not None and entry["cli"] == ["codex"]
                  and entry.get("model") == "gpt-5.6-sol" and entry.get("effort") == "high",
                  f"designer re-enable on codex inherits codex template: {code} {err[-200:]} {entry}")
            check(run("plan-gate", "disable")[0] == 0, "plan-gate disable after designer checks")

            # --- 4. Planner (`switchyard plan-gate enable --owner planner --runtime <cli>`) ---
            # First enable on claude (different CLI from template `main` on codex): model & effort absent.
            code, _, err = run("plan-gate", "enable", "--owner", "planner", "--runtime", "claude")
            entry = role_entry("planner")
            check(code == 0 and entry is not None and entry["cli"] == ["claude"]
                  and "model" not in entry and "effort" not in entry,
                  f"planner first enable on claude leaves model/effort absent: {code} {err[-200:]} {entry}")
            # Disable, re-enable on claude with explicit settings, disable, re-enable on claude (same CLI): kept.
            check(run("plan-gate", "disable")[0] == 0, "planner disable before explicit claude")
            code, _, err = run("plan-gate", "enable", "--owner", "planner", "--runtime", "claude",
                               "--model", "claude-opus-5-5", "--effort", "low")
            entry = role_entry("planner")
            check(code == 0 and entry is not None and entry.get("model") == "claude-opus-5-5"
                  and entry.get("effort") == "low", f"planner explicit settings: {code} {err[-200:]} {entry}")
            check(run("plan-gate", "disable")[0] == 0, "planner disable before same-CLI re-enable")
            code, _, err = run("plan-gate", "enable", "--owner", "planner", "--runtime", "claude")
            entry = role_entry("planner")
            check(code == 0 and entry is not None and entry.get("model") == "claude-opus-5-5"
                  and entry.get("effort") == "low",
                  f"planner same-CLI re-enable keeps its own settings: {code} {err[-200:]} {entry}")
            # Disable, re-enable on agy (different CLI): model & effort absent.
            check(run("plan-gate", "disable")[0] == 0, "planner disable before agy re-enable")
            code, _, err = run("plan-gate", "enable", "--owner", "planner", "--runtime", "agy")
            entry = role_entry("planner")
            check(code == 0 and entry is not None and entry["cli"] == ["agy"]
                  and "model" not in entry and "effort" not in entry,
                  f"planner re-enable on agy clears retired claude settings: {code} {err[-200:]} {entry}")
            check(run("plan-gate", "disable")[0] == 0, "planner final disable")

            # --- 5. Router (`switchyard router-role`) ---
            # First enable on codex (same CLI as template `main`): Router never inherits template's model/effort.
            code, _, err = run("router-role", "enable", "--runtime", "codex")
            entry = role_entry("router")
            check(code == 0 and entry is not None and entry["cli"] == ["codex"]
                  and "model" not in entry and "effort" not in entry,
                  f"router first enable on codex leaves model/effort absent: {code} {err[-200:]} {entry}")
            # Disable, re-enable on claude (different CLI): Router gets its own claude default (Haiku 5.5 / high).
            check(run("router-role", "disable")[0] == 0, "router disable before claude re-enable")
            code, _, err = run("router-role", "enable", "--runtime", "claude")
            entry = role_entry("router")
            check(code == 0 and entry is not None and entry["cli"] == ["claude"]
                  and entry.get("model") == "claude-haiku-5-5" and entry.get("effort") == "high",
                  f"router re-enable on claude gets Haiku 5.5 / high: {code} {err[-200:]} {entry}")
            # Disable, re-enable on agy (different CLI from retired claude): model & effort absent.
            check(run("router-role", "disable")[0] == 0, "router disable before agy re-enable")
            code, _, err = run("router-role", "enable", "--runtime", "agy")
            entry = role_entry("router")
            check(code == 0 and entry is not None and entry["cli"] == ["agy"]
                  and "model" not in entry and "effort" not in entry,
                  f"router re-enable on agy clears retired claude model/effort: {code} {err[-200:]} {entry}")
            check(run("router-role", "disable")[0] == 0, "router final disable")
        finally:
            launcher.DEFAULT_CONFIG_DIR = previous
            os.environ.pop("TICKET_BOARD_WRITE_TOKEN", None)
            os.environ.pop("TICKET_BOARD_CALLER_ROLE", None)
    finally:
        board.close()


def main() -> int:
    test_shared_role_entry_settings_rule()
    for key in [k for k in os.environ if k.startswith(("TICKET_BOARD_", "PGU_TICKET_BOARD_", "DIRECTORCTL"))]:
        os.environ.pop(key)
    with temporary_cluster(prefix="syrd1062-", shutdown="immediate") as cluster:
        command_checks(cluster)
    print(f"optional_role_entry_settings_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
