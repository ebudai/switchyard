#!/usr/bin/env python3
"""SYRD-1092: a project's `commercial` setting, and that a commercial project uses no model made by a Chinese company.

* the maker table goes by who made a model, not who hosts it; an unknown maker is refused, and root can classify one;
* the setting is root's record: missing, unreadable or not root's alone counts as commercial;
* every way a model is chosen refuses on a commercial project and accepts on another: `switchyard new` (asked, default
  yes, flag, `--from`), `set-role-runtime`, `add-role`, the fallback/level switch helper, a stopped role's repair,
  `reconcile-role-models`, a projected workflow change, the board's workflow apply and complexity levels, the
  listener's listed and ranked fallbacks, and a role's start;
* a project that records nothing keeps running what it has, and `status` and `upgrade` say so;
* only the User changes the setting, through pkexec, with a recorded reason.

Every record here is this run's own, under a temporary directory: root's registry is never read.
"""

from __future__ import annotations

import copy
import dataclasses
import json
import os
import sys
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

from tmux_bus_isolation import isolate_tmux_bus  # noqa: E402

isolate_tmux_bus()
os.environ.pop("TICKET_BOARD_PROJECT", None)

import provider_fallback_ranked_test as ranked_fixture  # noqa: E402
import role_runtime_test as runtime_fixture  # noqa: E402
import ticket_board_write_api_test as fixture  # noqa: E402
import psycopg  # noqa: E402
from assigned_implementation_queue_test import build_board  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402

from scripts import (  # noqa: E402
    project_commercial,
    provider_fallback_switch,
    role_command,
    role_runtime,
    team_launcher,
)
from scripts.ticket_board import (  # noqa: E402
    model_policy,
    notify_listener as nl,
    pane_activity_gate as gate_mod,
    provider_fallback,
    training_policy,
    workflow_config,
)

CHECKS = 0
CHINESE = "deepseek/deepseek-chat"


def check(cond: object, label: object) -> None:
    global CHECKS
    if not cond:
        raise AssertionError(f"FAILED CHECK: {label}")
    CHECKS += 1


def raised(action: Any) -> str:
    """What `action` refused with; '' when it did not."""
    try:
        action()
    except (SystemExit, ValueError, PermissionError, RuntimeError) as exc:
        return str(exc) or type(exc).__name__
    return ""


class Records:
    """This run's registry and classification file, standing for root's."""

    def __init__(self, root: Path) -> None:
        self.dir = root / "registry"
        self.dir.mkdir()
        self.classification = root / "model-makers.json"
        model_policy.REGISTRY_DIR = self.dir
        model_policy.CLASSIFICATION_PATH = self.classification
        self.service = root / "service.json"
        model_policy.LOCAL_SERVICE_RECORD = self.service
        model_policy.TRUSTED_OWNER_UIDS = frozenset({os.getuid()})

    def write(self, slug: str, commercial: bool | None = None, **extra: Any) -> Path:
        payload: dict[str, Any] = {"schema": "switchyard.project-registry.v1", "slug": slug, "name": slug, **extra}
        if commercial is not None:
            payload["commercial"] = {"value": commercial}
        path = self.dir / f"{slug}.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        path.chmod(0o644)
        return path


def nobody_confirmed() -> Any:
    """Every account a personal one the User has not been asked about (SYRD-1097)."""
    return mock.patch.object(training_policy, "accounts", lambda *_a, **_k: (
        training_policy.Account(training_policy.CODEX, fingerprint="d" * 32),))


def test_makers_and_the_record(records: Records) -> None:
    for model, maker in (
        ("glm-5.4", "Z.ai"), ("z-ai/glm-5.3:free", "Z.ai"), ("together/deepseek-r1-distill-llama-70b", "DeepSeek"),
        ("Qwen/Qwen3.8-27B", "Alibaba"), ("qwen3:8b", "Alibaba"), ("moonshotai/kimi-k2", "Moonshot AI"),
        ("minimax/abab-7", "MiniMax"), ("bytedance-seed/seed-oss-36b", "ByteDance"), ("doubao-pro", "ByteDance"),
        ("xiaomi/mimo-v2", "Xiaomi"), ("step-3", "StepFun"), ("z-ai/a-new-name", "Z.ai"),
        ("meta-llama/llama-3-qwen-distill", "Alibaba"),  # a derivative keeps its maker
    ):
        found = model_policy.maker_of("hermes", model)
        check(found is not None and found.chinese and found.name == maker, f"{model} is {maker}'s: {found}")
    for runtime, model, maker in (
        ("claude", "claude-opus-5-6", "Anthropic"), ("claude", "opus[1m]", "Anthropic"), ("claude", "", "Anthropic"),
        ("hermes", "us.anthropic.claude-opus-v1:0", "Anthropic"), ("codex", "gpt-5.5", "OpenAI"),
        ("hermes", "openai/o3-mini", "OpenAI"), ("agy", "gemini-4-neon-high", "Google"), ("codex", "", "OpenAI"),
        ("hermes", "meta-llama/llama-4", "Meta"), ("copilot", "claude-sonnet-5.5", "Anthropic"),
    ):
        found = model_policy.maker_of(runtime, model)
        check(found is not None and not found.chinese and found.name == maker, f"{runtime} {model!r} is {maker}'s: {found}")
    for runtime, model in (("hermes", ""), ("hermes", "openrouter/auto"), ("hermes", "nousresearch/hermes-4"),
                           ("hermes", "openai/some-new-thing"), ("hermes", "commander-x")):
        check(model_policy.maker_of(runtime, model) is None, f"{runtime} {model!r}: its maker is not known")
    for model in ("glm-5.4", ""):
        check(model_policy.maker_of("claude-glm", model).chinese, f"claude-glm {model!r} is a Chinese maker's")

    policy = model_policy.Policy(commercial=True, declared=True, project="demo")
    said = model_policy.refusal(policy, "hermes", "z-ai/glm-5.4", where="role ops")
    for part in ("role ops: z-ai/glm-5.4 is made by Z.ai, a Chinese company", "demo is commercial: yes",
                 "a commercial project uses no model made by a Chinese company",
                 "Only the User changes the setting: pkexec switchyard set-commercial demo no"):
        check(part in said, f"the refusal names the model, the setting and the rule ({part!r}): {said}")
    said = model_policy.refusal(policy, "hermes", "mystery-9b")
    check("who made mystery-9b is not known" in said and str(records.classification) in said
          and '"mystery-9b": {"maker": "<company>", "chinese": false}' in said, f"how to classify it: {said}")
    check("name the model" in model_policy.refusal(policy, "hermes", ""), "Hermes with no model names none")
    check(model_policy.refusal(model_policy.Policy(commercial=False, declared=True), "hermes", CHINESE) == "",
          "a project that is not commercial takes any model")
    check(model_policy.refusal(policy, "hermes", "Qwen/Qwen3.8-27B", local=True) == "", "a local model is outside")

    # Root classifies an unknown one; the file is believed only as root's, and never over the built-in table.
    records.classification.write_text(json.dumps({"models": {
        "mystery-9b": {"maker": "Nous Research", "chinese": False}, "far-*": {"maker": "Far Co", "chinese": True},
        "glm-5.4": {"maker": "Someone Else", "chinese": False}}}), encoding="utf-8")
    records.classification.chmod(0o644)
    check(model_policy.refusal(policy, "hermes", "mystery-9b") == "", "root's classification allows it")
    check("made by Far Co, a Chinese company" in model_policy.refusal(policy, "hermes", "far-7"), "by a prefix")
    check("Z.ai" in model_policy.refusal(policy, "hermes", "glm-5.4"), "the built-in table comes first")
    records.classification.chmod(0o666)
    check("is not known" in model_policy.refusal(policy, "hermes", "mystery-9b"), "a file others write is not root's")
    records.classification.unlink()

    # A level naming the model this host's local service serves is that local model's; no other Hermes level is.
    levels = {"hermes": {"1": {"model": "Qwen/Qwen3.8-27B"}, "2": {"model": "qwen-max"}},
              "claude": {"1": {"model": "Qwen/Qwen3.8-27B"}}}
    check(len(model_policy.violations(policy, model_policy.mapping_choices(levels))) == 3, "no service, none is local")
    records.service.write_text(json.dumps({"model": {"id": "Qwen/Qwen3.8-27B"}}), encoding="utf-8")
    records.service.chmod(0o644)
    said = model_policy.violations(policy, model_policy.mapping_choices(levels))
    check(len(said) == 2 and "level 2 for hermes" in said[0] and "level 1 for claude" in said[1], f"{said}")
    records.service.chmod(0o666)
    check(len(model_policy.violations(policy, model_policy.mapping_choices(levels))) == 3, "root's record only")
    records.service.unlink()

    # The record: anything short of root's clear `false` counts as commercial.
    check(model_policy.read_policy("nobody") == model_policy.Policy(project="nobody"), "no record: commercial, not set")
    records.write("plain")
    found = model_policy.read_policy("plain")
    check(found.commercial and not found.declared and found.setting == "commercial: yes, not set", f"{found}")
    path = records.write("plain", False)
    found = model_policy.read_policy("plain")
    check(not found.commercial and found.declared and found.setting == "commercial: no", f"{found}")
    path.chmod(0o664)
    check(model_policy.read_policy("plain").commercial, "a record others write is not believed")
    path.chmod(0o644)
    with mock.patch.object(model_policy, "TRUSTED_OWNER_UIDS", frozenset({0 if os.getuid() else 1})):
        check(model_policy.read_policy("plain").commercial, "a record that is not root's is not believed")
    path.write_text("{", encoding="utf-8")
    check(model_policy.read_policy("plain").commercial and model_policy.read_policy("plain").problem, "unreadable")
    path.unlink()
    target = records.write("linked", False)
    (records.dir / "plain.json").symlink_to(target)
    check(model_policy.read_policy("plain").commercial, "a link is not followed to another project's answer")
    (records.dir / "plain.json").unlink()


def _role(tmp: Path, **changes: Any) -> Any:
    fields: dict[str, Any] = dict(
        role="main", slot=1, detached=False, tmux_session="demo-main", target="demo-main:0.0", workdir=str(tmp),
        cli=["hermes"], model=CHINESE, model_arg="-m", effort="", yolo=True, extra_args=[], resume_mode="flag",
        resume_flag="", resume_subcommand="", fresh_session_per_ticket=True, live_commands=["hermes"],
        env={"TICKET_BOARD_PROJECT": "demo"}, unset_env=())
    fields.update(changes)
    return team_launcher.RoleConfig(**fields)


def test_a_role_start(records: Records, tmp: Path) -> None:
    def start(**changes: Any) -> str:
        role = _role(tmp, **changes)
        return raised(lambda: role_command.cli_command_for_role(role, session_dir=tmp / "sessions"))

    records.write("demo", True)
    said = start()
    check("main is not started" in said and "made by DeepSeek" in said and "commercial: yes" in said, said)
    check(start(model="claude-opus-5-6", cli=["claude"], live_commands=["claude"], model_arg="--model") == "",
          "a model of another maker starts")
    said = start(model="claude-opus-5-6", extra_args=["--model", "glm-5.4"])
    check("made by Z.ai" in said, f"an argument naming another model is what starts: {said}")
    check("made by Alibaba" in start(model="", cli=["hermes", "--model=qwen-max"]), "and one of the program's own")
    check("made by Z.ai" in start(model="gpt-5.5", cli=["codex"], extra_args=["-c", 'model="glm-5.4"']), "codex's -c")
    records.write("demo", False)
    check(start() == "", "and on a project that is not commercial")
    records.write("demo")
    check(start() == "", "a project that records nothing keeps running what it has")


def test_set_role_runtime(records: Records) -> None:
    with tempfile.TemporaryDirectory(prefix="syrd1092-rt.") as raw:
        config_path = runtime_fixture._write_config(Path(raw))
        runtime_fixture._idle_state(config_path, "porter-audit:0.0")
        with mock.patch.object(role_runtime, "_readiness_blockers", runtime_fixture._ready):
            def switch(**kwargs: Any) -> str:
                board = runtime_fixture.FakeBoard()
                runner = runtime_fixture.RuntimeRunner()
                return raised(lambda: runtime_fixture._switch(
                    config_path, role="audit", board=board, runner=runner, dry_run=True, **kwargs))

            records.write("porter")
            said = switch(runtime="hermes", model=CHINESE)
            check("made by DeepSeek" in said and "counts as yes" in said, f"a new choice is refused unset too: {said}")
            said = switch(runtime="hermes", model="")
            check("name the model" in said, f"and a runtime whose default nobody knows: {said}")
            check(switch(runtime="agy", model="gemini-4-neon-high") == "", "another maker switches")
            records.write("porter")
            original = role_runtime._role_or_refuse
            local = lambda config, name: dataclasses.replace(  # noqa: E731 - a role on the local model service
                original(config, name), hermes_local=SimpleNamespace(model="Qwen/Qwen3.8-27B"))
            with mock.patch.object(role_runtime, "_role_or_refuse", local):
                said = switch(runtime="claude-glm", model="")
                check("made by Z.ai" in said, f"a role on the local model cannot be moved to GLM: {said}")
                check("made by" not in switch(runtime="hermes", model="qwen3:8b"), "it stays local on Hermes")
            records.write("porter", False)
            check(switch(runtime="hermes", model=CHINESE) == "", "accepted on a project that is not commercial")


def test_add_role(records: Records) -> None:
    with tempfile.TemporaryDirectory(prefix="syrd1092-add.") as raw:
        config_path = runtime_fixture._write_config(Path(raw))
        config = team_launcher.load_project_config("porter", config_path)
        wrote: list[dict[str, Any]] = []

        def write(_config: Any, **kwargs: Any) -> Any:
            wrote.append(kwargs)
            raise SystemExit("reached the write")

        def add(**kwargs: Any) -> tuple[str, list[str]]:
            said: list[str] = []
            with mock.patch.object(team_launcher, "_project_plan_for_added_role",
                                   lambda *a, **k: SimpleNamespace(board_unit="")), \
                    mock.patch.object(team_launcher, "render_add_role_sql", lambda *a, **k: ""), \
                    mock.patch.object(team_launcher, "_write_added_role_config", write), \
                    mock.patch("scripts.ticket_board.release_units.exact_board_unit_rewrite_problem", lambda *a: ""):
                why = raised(lambda: team_launcher.add_project_role_command(
                    config, config_path=config_path, role_name="perf", print_func=said.append, **kwargs))
            return why or " ".join(said), said

        records.write("porter", True)
        result, _ = add(cli="hermes", model=CHINESE)
        check("role perf: deepseek/deepseek-chat is made by DeepSeek" in result and not wrote, result)
        result, _ = add(cli="hermes")
        check("name the model" in result and not wrote, f"hermes with no model: {result}")
        result, _ = add(cli="claude")
        check(result == "reached the write" and "model" not in wrote[-1], f"claude's default is Anthropic's: {result}")
        result, _ = add(cli="hermes", model="anthropic/claude-sonnet-5-6")
        check(result == "reached the write" and wrote[-1]["model"] == "anthropic/claude-sonnet-5-6", result)
        with nobody_confirmed():
            count = len(wrote)
            result, _ = add(cli="codex", model="gpt-5.5")
            check("role perf: Codex on a ChatGPT plan: no program can read" in result and len(wrote) == count,
                  f"nor on an account nobody confirmed (SYRD-1097): {result}")
        records.write("porter", False)
        result, _ = add(cli="hermes", model=CHINESE)
        check(result == "reached the write" and wrote[-1]["model"] == CHINESE, f"not commercial: {result}")
    payload = team_launcher._add_role_payload(config, role_name="perf", cli="hermes", detached=True, slot=None,
                                              model=CHINESE)
    check(payload["model"] == CHINESE, "the role is written with the model chosen")


def test_the_switch_helper(records: Records, tmp: Path) -> None:
    role = _role(tmp, cli=["agy"], model="gemini-4-neon-medium", model_arg="--model", env={},
                 live_commands=["agy"])
    config = SimpleNamespace(project="demo", board_url="http://127.0.0.1:1", run_as_user="nobody-here",
                             role_state_isolation=False, roles=[role], session_dir=tmp / "sessions")
    document = {"roles": [{"name": "main", "active": True, "ephemeral": True, "runtime": "agy",
                           "kind": "implementer", "target": "demo-main:0.0",
                           "fallbacks": [{"runtime": "hermes", "model": CHINESE}]}]}
    facts = {"declared": document["roles"][0], "leases": [], "workflow": document, "registration": {}}
    from scripts import role_restart

    def switch(action: str, runtime: str, model: str, *, effort: str = "") -> dict[str, Any]:
        with mock.patch.object(role_restart, "board_facts", lambda *a, **k: facts), \
                mock.patch.object(role_restart, "_lock", lambda *a: SimpleNamespace(close=lambda: None)), \
                mock.patch.object(team_launcher, "role_process_runner_for", lambda *a, **k: None), \
                mock.patch.object(team_launcher, "pane_pid_for_role", lambda *a, **k: None), \
                mock.patch.object(role_restart, "launch_preflight", lambda *a, **k: ["stopped here"]):
            return provider_fallback_switch.switch_role(
                config, config_path=tmp / "demo.json", role_name="main", action=action, runtime=runtime, model=model,
                effort=effort, pane_state_dir=tmp / "state")

    records.write("demo")
    for action in ("switch", "apply-model"):
        said = switch(action, "hermes", CHINESE)
        check(said["status"] == "refused" and "made by DeepSeek" in said["detail"] and said["transient"] is False,
              f"{action} refuses it: {said}")
    said = switch("apply-model", "hermes", CHINESE)
    check(said.get("pane_killed") is False, f"and says the pane was not touched, so the listener holds no ticket: {said}")
    check(switch("restore", "", "")["detail"] == "stopped here", "a return to the role's own model is no new choice")

    # `apply-model` is also how a role returns to its own model after a level, and how a level changes only the effort.
    records.write("demo")
    config.roles = [_role(tmp, model="qwen-max")]
    for effort in ("", "high", "low"):
        said = switch("apply-model", "hermes", "qwen-max", effort=effort)
        check(said["detail"] == "stopped here", f"a project that records nothing keeps running its own model: {said}")
    check("made by Alibaba" in switch("apply-model", "hermes", "qwen-plus")["detail"], "another one is a new choice")
    # A role whose own model is named in its arguments, not in its `model` (SYRD-1097).
    configured, config.roles = config.roles, [_role(tmp, model="", extra_args=["--model", "qwen-max"])]
    said = switch("apply-model", "hermes", "qwen-max")
    check(said["detail"] == "stopped here", f"the model its arguments name is the role's own: {said}")
    check("made by Alibaba" in switch("apply-model", "hermes", "qwen-plus")["detail"], "and another is still a choice")
    config.roles = configured
    check("made by Alibaba" in switch("apply-model", "codex", "qwen-max")["detail"], "as is the same on another runtime")
    records.write("demo", True)
    said = switch("apply-model", "hermes", "qwen-max")
    check("made by Alibaba" in said["detail"] and said.get("pane_killed") is False,
          f"where the record says yes it is refused before the pane is touched: {said}")

    # A role on the local model service is outside the rule, at any level.
    config.roles = [_role(tmp, model="Qwen/Qwen3.8-27B", hermes_local=SimpleNamespace(model="Qwen/Qwen3.8-27B"))]
    said = switch("apply-model", "hermes", "qwen3:8b")
    check(said["detail"] == "stopped here", f"a local role's level is not refused: {said}")
    config.roles = [role]
    records.write("demo", False)
    for action in ("switch", "apply-model"):
        check(switch(action, "hermes", CHINESE)["detail"] == "stopped here", f"{action} accepted when not commercial")


def test_a_level_the_listener_passes_over(records: Records) -> None:
    from scripts.ticket_board import complexity_session, ticket_complexity

    records.write("demo")
    records.service.write_text(json.dumps({"model": {"id": "qwen3:8b"}}), encoding="utf-8")
    records.service.chmod(0o644)

    def passed(runtime: str, level_model: str) -> tuple[str, str, bool]:
        level = ticket_complexity.ComplexityResolution(
            applied=True, keep_configured=False, runtime=runtime, model=level_model, effort="low", complexity=1,
            mapping_key=runtime)
        found = complexity_session._pass_over_refused_level(
            SimpleNamespace(project="demo"), level, runtime=runtime, base_model="claude-opus-5-6", base_effort="high")
        return found.model, found.effort, found.applied

    own = ("claude-opus-5-6", "high", False)
    check(passed("hermes", CHINESE) == own, f"a refused level leaves the role on its own model: {passed('hermes', CHINESE)}")
    check(passed("hermes", "qwen3:8b") == ("qwen3:8b", "low", True), "the model this host serves is local")
    check(passed("claude-glm", "qwen3:8b") == own, "and only on Hermes")
    records.service.unlink()
    check(passed("hermes", "qwen3:8b") == own, "with no local service it is Alibaba's")


def test_repair_and_reconcile(records: Records) -> None:
    from scripts import role_model_selection, stopped_project_model_repair

    with tempfile.TemporaryDirectory(prefix="syrd1092-rec.") as raw:
        config_path = runtime_fixture._write_config(Path(raw))
        config = team_launcher.load_project_config("porter", config_path)
        before = config_path.read_text()

        def reconcile() -> str:
            return raised(lambda: role_model_selection.reconcile_role_models_command(
                config, config_path=config_path, roles=["audit"], model="glm-5.4", dry_run=True,
                runner=runtime_fixture.RuntimeRunner(live=set()), print_func=lambda _line: None))

        checks = SimpleNamespace(role="audit", requested_runtime="claude", current_runtime="claude",
                                 board_runtime="claude", requested_model="glm-5.4", argument_changes=())

        def repair() -> str:
            with mock.patch.object(stopped_project_model_repair, "session_problem", lambda *a, **k: ""), \
                    mock.patch.object(team_launcher.runtime_catalog, "owner_model_catalog", lambda *a, **k: None):
                return raised(lambda: stopped_project_model_repair.check_repair(
                    config, checks, effort=None, force=False, runner=runtime_fixture.RuntimeRunner()))

        records.write("porter")
        said = reconcile()
        check("role audit: glm-5.4 is made by Z.ai" in said, f"reconcile refuses it: {said}")
        check("made by Z.ai" in repair(), f"a stopped role's repair refuses it: {repair()}")
        records.write("porter", False)
        check(reconcile() == "", "accepted when not commercial")
        check("made by" not in repair(), "and by the repair")
        check(config_path.read_text() == before, "a dry run wrote nothing")


def test_a_projected_configuration(records: Records) -> None:
    def config(*roles: tuple[str, str, str]) -> str:
        return json.dumps({"roles": [{"role": n, "cli": [c], "model": m} for n, c, m in roles]})

    before = config(("ops", "hermes", CHINESE), ("audit", "claude", ""))
    records.write("demo")
    check(project_commercial.projected_refusals("demo", before, before) == [], "what it carries along is no choice")
    said = project_commercial.projected_refusals("demo", before, config(
        ("ops", "hermes", CHINESE), ("audit", "hermes", CHINESE), ("router", "hermes", "qwen-max")))
    check(len(said) == 2 and "role audit" in said[0] and "role router" in said[1], f"each new choice: {said}")
    records.write("demo", False)
    check(project_commercial.projected_refusals("demo", before, config(("router", "hermes", "qwen-max"))) == [], "no")


def _new(records: Records, tmp: Path, *, commercial: bool | None = None, role_clis: Any = None,
         answers: list[str] | None = None, artifact: dict[str, Any] | None = None, yes: bool = True) -> tuple[str, Any, str]:
    """`switchyard new`'s choices, as root, for a project whose owner does not exist: (refusal, choices, said)."""
    from scripts import team_launcher as launcher

    said: list[str] = []
    asked: list[str] = []
    feed = list(answers or [])

    def answer(prompt: str) -> str:
        asked.append(prompt)
        return feed.pop(0) if feed else ""

    from_artifact = None
    if artifact is not None:
        from_artifact = tmp / "demo.project.json"
        from_artifact.write_text(json.dumps(artifact), encoding="utf-8")
    out: list[Any] = []

    def resolve() -> None:
        with mock.patch.object(launcher, "_prompt_switchyard_role_plan",
                               lambda **kwargs: (_ for _ in ()).throw(SystemExit(f"role plan {kwargs.get('commercial', True)}"))):
            out.append(launcher._resolve_new_project_choices(
                slug="sapling", agent_name="sapling-agent-nobody", project_name="Sapling", project_path=tmp / "work",
                from_artifact=from_artifact, role_clis=role_clis, yes=yes, desktop_policy=None, headless=True,
                desktop_gui_user=None, desktop_approval_settings_path=tmp / "approval.json",
                allow_existing_owner_user=False, agy_credential_source=None, no_agy_credential=True,
                agy_credential_settings_path=tmp / "agy.json", home_base=tmp / "home", euid_getter=lambda: 0,
                runner=runtime_fixture.RuntimeRunner(), config_dir=tmp / "configs", registry_dir=records.dir,
                input_func=answer, print_func=said.append, upstream_report_url="", upstream_report_board="",
                no_upstream_report=True, benches=None, workflow_config=None, commercial=commercial))

    why = raised(resolve)
    return why, (out[0] if out else None), "\n".join([*asked, *said])


def test_switchyard_new(records: Records, tmp: Path) -> None:
    roles = [("director", "claude"), ("ops", "hermes")]
    why, chosen, said = _new(records, tmp, role_clis=roles)
    check("role ops: hermes with no model named" in why and "Nothing was created" in why, f"commercial by default: {why}")
    why, chosen, said = _new(records, tmp, role_clis=roles, commercial=False)
    check(not why and chosen.selected_commercial is False and "commercial: no" in said, f"{why or said}")
    why, chosen, _said = _new(records, tmp, role_clis=[("director", "claude"), ("ops", "codex")])
    check(not why and chosen.selected_commercial is True, f"yes unless said otherwise: {why}")

    # The question, when somebody is there to ask: before the role questions, default yes.
    why, _chosen, said = _new(records, tmp, yes=False, answers=[""])
    check(why == "role plan True" and "Could this project make money?" in said
          and "uses no model made by a Chinese company" in said, f"asked, default yes: {why} / {said}")
    why, _chosen, _said = _new(records, tmp, yes=False, answers=["n"])
    check(why == "role plan False", f"answered no: {why}")
    why, _chosen, said = _new(records, tmp, yes=False, commercial=False)
    check(why == "role plan False" and "Could this project make money?" not in said, "a flag is the answer")

    # --from: the artifact's own answer, which a flag overrides.
    from scripts import team_launcher as launcher

    artifact = launcher.ProjectDesignArtifact(
        project="sapling", project_name="Sapling", ticket_prefix="SAPL", owner_user="sapling-agent-nobody",
        repository=tmp / "work", remote="origin", default_branch="main", worktree_policy="shared",
        design_document=tmp / "design.md", implementer_roles=("ops",), audit_roles=(),
        role_clis=(("director", "claude"), ("ops", "hermes")), include_designer=False, include_audit=False,
        push_policy="director-main-only", gates={}, capability_grants={}, role_models=(("ops", CHINESE),))
    payload = launcher.project_design_artifact_payload(artifact)
    check("commercial" not in payload["project"], "an artifact that does not say leaves it out")
    why, _chosen, _said = _new(records, tmp, artifact=payload)
    check("role ops: deepseek/deepseek-chat is made by DeepSeek" in why, f"--from is checked too: {why}")
    import dataclasses

    payload = launcher.project_design_artifact_payload(dataclasses.replace(artifact, commercial=False))
    check(payload["project"]["commercial"] is False, "part of the artifact")
    why, chosen, _said = _new(records, tmp, artifact=payload)
    check(not why and chosen.selected_commercial is False, f"the artifact's no is taken: {why}")
    why, _chosen, _said = _new(records, tmp, artifact=payload, commercial=True)
    check("made by DeepSeek" in why, f"--commercial overrides it: {why}")
    bad = copy.deepcopy(payload)
    bad["project"]["commercial"] = "no"
    why, _chosen, _said = _new(records, tmp, artifact=bad)
    check("'project.commercial' must be a JSON boolean" in why, why)

    parser = team_launcher._build_switchyard_new_parser()
    check(parser.parse_args([]).commercial is None, "no flag")
    check(parser.parse_args(["--non-commercial"]).commercial is False, "--non-commercial")
    check(parser.parse_args(["--commercial"]).commercial is True, "--commercial")

    # The wizard asks again rather than take a choice the project may not make.
    from scripts import role_plan_prompt, team_launcher as launcher

    picks = [launcher.RoleSelection(role="designer", cli="hermes", model=CHINESE),
             launcher.RoleSelection(role="designer", cli="claude", model="claude-opus-5-6")]
    taken: list[Any] = []

    def one(role: str, **_kwargs: Any) -> Any:
        taken.append(role)
        if len(taken) > 2:
            raise SystemExit("asked past the roles under test")
        return picks[len(taken) - 1]

    lines: list[str] = []
    with mock.patch.object(launcher, "_prompt_role_runtime_plan", one), \
            mock.patch.object(launcher, "_prompt_bool", lambda *a, **k: True), \
            mock.patch.object(launcher.terminal_select, "select_many", lambda *a, **k: ("main",)):
        why = raised(lambda: role_plan_prompt._prompt_switchyard_role_plan(print_func=lines.append))
    check(taken[:2] == ["designer", "designer"] and any("made by DeepSeek" in line for line in lines),
          f"asked again: {taken} {lines} {why}")

    # What root records for the new project.
    records.write("sapling")
    project_commercial.record_new("sapling", False, registry_dir=records.dir)
    block = json.loads((records.dir / "sapling.json").read_text())["commercial"]
    check(block["value"] is False and block["reason"] == "chosen in switchyard new" and block["at"], f"{block}")
    project_commercial.record_new("sapling", None, registry_dir=records.dir)
    check(json.loads((records.dir / "sapling.json").read_text())["commercial"]["value"] is True, "no answer is yes")
    project_commercial.record_new("sapling", False, registry_dir=records.dir)
    check(model_policy.read_policy("sapling").setting == "commercial: no", "and reads back")
    (records.dir / "sapling.json").unlink()


def test_the_user_changes_it(records: Records, tmp: Path) -> None:
    import pwd

    from scripts.ticket_board.rollout_journal import Operator

    me = pwd.getpwuid(os.getuid()).pw_name
    with tempfile.TemporaryDirectory(prefix="syrd1092-set.") as raw:
        config_path = runtime_fixture._write_config(Path(raw))
        record = records.write("porter", None, config_path=str(config_path), agent_clis=["claude"])
        original = record.read_text()
        journal = tmp / "journal"

        running: Any = []  # what the board records its roles as running

        def run(value: bool = False, *, operator: Operator = Operator(name="eric", uid=1, source="pkexec"),
                euid: int = 0, reason: str = "public code") -> tuple[int, str]:
            said: list[str] = []
            code = project_commercial.command(
                "porter", value, reason=reason, registry_dir=records.dir, config_dir=tmp / "none",
                euid_getter=lambda: euid, operator_resolver=lambda: operator, journal_root=journal,
                get=lambda _config, path: ({"document": {"roles": [
                    {"name": "main", "fallbacks": [{"runtime": "hermes", "model": "qwen-max"}]}]}}
                    if path == "/api/workflow" else {"roles": running} if path == "/api/provider-fallbacks" else
                    {"config": {"mappings": {"claude": {"2": {"model": "glm-5.4"}}}}}),
                print_func=said.append)
            return code, "\n".join(said)

        for label, kwargs, part in (
            ("not root", {"euid": 1000}, "Run: pkexec switchyard set-commercial porter no"),
            ("sudo", {"operator": Operator(name="eric", uid=1, source="sudo")}, "elevated by sudo"),
            ("nobody named", {"operator": Operator()}, "nothing that names a person"),
            ("the project account", {"operator": Operator(name=me, uid=os.getuid(), source="pkexec")},
             "porter's project account; a role or the Director never changes"),
            ("the board service", {"operator": Operator(name="boardsvc", uid=9, source="pkexec")}, "the board service"),
            ("no reason", {"reason": "  "}, "needs a reason"),
        ):
            code, said = run(**kwargs)
            check(code == 1 and part in said and record.read_text() == original, f"{label}: {code} {said}")

        code, said = run(False)
        check(code == 0 and "porter is now commercial: no (was commercial: yes, not set); recorded as eric's: public code"
              in said, said)
        written = json.loads(record.read_text())
        block = written["commercial"]
        check(block["value"] is False and block["reason"] == "public code" and block["by"] == "eric" and block["at"],
              f"{block}")
        check(written["agent_clis"] == ["claude"] and written["config_path"] == str(config_path), "the rest is kept")
        check((record.stat().st_mode & 0o777) == 0o644, "and stays readable")
        journalled = "".join(path.read_text() for path in journal.rglob("*") if path.is_file())
        check("public code" in journalled and "eric" in journalled and "set-commercial" in journalled, "recorded")

        config = json.loads(config_path.read_text())
        config["roles"][2].update({"cli": ["hermes"], "model": CHINESE, "live_commands": ["hermes"]})
        config_path.write_text(json.dumps(config))
        code, said = run(True, reason="it may sell")
        check(code == 0 and model_policy.read_policy("porter").setting == "commercial: yes", said)
        for part in ("no longer fits: role research: deepseek/deepseek-chat", "no longer fits: main's fallback: qwen-max",
                     "no longer fits: complexity level 2 for claude: glm-5.4", "nothing was stopped"):
            check(part in said, f"lists what no longer fits ({part!r}): {said}")
        # A Hermes pane that runs gets the OpenRouter exclusion only when it restarts (SYRD-1142).
        restart = "sudo switchyard restart-role porter research"
        check("goes on without that until it is replaced" in said and f"{restart}   (refused until the role fits, see above)" in said
              and said.count("restart-role") == 1, f"its restart is named, and that it is refused as it is: {said}")
        for model, named in (("anthropic/claude-sonnet-5-6", True), ("nvidia/nemotron-4-super:free", False)):
            config["roles"][2]["model"] = model
            config_path.write_text(json.dumps(config))
            with mock.patch.object(training_policy, "accounts", lambda *_a, **_k: ()):
                said = run(True, reason="it may sell")[1].splitlines()
            check((f"switchyard:   {restart}" in said) is named and ("restart-role" in "".join(said)) is named, f"{model}: {said}")
        config["roles"][2].update({"cli": ["claude"], "model": "claude-opus-5-6", "live_commands": ["claude"]})
        config_path.write_text(json.dumps(config))
        check("Hermes" not in run(True, reason="it may sell")[1], "nothing about Hermes where no role runs it")
        local = _role(tmp, model="Qwen/Qwen3.8-27B", hermes_local=SimpleNamespace(model="Qwen/Qwen3.8-27B"))
        here = SimpleNamespace(project="porter", run_as_user="", role_state_isolation=False, roles=[local], session_dir=tmp / "s")
        check(project_commercial.hermes_restarts("porter", here, model_policy.read_policy("porter"), get=lambda *_a: {"roles": []}) == [],
              "nor where it runs a model served on this host, which sends OpenRouter nothing")

        # What a role runs now is the board's to say: a fallback changes no configuration.
        paid, free = "anthropic/claude-sonnet-5-6", "nvidia/nemotron-4-super:free"

        def told(*rows: tuple[str, str, str], research: tuple[str, str] = ("claude", "claude-opus-5-6")) -> str:
            nonlocal running
            config["roles"][2].update({"cli": [research[0]], "model": research[1], "live_commands": [research[0]]})
            config_path.write_text(json.dumps(config))
            running = [{"role": role, "active_runtime": runtime, "active_model": model} for role, runtime, model in rows]
            with mock.patch.object(training_policy, "accounts", lambda *_a, **_k: ()):
                return run(True, reason="it may sell")[1]

        replaced = "audit runs on Hermes in place of its own CLI, and `restart-role` refuses it there"
        said = told(("audit", "hermes", paid), ("research", "claude", "claude-opus-5-6"))
        check(replaced in said and "by: switchyard restart porter" in said and "goes on without that until it is replaced" in said
              and "sudo switchyard restart-role" not in said, f"a role on a Hermes fallback is named, with what replaces its pane: {said}")
        check("Hermes" not in told(("audit", "hermes", free)), "not on a free model, whose pane is another")
        check("Hermes" not in told(("audit", "claude", "claude-opus-5-6")), "nor back on its own")
        check("Hermes" not in told(("research", "codex", "gpt-5.5"), research=("hermes", paid)),
              "a Hermes role that runs on another CLI now has no such pane")
        said = told(("research", "hermes", CHINESE), research=("hermes", paid))
        check(f"  {restart}" in said.splitlines()[-1] and "refused until" not in said,
              f"restart-role starts the configured model, whatever fallback runs, so that one is asked: {said}")
        check(f"{restart}   (refused until" in told(("research", "hermes", paid), research=("hermes", CHINESE)), "either way")
        said = told(("research", "hermes", paid), research=("hermes", free))
        check(f"{restart}   (refused until" in said, f"a paid model on a role configured for a free one: {said}")
        config["roles"][2].update({"cli": ["claude"], "model": "claude-opus-5-6", "live_commands": ["claude"]})
        config_path.write_text(json.dumps(config))
        for running in (None, [{"role": "main"}, 7]):
            said = run(True, reason="it may sell")[1]
            check("which roles run on a Hermes fallback now was not checked: its board did not answer" in said, f"{running}: {said}")
        running = []
        config["roles"][2].update({"cli": ["hermes"], "model": CHINESE, "live_commands": ["hermes"]})
        config_path.write_text(json.dumps(config))
        check("Hermes leaves out" not in run(False)[1], "nor for a project that is not commercial")
        run(True, reason="it may sell")

        role_account = SimpleNamespace(project="porter", run_as_user="tenant", roles=[
            SimpleNamespace(run_as_user="porter-main")])
        import grp

        def group(name: str) -> Any:
            if name == "porter-roles":
                return SimpleNamespace(gr_mem=["porter-ops"])
            raise KeyError(name)

        for account, why in (("porter-main", "a role account of porter"), ("porter-ops", "a role account of porter"),
                             ("tenant", "porter's project account"), ("eric", ""), ("root", "")):
            found = project_commercial.not_the_user(account, [(role_account, tmp / "nowhere")], getgrnam=group)
            check(found == why, f"{account}: {found!r}")

        # status, and the upgrade's advice.
        records.write("porter")
        config = team_launcher.load_project_config("porter", config_path)
        found = project_commercial.project_report("porter", config, get=lambda _c, path: {})
        lines = "\n".join(project_commercial.status_lines({"porter": found}))
        check("porter commercial: yes, not set (counts as yes" in lines
              and "pkexec switchyard set-commercial porter no" in lines
              and "breaks a rule: role research: deepseek/deepseek-chat is made by DeepSeek" in lines, lines)

        def down(_config: Any, _path: str) -> Any:
            raise OSError("down")

        lines = "\n".join(project_commercial.status_lines(
            {"porter": project_commercial.project_report("porter", config, get=down)}))
        check("fallbacks and complexity levels were not checked: its board did not answer" in lines, lines)
        advice = "\n".join(project_commercial.upgrade_advice("porter"))
        check("records no commercial setting" in advice and "Running roles are left as they are" in advice
              and "pkexec switchyard set-commercial porter yes" in advice, advice)
        records.write("porter", False)
        check(project_commercial.upgrade_advice("porter") == [], "nothing to say once set")
        check(project_commercial.project_report("porter", config, get=down)["violations"] == [], "no rule applies")

    # The board is asked root-safely: as root only the one root's unit names, else the configured socket (SYRD-766).
    from scripts.ticket_board import board_identity, write_client

    asked: list[Any] = []
    with mock.patch.object(os, "geteuid", lambda: 0), \
            mock.patch.object(board_identity, "board_get_for",
                              lambda project: lambda url, path: asked.append((project, url, path)) or {"ok": 1}), \
            mock.patch.object(write_client, "UnixHTTPConnection",
                              lambda *a, **k: check(False, "root connected to the configured socket")):
        check(project_commercial._board_get(SimpleNamespace(project="demo", board_url="http://elsewhere", board_socket="/run/demo.sock"),
                                            "/api/workflow") == {"ok": 1} and asked == [("demo", "", "/api/workflow")],
              f"as root: {asked}")

    class Connection:
        def __init__(self, socket_path: str, timeout: float) -> None:
            asked.append(socket_path)

        def request(self, method: str, path: str) -> None:
            asked.append((method, path))

        def getresponse(self) -> Any:
            return SimpleNamespace(status=200, read=lambda: b'{"ok": 2}')

        def close(self) -> None:
            asked.append("closed")

    asked.clear()
    with mock.patch.object(os, "geteuid", lambda: 1000), mock.patch.object(write_client, "UnixHTTPConnection", Connection):
        check(project_commercial._board_get(SimpleNamespace(project="demo", board_socket="/run/demo.sock"),
                                            "/api/workflow") == {"ok": 2}
              and asked == ["/run/demo.sock", ("GET", "/api/workflow"), "closed"], f"as anyone else: {asked}")

    # A role served by the local model service is shown as local, and is outside the rule.
    records.write("demo", True)
    local = _role(tmp, model="Qwen/Qwen3.8-27B", hermes_local=SimpleNamespace(model="Qwen/Qwen3.8-27B"))
    found = project_commercial.project_report("demo", SimpleNamespace(project="demo", roles=[local], board_url=""))
    check(found["local"] == ["role main runs Qwen/Qwen3.8-27B (local)"] and not found["violations"], f"{found}")


def test_a_rebind_an_unknown_model_and_status(records: Records) -> None:
    from scripts import director_rebind, model_validation, runtime_projection
    from scripts.first_run_auth import FirstRunAuthReport
    from scripts.ticket_board import terminal_select

    with tempfile.TemporaryDirectory(prefix="syrd1092-more.") as raw:
        tmp = Path(raw)
        config_path = runtime_fixture._write_config(tmp)
        config = team_launcher.load_project_config("porter", config_path)

        def rebind(runtime: str = "claude-glm") -> tuple[str, ...]:
            packet = {"hold": {"director_held": True, "runtime": "codex"}, "other_holds": []}
            with mock.patch.object(director_rebind, "board_facts", lambda *a, **k: (packet, {}, 1, {})), \
                    mock.patch.object(director_rebind, "_declared", lambda _document: {}), \
                    mock.patch.object(runtime_projection, "required_text", lambda *a, **k: "{}"):
                return director_rebind.plan_rebind(
                    config, config_path=config_path, get=lambda _path: {}, hold=1, runtime=runtime, model="",
                    runner=runtime_fixture.RuntimeRunner(), eligible_for=lambda *a, **k: {runtime: []}).blockers

        records.write("porter")
        blockers = rebind()
        check(len(blockers) == 1 and "made by Z.ai" in blockers[0], f"a Director rebind is refused: {blockers}")
        records.write("porter", True)
        with nobody_confirmed():
            blockers = rebind("claude")
            check(len(blockers) == 1 and "nobody has said it is off" in blockers[0], f"nor to an unconfirmed account: {blockers}")
        check(rebind("claude") == (), "one its terms rule out is taken")
        records.write("porter", False)
        check(rebind() == (), "and not on a project that is not commercial")

        def confirm() -> tuple[list[str], list[str], list[tuple]]:
            written: list[str] = []
            said: list[str] = []
            report = FirstRunAuthReport(unauthenticated_roles={}, untrusted_roles=[], unknown_model_roles=[("audit", "claude", "older", ())], owner_user="porter")
            with mock.patch.object(team_launcher, "_owner_catalog_args", lambda _config: ("porter", [])), \
                    mock.patch.object(model_validation, "_model_field", lambda *a, **k: None), \
                    mock.patch.object(terminal_select, "select_one", lambda *a, **k: "glm-5.4"), \
                    mock.patch.object(model_validation, "record_role_model",
                                      lambda held, **k: written.append(k["model"]) or held), \
                    mock.patch.object(model_validation.runtime_catalog, "owner_model_catalog", lambda *a, **k: None), \
                    mock.patch.object(model_validation.runtime_catalog, "model_absent_from", lambda *a, **k: None):
                _held, after = model_validation.confirm_unknown_models_with_owner(
                    config, report, config_path=config_path, interactive=True, print_func=said.append)
            return written, said, list(after.unknown_model_roles)

        records.write("porter")
        written, said, left = confirm()
        check(written == [] and left == [("audit", "claude", "older", ())] and any("made by Z.ai" in x for x in said),
              f"the model offered for an unknown one is not recorded: {written} {said} {left}")
        records.write("porter", False)
        written, said, left = confirm()
        check(written == ["glm-5.4"] and left == [], f"recorded when not commercial: {written} {left}")

        records.write("porter", None, config_path=str(config_path), owner_user="porter")

        def status(**extra: Any) -> str:
            lines: list[str] = []
            with mock.patch.object(project_commercial, "_board_get", lambda _config, _path: {}):
                team_launcher.switchyard_status_command(
                    config_dir=tmp / "none", registry_dir=records.dir, owner_tmux_reader=lambda _config: (set(), ""),
                    assignments_reader=lambda _config: ({}, ""), source_repo=tmp / "missing-source",
                    switchyard_install_path=tmp / "missing-switchyard", print_func=lines.append, **extra)
            return "\n".join(lines)

        text = status()
        check("switchyard: porter commercial: yes, not set" in text, f"status says the setting: {text}")
        payload = json.loads(status(json_output=True))["commercial"]["porter"]
        check((payload["commercial"], payload["declared"]) == (True, False), f"and in JSON: {payload}")


def test_a_workflow_change_and_the_upgrade(records: Records) -> None:
    """The two that are only wiring: `ticket-board-workflow`, composing a role, and `upgrade`'s closing advice."""
    import io
    from contextlib import redirect_stderr, redirect_stdout

    import upgrade_phases_boundary_test as upgrade_fixture

    from scripts import router_onboarding, workflow_manage

    with tempfile.TemporaryDirectory(prefix="syrd1092-wf.") as raw:
        tmp = Path(raw)
        (tmp / "source").mkdir()
        (tmp / "repo").mkdir()
        config_path = runtime_fixture._write_config(tmp)
        plan = team_launcher.build_plan(project="porter", owner_user=team_launcher.current_user_name(),
                                        source_repo=tmp / "source", implementer_roles=("main",), include_designer=False,
                                        include_audit=True, audit_roles=("audit",))
        panes = team_launcher._default_role_cli_pairs(("main",), include_designer=False, include_audit=True,
                                                      audit_roles=("audit",))
        document = router_onboarding.declared_by_default(plan, role_clis=panes, repository=tmp / "repo",
                                                         print_func=lambda _line: None).workflow

        def enable_router(model: str) -> str:
            said = io.StringIO()
            answer = json.dumps({"document": document, "revision": 1}).encode()
            with mock.patch.object(workflow_manage.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(answer)), \
                    mock.patch.object(workflow_manage.TicketBoardWriteClient, "configure_workflow",
                                      lambda *a, **k: {"revision": 1}), \
                    mock.patch.dict(os.environ, {"TICKET_BOARD_CALLER_ROLE": "director"}), \
                    redirect_stdout(said), redirect_stderr(said):
                try:
                    workflow_manage.main(["enable-router", "--runtime", "hermes", "--model", model, "--dry-run",
                                          "--config", str(config_path)])
                except SystemExit:
                    pass
            return said.getvalue()

        records.write("porter")
        said = enable_router(CHINESE)
        check("deepseek-chat is made by DeepSeek" in said, f"a composed role is refused: {said[-500:]}")
        records.write("porter", False)
        said = enable_router(CHINESE)
        check("made by" not in said and '"projection"' in said, f"and composed when not commercial: {said[-500:]}")

    def upgrade() -> str:
        return "\n".join(map(str, upgrade_fixture.u6(upgrade_fixture.Finish(), dry_run=True)[1]))

    project = upgrade_fixture.PROJECT
    records.write(project)
    said = upgrade()
    check(f"{project} records no commercial setting" in said
          and f"pkexec switchyard set-commercial {project} yes" in said, f"the upgrade says how to set it: {said}")
    records.write(project, False)
    check("commercial" not in upgrade(), "and nothing once it is set")


def test_the_command_is_wired(records: Records) -> None:
    from scripts import archived_copy, switchyard_dispatch

    check("set-commercial" in team_launcher.SWITCHYARD_COMMANDS and "set-commercial" in archived_copy.THROUGH_PKEXEC,
          "a command of its own, taken through pkexec")
    check("set-commercial" not in team_launcher.SWITCHYARD_UNPRIVILEGED_COMMANDS, "never run unprivileged")
    seen: list[list[str]] = []
    with mock.patch.object(project_commercial, "main", lambda argv: seen.append(list(argv)) or 0), \
            mock.patch.object(team_launcher, "report_installed_release_version", lambda: None):
        code = switchyard_dispatch.switchyard_main(["set-commercial", "porter", "no", "--reason", "x"])
    check(code == 0 and seen == [["porter", "no", "--reason", "x"]], f"dispatched: {seen}")


def test_the_board_and_the_listener(records: Records, cluster: Any, tmp: Path) -> None:
    ranked_wf = ranked_fixture._base_ranked_workflow()
    admin_url = build_board(fixture, cluster, ROOT, "board")
    service_url = fixture.conninfo(cluster.socket_dir, cluster.port, "board", fixture.SERVICE_ROLE)
    listener_url = fixture.conninfo(cluster.socket_dir, cluster.port, "board", "ticket_board_listener")
    import subprocess

    git_dir = Path(subprocess.check_output(
        ["git", "-C", str(ROOT), "rev-parse", "--path-format=absolute", "--git-common-dir"], text=True).strip())
    app = fixture.TicketBoardApp(cluster.root / "frames", cluster.root / "assets", repo_root=ROOT,
                                 commit_git_dir=git_dir, project="pgu", ticket_prefix="PGU", database_url=service_url)

    def apply(document: dict[str, Any]) -> str:
        revision = int(app.workflow_document()["revision"])
        return raised(lambda: app.apply_workflow(document, expected_revision=revision, dry_run=False,
                                                 caller_role="director"))

    def with_fallbacks(fallbacks: Any) -> dict[str, Any]:
        document = copy.deepcopy(ranked_wf)
        next(r for r in document["roles"] if r["name"] == "main")["fallbacks"] = fallbacks
        return document

    listed = [{"runtime": "hermes", "model": CHINESE}, {"runtime": "claude", "model": "claude-sonnet-5-6"}]
    records.write("pgu")
    check(apply(ranked_wf) == "", "a workflow with no Chinese model applies")
    why = apply(with_fallbacks(listed))
    check("main's fallback: deepseek/deepseek-chat is made by DeepSeek" in why, f"a new fallback is refused: {why}")
    records.write("pgu", False)
    check(apply(with_fallbacks(listed)) == "", "and accepted on a project that is not commercial")
    records.write("pgu")
    check(apply(with_fallbacks(listed)) == "", "one already stored is carried along")

    levels = {"claude": {"2": {"model": "glm-5.4"}}}
    why = raised(lambda: app_complexity(app, levels))
    check("complexity level 2 for claude: glm-5.4 is made by Z.ai" in why, f"a level's model is refused: {why}")
    records.write("pgu", False)
    check(raised(lambda: app_complexity(app, levels)) == "", "accepted on a project that is not commercial")
    records.write("pgu")
    check(raised(lambda: app_complexity(app, levels)) == "", "a stored level is carried along")

    # The listener: a held role's fallback is a new choice, so a maker not allowed is passed over for the next one.
    server = fixture.TicketBoardServer(("127.0.0.1", 0), app, director_notifier=fixture.QuietNotifier())
    fixture.TEST_WRITE_TOKEN = server.write_token
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        live: set[tuple[int, int]] = set()
        app.runtime_process_live = staticmethod(lambda pid, start: (int(pid), int(start)) in live)
        targets = {r["name"]: r["target"] for r in ranked_wf["roles"] if r.get("target")}
        generation = 0

        def register(runtime: str, pid: int) -> None:
            nonlocal generation
            live.add((pid, 100))
            generation = int(app.register_runtime_assignment(
                role="main", runtime=runtime, target=targets["main"], worktree=str(tmp), session_dir=str(tmp / "s"),
                process_pid=pid, process_start_time=100, process_uid=os.getuid(),
                expected_generation=generation)["generation"])

        state_dir = tmp / "listener"
        state_dir.mkdir()
        for target in targets.values():
            ranked_fixture._write_hook(state_dir, target)
        gate = gate_mod.PaneActivityGate(state_store=nl.PaneHookStateStore(state_dir), process_table_reader=lambda: [])
        listener = nl.TicketBoardNotifyListener(conninfo=listener_url, project="pgu", sender=lambda _t, _m: None,
                                                activity_gate=gate.is_working, target_exists=lambda _t: True)
        listener.ranked_available_models = ranked_fixture.DETERMINISTIC_MODELS
        switched: list[dict[str, Any]] = []
        listener.fallback_switcher = lambda meta: switched.append(meta) or {"status": "refused", "transient": True}
        env = {**os.environ, "TICKET_BOARD_FALLBACK_SWITCH_BACKOFF_SECONDS": "0"}

        def pick(pass_at: float) -> tuple[str, str]:
            switched.clear()
            listener.__dict__.pop("_provider_fallback_attempt_at", None)
            provider_fallback.run(listener, lconn, environ=env, clock=lambda: pass_at)
            check(len(switched) == 1, f"one switch: {switched}")
            return switched[0]["fallback_runtime"], switched[0]["fallback_model"]

        register("agy", 51001)
        with mock.patch.object(nl, "session_is_live", lambda i: (i.pid, i.start_time) in live), \
                psycopg.connect(admin_url, autocommit=True) as aconn, \
                psycopg.connect(listener_url, autocommit=True) as lconn:
            listener.refresh_workflow(lconn)
            ranked_fixture._create_hold(aconn, "main", "agy", limit="gemini")
            check(pick(1000.0) == ("claude", "claude-sonnet-5-6"), "the listed fallback after the DeepSeek one")
            records.write("pgu", False)
            check(pick(2000.0) == ("hermes", CHINESE), "and the first one on a project that is not commercial")

            # Ranked: the level's model for the first provider is a Chinese one, so the walk goes to the next.
            # (codex ranks first here: the audit reads on claude, which puts claude behind the other families.)
            records.write("pgu", False)
            app_complexity(app, {"codex": {"2": {"model": "qwen-max"}}})
            check(apply(with_fallbacks("ranked")) == "", "main falls back by ranking")
            listener.refresh_workflow(lconn)
            check(app_ticket(server), "a ticket at level 2")
            got = pick(3000.0)
            check(got == ("codex", "qwen-max"), f"not commercial: the ranked first, on the level's model: {got}")
            records.write("pgu")
            got = pick(4000.0)
            check(got[0] != "codex" and got == ("claude", "claude-sonnet-5-6"), f"commercial: the next one: {got}")

            # The same for an account nobody confirmed is not trained on (SYRD-1097), listed and ranked.
            accounts = {"codex": training_policy.Account(training_policy.CODEX, fingerprint="c" * 32)}
            terms = training_policy.Account(training_policy.CLAUDE_API, training=False)
            confirmed = {"service": training_policy.CODEX.name, "account": "c" * 32, "by": "eric", "at": "now"}

            def declared(*answers: dict[str, str]) -> None:
                path = records.write("pgu", True)
                path.write_text(json.dumps({"slug": "pgu", "commercial": {"value": True, "accounts": list(answers)}}))

            records.write("pgu", False)
            app_complexity(app, {})
            with mock.patch.object(training_policy, "accounts", lambda runtime, **_k: (accounts.get(runtime, terms),)):
                for at, listing in ((5000.0, "ranked"), (9000.0, [{"runtime": "codex", "model": "gpt-5.5"}, listed[1]])):
                    records.write("pgu", False)
                    check(apply(with_fallbacks(listing)) == "", "the fallbacks")
                    listener.refresh_workflow(lconn)
                    check(pick(at)[0] == "codex", "not commercial: the first, whatever its account")
                    declared()
                    check(pick(at + 1000)[0] == "claude", f"an account nobody confirmed is passed over: {switched}")
                    declared(confirmed)
                    check(pick(at + 2000)[0] == "codex", f"and taken once confirmed: {switched}")
                    records.write("pgu")
                    check(pick(at + 3000)[0] == "codex", f"no setting recorded: its accounts are only listed: {switched}")

                # Another model on the account the role runs on already is no new choice for a project set to commercial
                # before accounts were asked about; another provider's is, listed and ranked.
                nobody = {name: training_policy.Account(training_policy.AGY, fingerprint=name) for name in ("agy", "codex", "claude")}
                accounts.update(nobody)
                same = [{"runtime": "codex", "model": "gpt-5.5"}, {"runtime": "agy", "model": "claude-opus-5-5"}]
                for at, listing in ((13000.0, same), (17000.0, "ranked")):
                    records.write("pgu", False)
                    check(apply(with_fallbacks(listing)) == "", "the fallbacks")
                    listener.refresh_workflow(lconn)
                    check(pick(at)[0] == "codex", f"not commercial: the first: {switched}")
                    records.write("pgu", True)
                    got = pick(at + 1000)
                    check(got[0] == "agy" and got[1].startswith("claude-"), f"the account it runs on: {got}")
    finally:
        server.shutdown()


def app_complexity(app: Any, mappings: dict[str, Any]) -> None:
    from scripts.ticket_board import complexity_ops

    complexity_ops.perform(app, "set_complexity_config", {"mappings": mappings, "reason": "test"},
                           caller_role="director")


def app_ticket(server: Any) -> str:
    base = f"http://127.0.0.1:{server.server_port}"
    made = fixture.post_json(base, "/api/tickets/actions/create_ticket",
                             {"title": "Ranked", "body": "body", "assignee": "director", "needs_audit": True},
                             caller="director", expect=201)
    ticket = made["ticket"]["id"] if "ticket" in made else made["id"]
    fixture.post_json(base, f"/api/tickets/{ticket}/actions/route", {"assignee": "main"}, caller="director")
    fixture.post_json(base, f"/api/tickets/{ticket}/actions/set_complexity",
                      {"complexity": 2, "reason": "moderate"}, caller="director")
    return ticket


def test_the_setting_travels_with_a_move(records: Records) -> None:
    import importlib.machinery
    import importlib.util

    loader = importlib.machinery.SourceFileLoader("vm_migrate", str(ROOT / "scripts" / "switchyard-project-vm-migrate"))
    spec = importlib.util.spec_from_loader("vm_migrate", loader)
    migrate = importlib.util.module_from_spec(spec)
    sys.modules["vm_migrate"] = migrate
    loader.exec_module(migrate)
    ran: list[str] = []

    class Side:
        def __init__(self, held: str) -> None:
            self.held = held

        def sh(self, script: str, **_kwargs: Any) -> str:
            ran.append(script)
            return self.held

    block = json.dumps({"value": False, "reason": "public code"})
    migrate.carry_commercial(Side(block + "\n"), Side(""), "demo")
    check(len(ran) == 2 and ran[1].endswith(f"_commercial demo '{block}'"), f"carried: {ran}")
    ran.clear()
    migrate.carry_commercial(Side(""), Side(""), "demo")
    check(len(ran) == 1, "a project that records nothing stays without")

    class Broken(Side):
        def sh(self, script: str, **_kwargs: Any) -> str:
            raise RuntimeError("the side is gone")

    with mock.patch("builtins.print") as printed:
        why = raised(lambda: migrate.carry_commercial(Side(block), Broken(""), "demo"))
    check(not why and "not carried (the side is gone)" in printed.call_args.args[0]
          and "counts as commercial" in printed.call_args.args[0], f"said, and the move goes on: {why}")

    records.write("demo", False)
    with mock.patch("scripts.tenant_placement._record",
                    lambda slug, _dir: json.loads((records.dir / f"{slug}.json").read_text())), \
            mock.patch("builtins.print") as printed:
        check(migrate.main(["_commercial", "demo"]) == 0, "read")
    check(json.loads(printed.call_args.args[0]) == {"value": False}, f"printed: {printed.call_args}")
    written: list[Any] = []
    with mock.patch.object(project_commercial, "record", lambda slug, held: written.append((slug, held)) or ""):
        check(migrate.main(["_commercial", "demo", block]) == 0 and written == [("demo", json.loads(block))],
              f"written: {written}")


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="syrd1092-") as raw:
        tmp = Path(raw)
        records = Records(tmp)
        # Every account here is one whose terms rule training out; training_check_test has that rule (SYRD-1097).
        training_policy.accounts = lambda *_args, **_kwargs: (
            training_policy.Account(training_policy.CLAUDE_API, training=False),)
        test_makers_and_the_record(records)
        test_a_role_start(records, tmp)
        test_set_role_runtime(records)
        test_add_role(records)
        test_the_switch_helper(records, tmp)
        test_repair_and_reconcile(records)
        test_a_level_the_listener_passes_over(records)
        test_a_projected_configuration(records)
        test_switchyard_new(records, tmp)
        test_the_user_changes_it(records, tmp)
        test_the_command_is_wired(records)
        test_a_workflow_change_and_the_upgrade(records)
        test_a_rebind_an_unknown_model_and_status(records)
        test_the_setting_travels_with_a_move(records)
        with temporary_cluster(prefix="syrd1092-", shutdown="immediate") as cluster:
            test_the_board_and_the_listener(records, cluster, tmp)
    print(f"OK: SYRD-1092 commercial project suite ({CHECKS} checks passed)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
