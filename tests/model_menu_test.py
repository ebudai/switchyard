#!/usr/bin/env python3
"""SYRD-1096: a role's model is chosen from one numbered list of every model its CLI offers.

The User's example was Hermes's `hermes model` screen: the provider's models, numbered, then entering a name and
keeping the current one, the default named in the prompt, and no prices. Every model question of `switchyard new` and
`set-role-runtime` shows that screen, read where it costs no model call: `agy models`, Claude Code's and Codex's
own cached lists, `copilot help config` and, for Hermes, OpenRouter's public list, free variants included.

Round 2: a role is asked one question, the model, from one list of every CLI's models; the row chosen decides the
runtime (`model_rows`). With `--cli` named, the list holds that CLI's models.

For each CLI: the default by Enter, a number, a typed name, keeping, going back, and a list that cannot be read. Each
also runs through the real `input` on a pseudo-terminal, where no screen is wider than 80 columns or taller than 24
lines. Every provider answer here is a stand-in: no CLI runs and nothing reaches the network.
"""

from __future__ import annotations

import json
import os
import pty
import select
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Callable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(ROOT / "tests"))

from scripts import model_menu, model_rows, role_runtime, team_launcher  # noqa: E402
from scripts.ticket_board import model_policy, terminal_select  # noqa: E402
from role_model_repair_test import OWNER, _agreeing_board, _idle_state, _model_in, _ready, _repair, _write_tenant  # noqa: E402
from role_runtime_test import FakeBoard, RuntimeRunner  # noqa: E402
import offline_model_list  # noqa: E402,F401  (no public model list is fetched, SYRD-1096)

CHECKS = 0


def check(condition: object, what: object) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {what}")
    CHECKS += 1


def claude_model(ident: str, name: str, **more: object) -> dict:
    return {"id": ident, "name": name, "section": "main", **more}


CLAUDE_CATALOG = json.dumps({"catalog": {"config": {"models": [
    claude_model("claude-fable-5-2", "Fable 5.2"),
    claude_model("claude-opus-5-6", "Opus 5.6"),
    claude_model("claude-sonnet-5-6", "Sonnet 5.6"),
    claude_model("claude-haiku-5-5", "Haiku 5.5"),
    claude_model("claude-sonnet-4-6", "Sonnet 4.6", section="deprecated"),
    claude_model("claude-off-1", "Off", disabled=True),
]}}})
CODEX_CACHE = json.dumps({"models": [
    {"slug": "gpt-9-luna", "display_name": "GPT-9-Luna", "visibility": "list", "priority": 3},
    {"slug": "gpt-9-astra", "display_name": "GPT-9-Astra", "visibility": "list", "priority": 1},
    {"slug": "gpt-9-hidden", "display_name": "GPT-9-Hidden", "visibility": "hide", "priority": 2},
]})
COPILOT_HELP = '''  `model`: AI model to use for Copilot CLI.
    - "claude-sonnet-9"
    - "gpt-9-sol"
    - "kimi-k9"

'''
AGY_MODELS = ("gemini-3.7-pro\tGemini 3.7 Pro\nclaude-opus-5-5-high\tClaude Opus 5.5 (High)\n"
              "gemini-4-neon-medium\tGemini Neon (Medium)\ngemini-4-hydrogen-high\tGemini Hydrogen (High)\n"
              "gemini-3.5-flash\tGemini 3.5 Flash\n")
HERMES_CONFIG = "model:\n  default: z-ai/glm-5.3:free\n  provider: openrouter\nagent:\n  provider: not-this\n"


def openrouter(extra: int = 0) -> str:
    def entry(ident: str, tools: bool = True) -> dict:
        return {"id": ident, "name": ident, "pricing": {"prompt": "0.000123", "completion": "0.000456"},
                "supported_parameters": ["tools"] if tools else ["temperature"]}

    ids = ["z-ai/glm-5.3:free", "anthropic/claude-sonnet-9", "openai/gpt-9-sol", "poolside/laguna-9"]
    ids += [f"openai/gpt-9-mini-{n:03d}" for n in range(extra)]
    return json.dumps({"data": [*(entry(ident) for ident in ids), entry("openai/no-tools-9", tools=False)]})


class Lists:
    """The owner account's answers to the reads a model list is made of. `unreadable` fails every one."""

    def __init__(self, *, unreadable: bool = False) -> None:
        self.unreadable, self.asked = unreadable, []

    def answer(self, argv: list[str]) -> str | None:
        command = argv[-1]
        if argv[-2:] == ["agy", "models"]:
            return AGY_MODELS
        if argv[-3:] == ["copilot", "help", "config"]:
            return COPILOT_HELP
        if "model-catalog" in command and "/.claude/" in command:
            return CLAUDE_CATALOG
        if "models_cache.json" in command:
            return CODEX_CACHE
        if ".hermes/config.yaml" in command:
            return HERMES_CONFIG
        return None

    def __call__(self, args, **_kwargs):
        argv = list(args)
        self.asked.append(argv)
        text = None if self.unreadable else self.answer(argv)
        return subprocess.CompletedProcess(argv, 1 if text is None else 0, stdout=text or "", stderr="")


class ResearchLists(Lists):
    def answer(self, argv: list[str]) -> str | None:
        return AGY_MODELS + "gemini-4-neon-low\tGemini Neon (Low)\n" if argv[-2:] == ["agy", "models"] else super().answer(argv)


class OpenRouter:
    """Stand-in for the one public list read in this process."""

    def __init__(self, text: str | None) -> None:
        self.text = text

    def __enter__(self) -> None:
        self.saved = model_menu._public_openrouter_models

        def answer() -> str:
            if self.text is None:
                raise OSError("syrd1096: no network")
            return self.text

        model_menu._public_openrouter_models = answer

    def __exit__(self, *_exc: object) -> None:
        model_menu._public_openrouter_models = self.saved


def plan(cli: str, *answers: str, runner: Lists | None = None, router: str | None = "",
         role: str = "main") -> tuple[SimpleNamespace, list[str], list[str]]:
    """The model question of one named runtime (`--cli`): `answers`, then Enter. Back is raised to the caller."""
    queue, asked, shown = list(answers), [], []

    def ask(prompt: str) -> str:
        asked.append(prompt)
        return queue.pop(0) if queue else ""

    with OpenRouter(openrouter() if router == "" else router):
        try:
            field = team_launcher._model_field(role, runner=runner or Lists(), owner_args=(), print_func=shown.append)
            model = terminal_select.select_one(field, {"runtime": cli}, input_func=ask, print_func=shown.append)
        except terminal_select.Back:
            raise
        except terminal_select.Cancelled as exc:
            check(False, f"{cli}: the question gave up after {answers}: {type(exc).__name__} {asked}")
    return SimpleNamespace(model=model), asked, shown


def one_list(*answers: str, cli: str = "codex", runner: Lists | None = None, role: str = "main",
             router: str | None = "", **kwargs: object) -> tuple[object, list[str], list[str]]:
    """One role's questions: the model from every CLI's list, then `answers`; every later question takes Enter."""
    queue, asked, shown = list(answers), [], []

    def ask(prompt: str) -> str:
        asked.append(prompt)
        return queue.pop(0) if queue else ""

    with OpenRouter(openrouter() if router == "" else router):
        try:
            chosen = team_launcher._prompt_role_runtime_plan(
                role, default_cli=cli, runner=runner or Lists(), owner_args=(), input_func=ask, print_func=shown.append,
                **kwargs)
        except terminal_select.Back:
            raise
        except terminal_select.Cancelled as exc:
            check(False, f"{role}: the question gave up after {answers}: {type(exc).__name__} {asked}")
    return chosen, asked, shown


def rows_of(shown: list[str]) -> list[str]:
    """Every numbered model row printed, in order, without its number and marks."""
    rows: list[str] = []
    inside = False
    for line in shown:
        if line.endswith(":") and not line.startswith(" "):
            inside = line.endswith(" model:")
        elif inside and line.startswith("  ") and ") " in line[:7] and not line.endswith(("('c')", "('k')", "('b')")):
            rows.append(line.split(") ", 1)[1].split("  [")[0])
    return rows


def models_shown(shown: list[str]) -> list[str]:
    """The model rows of the model question's last screen: what it numbers before the other entries."""
    rows: list[str] = []
    inside = False
    for line in shown:
        if line.endswith(" model:"):
            rows, inside = [], True
        elif inside and line.endswith("('c')"):
            inside = False
        elif inside and line.startswith("  ") and ") " in line[:7]:
            rows.append(line.split(") ", 1)[1])
    return rows


#: Per CLI: the model Enter takes, the model at number 2, and words its list's source line holds.
EXPECTED = {
    "claude": ("claude-opus-5-6", "claude-fable-5-2", "listed by Claude Code's model list in this account"),
    "claude-sdk": ("claude-opus-5-6", "claude-opus-5-6", "listed by Claude Code's model list in this account"),
    "codex": ("gpt-9-astra", "gpt-9-luna", "listed by Codex's model list in this account"),
    "agy": ("gemini-4-neon-medium", "gemini-3.7-pro", "listed by agy models in this account"),
    "copilot": ("claude-sonnet-9", "gpt-9-sol", "listed by copilot help config"),
    "hermes": ("", "openai/gpt-9-sol", "listed by OpenRouter's public model list"),
}


def test_each_cli_takes_enter_a_number_a_typed_name_and_keep() -> None:
    for cli, (enter, second, source) in EXPECTED.items():
        chosen, asked, shown = plan(cli, "")
        check(chosen.model == enter, f"{cli}: Enter takes {enter or 'no model'}: {chosen}")
        check(any(source in line for line in shown), f"{cli}: says where the list came from: {shown[:4]}")
        check(any(line.endswith(("('c')",)) and "Enter a model name" in line for line in shown)
              and any("('k')" in line for line in shown) and any("('b')" in line for line in shown),
              f"{cli}: entering a name, keeping and going back are offered: {shown[-8:]}")
        chosen, _asked, shown = plan(cli, "2")
        check(chosen.model == second, f"{cli}: 2 takes the second model listed: {chosen} {models_shown(shown)}")
        rows = models_shown(shown)
        chosen, _asked, _shown = plan(cli, "c", "my-own-model")
        check(chosen.model == "my-own-model", f"{cli}: a typed name: {chosen}")
        numbered = next(line for line in shown if "Enter a model name" in line).split(")")[0].strip()
        chosen, _asked, _shown = plan(cli, numbered, "my-numbered-model")
        check(numbered == str(len(rows) + 1) and chosen.model == "my-numbered-model",
              f"{cli}: entering a name is also the number after the last model ({numbered}, {len(rows)}): {chosen}")
        chosen, _asked, _shown = plan(cli, "k")
        check(chosen.model == "", f"{cli}: a new role has no model to keep, so keeping names none: {chosen}")
        try:
            went = plan(cli, "b")
        except terminal_select.Back:
            went = None
        check(went is None, f"{cli}: going back leaves the question: {went}")


def test_a_claude_glm_role_is_asked_the_same_way() -> None:
    """`switchyard new` does not offer claude-glm as a runtime; `set-role-runtime --cli claude-glm` asks its model."""
    for answer, expected in (("", "glm-5.4"), ("2", "glm-5.3-flash"), ("k", "")):
        shown: list[str] = []
        chosen = terminal_select.select_one(
            team_launcher._model_field("app", runner=Lists(), print_func=shown.append), {"runtime": "claude-glm"},
            input_func=lambda _p: answer, print_func=shown.append)
        check(chosen == expected and any("UNVERIFIED: recorded" in line for line in shown) and " Z.ai" in shown,
              f"claude-glm, {answer!r}: the release's catalog, the same screen: {chosen} {shown}")


def test_the_list_is_every_model_grouped_by_maker_with_no_prices() -> None:
    _chosen, _asked, shown = plan("claude")
    text = "\n".join(shown)
    check(all(name in text for name in ("Fable 5.2", "Opus 5.6", "Sonnet 5.6", "Haiku 5.5"))
          and "Sonnet 4.6" not in text and "Off" not in models_shown(shown),
          f"Claude Code's list, without its deprecated and disabled entries: {text}")
    check(" Anthropic" in shown and "[recommended, default]" in text, f"under its maker, the recommended one marked: {shown}")
    _chosen, asked, shown = plan("codex")
    check("GPT-9-Hidden" not in "\n".join(shown) and "main model [GPT-9-Astra]: " in asked,
          f"Codex's own order, without what it hides, the default named in the prompt: {asked} {shown}")
    _chosen, _asked, shown = plan("agy")
    check([line for line in shown if line in (" Google", " Anthropic")] == [" Google", " Anthropic"]
          and models_shown(shown)[-1] == "claude-opus-5-5-high" and "gemini-4-hydrogen-high" not in "\n".join(shown),
          f"agy lists each maker's models together, under one heading, without the retired ones: {shown}")
    _chosen, asked, shown = plan("hermes")
    text = "\n".join(shown)
    headings = [line.strip() for line in shown if line.startswith(" ") and not line.startswith("  ")]
    check(headings == ["anthropic", "openai", "poolside", "z-ai"],
          f"one heading a vendor: {headings}")
    check("z-ai/glm-5.3:free" in text and "no-tools" not in text,
          f"OpenRouter's free variants are listed, and models that take no tool calls are not: {text}")
    check("0.000" not in text and "$" not in text.replace("$HOME", ""), f"no prices: {text}")
    check("main model [hermes's own default]: " in asked, f"Hermes's Enter keeps its own default: {asked}")
    router_screen = plan("claude", role="router")[2]
    check(any("Haiku 5.5" in line and "recommended" in line for line in router_screen),
          f"Router's recommended model is Haiku: {router_screen}")


def test_a_list_that_cannot_be_read_falls_back_to_the_catalog_and_says_so() -> None:
    for cli, said, first in (("claude", "Claude Code's model list in this account could not be read", "claude-opus-5-6"),
                             ("claude-sdk", "Claude Code's model list in this account could not be read", "claude-opus-5-6"),
                             ("codex", "Codex's model list in this account could not be read", "gpt-6.1-sol"),
                             ("copilot", "copilot help config could not be read", "claude-sonnet-5.5"),
                             ("agy", "`agy models` could not be read", "gemini-4-neon-medium")):
        chosen, _asked, shown = plan(cli, runner=Lists(unreadable=True))
        check(chosen.model == first and any("UNVERIFIED: recorded" in line and said in line for line in shown),
              f"{cli}: the release's catalog, and says why: {chosen} {shown[:3]}")
    chosen, _asked, shown = plan("hermes", router=None, runner=Lists(unreadable=True))
    check(chosen.model == "" and any("OpenRouter's model list could not be read" in line for line in shown),
          f"hermes: nothing is recorded for it, so it says so and names none: {chosen} {shown[:3]}")
    chosen, _asked, shown = plan("hermes", "c", "vendor/model-9", router=None, runner=Lists(unreadable=True))
    check(chosen.model == "vendor/model-9", f"hermes: a name can still be entered: {chosen}")


def test_hermes_on_another_provider_or_with_openrouter_unreadable_shows_its_cached_list() -> None:
    cached = json.dumps({"providers": {"nous": {"models": [{"id": "anthropic/claude-nous-9"}]},
                                       "openrouter": {"models": [{"id": "openai/gpt-cached-9"}]}}})

    class Cached(Lists):
        def __init__(self, provider: str) -> None:
            super().__init__()
            self.provider = provider

        def answer(self, argv: list[str]) -> str | None:
            if "model_catalog.json" in argv[-1]:
                return cached
            if "config.yaml" in argv[-1]:
                return f"model:\n  provider: {self.provider}\n"
            return super().answer(argv)

    _chosen, _asked, shown = plan("hermes", runner=Cached("nous"))
    text = "\n".join(shown)
    check("claude-nous-9" in text and "glm" not in text
          and "  (listed by Hermes's cached list for nous, which may leave models out)" in shown,
          f"signed in to another provider, its own list and not OpenRouter's: {shown[:8]}")
    _chosen, _asked, shown = plan("hermes", runner=Cached("auto"))
    check(any("listed by OpenRouter's public model list" in line for line in shown),
          f"a provider left at auto is shown OpenRouter's list: {shown[:4]}")
    _chosen, _asked, shown = plan("hermes", runner=Cached("openrouter"), router=None)
    check("gpt-cached-9" in "\n".join(shown) and any("OpenRouter's model list could not be read; listed by Hermes's cached "
                                                    "list for openrouter" in line for line in shown),
          f"OpenRouter unreadable: Hermes's cached list, and says so: {shown[:8]}")


def test_every_place_that_asks_applies_the_projects_setting() -> None:
    hidden = "not shown, because"
    # `switchyard new`: the role plan's own setting.
    shown: list[str] = []

    def ask(prompt: str) -> str:
        return "cancel" if prompt.startswith("director model") else ""

    saved_hermes = model_rows.HERMES_CONFIGURED_MODELS
    model_rows.HERMES_CONFIGURED_MODELS = (
        *saved_hermes,
        model_menu.Choice("z-ai/glm-5.3:free", "GLM 5.3 Free"),
    )
    try:
        for commercial, expected in ((True, True), (False, False)):
            shown.clear()
            try:
                with OpenRouter(openrouter()):
                    team_launcher._prompt_switchyard_role_plan(
                        commercial=commercial, input_func=ask, print_func=shown.append)
            except SystemExit:
                pass
            check(any(hidden in line for line in shown) is expected,
                  f"new, commercial={commercial}: {[line for line in shown if 'shown' in line]}")
    finally:
        model_rows.HERMES_CONFIGURED_MODELS = saved_hermes
    # `set-role-runtime`: porter has no root record, which counts as commercial.
    with OpenRouter(openrouter()):
        code, after, _asked, lines, _ = set_role(["cancel"], runtime="hermes")
    check(code == 1 and after == "claude-sonnet-5-6" and any(hidden in line and "porter is commercial" in line for line in lines),
          f"set-role-runtime: {code} {after} {[line for line in lines if 'shown' in line]}")


def test_the_question_after_the_account_exists_goes_back_or_keeps_to_the_setting() -> None:
    from scripts import model_validation

    with tempfile.TemporaryDirectory(prefix="syrd1096-late.") as tmp:
        config_path = _write_tenant(Path(tmp), model="hermes-gone", cli="hermes")
        config = team_launcher.load_project_config("porter", config_path)
        report = team_launcher.FirstRunAuthReport(
            {}, [], [], {}, [("audit", "hermes", "hermes-gone", ("anthropic/claude-sonnet-9",))], owner_user=OWNER)
        shown: list[str] = []
        with OpenRouter(openrouter()):
            _updated, after = model_validation.confirm_unknown_models_with_owner(
                config, report, config_path=config_path, runner=Tenant(), interactive=True,
                input_func=lambda _p: "b", print_func=shown.append)
        model = _model_in(config_path)
    check(model == "hermes-gone" and len(after.unknown_model_roles) == 1
          and any("Go back (leave it as it is)" in line for line in shown),
          f"going back leaves the role for the launch gate: {model} {after.unknown_model_roles}")
    check(any("porter is commercial" in line for line in shown), f"and the list keeps to the setting: {shown[:6]}")


def test_a_researcher_on_agy_is_recommended_its_own_model() -> None:
    _chosen, asked, shown = plan("agy", role="researcher", runner=ResearchLists())
    check("researcher model [gemini-4-neon-low]: " in asked
          and any("gemini-4-neon-low  [recommended, default]" in line for line in shown), f"{asked} {shown}")


def test_the_reads_are_the_owners() -> None:
    lists = Lists()
    queue = []
    with OpenRouter(openrouter()):
        for cli in ("claude", "codex", "agy", "copilot", "hermes"):
            team_launcher._prompt_role_runtime_plan(
                "main", default_cli=cli, runner=lists, owner_args=("sudo", "-u", OWNER),
                input_func=lambda _p: "", print_func=queue.append)
    check(lists.asked and all(argv[:3] == ["sudo", "-u", OWNER] for argv in lists.asked),
          f"every list is read as the role's account: {lists.asked}")


def test_models_the_project_may_not_use_are_left_out_and_counted() -> None:
    with model_menu.project_policy(model_policy.Policy(commercial=True, declared=True, project="porter")):
        _chosen, _asked, shown = plan("hermes")
    text = "\n".join(shown)
    check("z-ai/glm-5.3:free" not in text and "poolside" in text and "anthropic/claude-sonnet-9" in text,
          f"free offers are left out; model maker is no longer a rule: {text}")
    check("  (1 model not shown, because porter is commercial: 1 free with terms that allow training)" in shown,
          f"with one line saying how many and why: {shown[:3]}")
    with model_menu.project_policy(model_policy.Policy(commercial=False, declared=True, project="porter")):
        _chosen, _asked, shown = plan("hermes")
    check("z-ai/glm-5.3:free" in "\n".join(shown) and not any("not shown" in line for line in shown),
          f"a project that may use them sees them: {shown}")


def test_a_long_list_pages_and_filters() -> None:
    long = openrouter(extra=90)
    saved_lines, saved_cols = os.environ.get("LINES"), os.environ.get("COLUMNS")
    try:
        os.environ["LINES"], os.environ["COLUMNS"] = "24", "80"
        chosen, asked, shown = plan("hermes", "more", "more", "more", "more", "more", "more", "prev", "z-ai", "", router=long)
        check(chosen.model == "z-ai/glm-5.3:free", f"paging is not a wrong answer, and text filters: {chosen} {asked}")
        _chosen, _asked, shown = plan("hermes", "more", "more", "more", "more", "more", "more", "more", "more", "more",
                                      "more", router=long)
        last = next(line for line in reversed(shown) if line.startswith("  94) ")).split(") ", 1)[1].split("  [")[0]
        chosen, _asked, _shown = plan("hermes", "94", router=long)
        check(chosen.model == last, f"a number past the first screen is the model numbered so: {chosen} {last}")
        _chosen, _asked, shown = plan("hermes", "more", router=long)
        second = [line for line in shown if "of 94:" in line]
        check(len(second) == 2 and "'prev' for the last" in second[1], f"the pages say where they are: {second}")
    finally:
        for k, v in (("LINES", saved_lines), ("COLUMNS", saved_cols)):
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_without_a_terminal_nothing_is_read_from_it_and_the_default_stands() -> None:
    def never(_prompt: str) -> str:
        raise AssertionError("FAILED CHECK: a non-interactive run asked")

    for cli, expected in (("claude", EXPECTED["claude"][0]), ("codex", EXPECTED["codex"][0]),
                          ("agy", EXPECTED["agy"][0]), ("copilot", "kimi-k9")):
        chosen = team_launcher._prompt_role_runtime_plan(
            "main", default_cli=cli, runner=Lists(), interactive=False, input_func=never, print_func=lambda _l: None)
        check(chosen.model == expected, f"{cli}: {chosen}")


# -- set-role-runtime ---------------------------------------------------------------------------------------------------
class Tenant(RuntimeRunner):
    """tmux for a one-role tenant, with the owner's model lists."""

    def __init__(self, *, unreadable: bool = False) -> None:
        super().__init__()
        self.lists = Lists(unreadable=unreadable)

    def __call__(self, args, **kwargs):
        text = self.lists.answer(list(args))
        if text is not None:
            failed = self.lists.unreadable
            return subprocess.CompletedProcess(list(args), int(failed), stdout="" if failed else text, stderr="")
        return super().__call__(args, **kwargs)


def set_role(answers: list[str], *, held: str = "claude-sonnet-5-6", cli: str = "claude", unreadable: bool = False,
             prepare: Callable[[Path], None] | None = None, **kwargs) -> tuple[int, str, list[str], list[str], int]:
    """`set-role-runtime porter audit --cli claude` at a terminal. Returns (code, model after, prompts, lines, restarts)."""
    with tempfile.TemporaryDirectory(prefix="syrd1096.") as tmp:
        root = Path(tmp)
        config_path = _write_tenant(root, model=held, cli=cli)
        _idle_state(config_path, "porter-audit:0.0")
        role_runtime._readiness_blockers = _ready
        asked, shown, queue = [], [], list(answers)
        runner = Tenant(unreadable=unreadable)
        if prepare is not None:
            prepare(config_path)

        def ask(prompt: str) -> str:
            asked.append(prompt)
            if not queue:
                raise AssertionError(f"FAILED CHECK: asked more than was answered: {prompt!r}")
            return queue.pop(0)

        kwargs.setdefault("runtime", "claude")
        kwargs.setdefault("interactive", True)
        try:
            board = _agreeing_board() if cli == "agy" else FakeBoard()
            code = _repair(config_path, board=board, runner=runner, input_func=ask, print_func=shown.append, **kwargs)
        except (terminal_select.Cancelled, SystemExit) as exc:
            check(False, f"the command stopped with {type(exc).__name__}: {exc} after {asked}")
        restarts = sum("kill-session" in call for call in (getattr(runner, "calls", None) or []))
        return code, _model_in(config_path), asked, shown, restarts


def test_set_role_runtime_shows_the_list_and_keeps_or_changes_the_model() -> None:
    code, after, asked, shown, restarts = set_role([""])
    check((code, after) == (0, "claude-opus-5-6") and restarts and asked == ["audit model [Opus 5.6]: "],
          f"Enter takes the recommended model: {code} {after} {asked}")
    check(any("Sonnet 5.6" in line and "[current]" in line for line in shown)
          and any("Keep the current one (claude-sonnet-5-6)" in line for line in shown),
          f"the model it has is marked and offered to keep: {shown}")
    code, after, _asked, _shown, restarts = set_role(["k"])
    check((code, after, restarts) == (0, "claude-sonnet-5-6", 0), f"keeping changes and restarts nothing: {after}")
    code, after, _asked, _shown, _ = set_role(["4"])
    check((code, after) == (0, "claude-haiku-5-5"), f"a number: {after}")
    code, after, _asked, _shown, _ = set_role(["c", "claude-typed-1"])
    check((code, after) == (0, "claude-typed-1"), f"a typed name, as before: {after}")
    code, after, asked, shown, restarts = set_role(["b"])
    check((code, after, restarts) == (1, "claude-sonnet-5-6", 0) and "switchyard: nothing was changed" in shown
          and any("Go back (change nothing)" in line for line in shown),
          f"with --cli there is no earlier question: going back changes nothing: {code} {after} {shown[-3:]}")
    code, after, _asked, shown, _ = set_role(["cancel"])
    check((code, after) == (1, "claude-sonnet-5-6") and "switchyard: cancelled; nothing was changed" in shown,
          f"cancel says so and changes nothing: {code} {shown[-2:]}")


def test_a_typed_name_the_account_does_not_offer_is_refused_before_anything_stops() -> None:
    """Audit, round 1: `--model` refused such a name and the question took it, restarting the role on it."""
    offers = "does not offer 'gemini-nope'; it offers: gemini-3.7-pro, "
    for cli, held in (("agy", "gemini-3.7-pro"), ("agy", "gemini-gone-1"), ("claude", "claude-sonnet-5-6")):
        code, after, asked, shown, restarts = set_role(["c", "gemini-nope", "cancel"], cli=cli, held=held, runtime="agy")
        check((code, after, restarts) == (1, held, 0) and any(offers in line for line in shown)
              and asked[-1] == "audit model (exact value): ",
              f"{cli} on {held}: refused, what is offered said, asked again, nothing changed: {code} {after} {shown[-3:]}")
    code, after, _asked, shown, _ = set_role(["c", "gemini-nope", "gemini-3.5-flash"], cli="agy",
                                             held="gemini-3.7-pro", runtime="agy")
    check((code, after) == (0, "gemini-3.5-flash") and any(offers in line for line in shown),
          f"an offered name typed after it is taken: {code} {after}")
    code, after, _asked, shown, restarts = set_role(["c", *["gemini-nope"] * 5], cli="agy", held="gemini-3.7-pro",
                                                    runtime="agy")
    check((code, after, restarts) == (1, "gemini-3.7-pro", 0)
          and "switchyard: too many invalid answers for model; nothing was changed" in shown,
          f"it stops with nothing changed: {code} {after} {shown[-2:]}")
    code, after, _asked, shown, _ = set_role(["c", "gemini-nope"], cli="agy", held="gemini-3.7-pro", runtime="agy",
                                             unreadable=True)
    check((code, after) == (0, "gemini-nope") and any("`agy models` could not be read" in line for line in shown),
          f"a list that cannot be read refuses nothing (SYRD-250): {code} {after} {shown[:3]}")


def journal_left(*, undone: bool) -> Callable[[Path], None]:
    """A switch of audit cut off before it wrote anything, or one that was undone and left only its journal."""
    def prepare(config_path: Path) -> None:
        config = team_launcher.load_project_config("porter", config_path)
        document, revision = FakeBoard().reader()
        journal = role_runtime.RuntimeJournal(
            project="porter", role="audit", previous_runtime="claude", requested_runtime="claude",
            previous_workflow_revision=revision, previous_workflow_document=document, config_path=str(config_path),
            previous_config_bytes=config_path.read_text(encoding="utf-8"), requested_model="claude-opus-5-6",
            writer=(2 ** 22 + 7, 1))
        if undone:
            journal.role_change = {"model": ["claude-sonnet-5-6", "claude-opus-5-6"]}
            journal.record("projection")
        journal.write(role_runtime.journal_path_for(config, config_path=config_path, role_name="audit"))

    return prepare


def test_taking_up_a_cut_off_switch_asks_nothing() -> None:
    for runtime in ("claude", ""):
        _code, _after, asked, shown, _ = set_role([], prepare=journal_left(undone=False), runtime=runtime)
        check(asked == [], f"its journal already says what it was switching to: {asked} {shown[-3:]}")
    code, after, asked, _shown, _ = set_role(["k"], prepare=journal_left(undone=True))
    check((code, after, asked) == (0, "claude-sonnet-5-6", ["audit model [Opus 5.6]: "]),
          f"an undone switch is nothing to take up, so the question is asked: {code} {after} {asked}")


def test_what_the_public_list_sends_never_reaches_the_terminal_raw() -> None:
    hostile = json.dumps({"data": [
        {"id": "vendor/bad\x1b[31m-9", "name": "Bad", "supported_parameters": ["tools"]},
        {"id": "vendor/good-9", "name": "Good\x1b]0;owned\x07", "supported_parameters": ["tools"]}]})
    _chosen, _asked, shown = plan("hermes", router=hostile)
    text = "\n".join(shown)
    check("vendor/good-9" in text and "vendor/bad" not in text and "\x1b" not in text and "\x07" not in text,
          f"{text!r}")

    class Named(Lists):
        def answer(self, argv: list[str]) -> str | None:
            if "model-catalog" in argv[-1]:
                return json.dumps({"catalog": {"config": {"models": [
                    claude_model("claude-opus-5-6", "Opus\x1b]0;owned\x07 5.6")]}}})
            return super().answer(argv)

    _chosen, _asked, shown = plan("claude", runner=Named())
    text = "\n".join(shown)
    check("1) claude-opus-5-6" in text and "\x1b" not in text and "\x07" not in text,
          f"a name that is not printable is dropped, and the id stands for it: {text!r}")


def test_a_screen_of_one_model_makers_still_fits() -> None:
    """The shape of the real public list: many makers with a model or two each, every one under a heading."""
    many = json.dumps({"data": [{"id": f"maker{n:02d}/model-9", "supported_parameters": ["tools"]} for n in range(60)]})
    saved_lines, saved_cols = os.environ.get("LINES"), os.environ.get("COLUMNS")
    try:
        os.environ["LINES"], os.environ["COLUMNS"] = "24", "80"
        _chosen, _asked, shown = plan("hermes", router=many)
        start = shown.index("main model:")
        end = next(i for i, line in enumerate(shown) if i > start and line.startswith("  (number, part of a name"))
        check(end - start + 2 <= 24 and "  (1-6 of 60: 'more' for the next page)" in shown,
              f"80x24: {end - start + 2} lines with the prompt: {shown[start:end + 1]}")
        os.environ["LINES"], os.environ["COLUMNS"] = "50", "120"
        _chosen, _asked, tall_shown = plan("hermes", router=many)
        check(any("1-21 of 60" in line for line in tall_shown),
              f"120x50 uses the taller terminal: {[l for l in tall_shown if 'of 60' in l]}")
    finally:
        for k, v in (("LINES", saved_lines), ("COLUMNS", saved_cols)):
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_an_invalid_answer_after_a_filter_puts_the_default_back() -> None:
    shown: list[str] = []
    asked: list[str] = []
    queue = ["gemini-3", "zzz", ""]

    def ask(prompt: str) -> str:
        asked.append(prompt)
        return queue.pop(0) if queue else ""

    chosen = terminal_select.select_one(team_launcher._model_field("main", runner=Lists(), print_func=shown.append),
                                        {"runtime": "agy"}, input_func=ask, print_func=shown.append)
    check(chosen == "gemini-4-neon-medium" and len(asked) == 3 and asked[1] != asked[0] == asked[2],
          f"filtered, Enter takes what is on the screen; the whole list again, its own default again: {chosen} {asked}")


def test_a_retired_model_can_still_be_kept() -> None:
    """Keeping is "change nothing", not "choose the model it has again", which a retired model is refused as."""
    code, after, _asked, shown, restarts = set_role(["k"], held="gemini-4-hydrogen-high", cli="agy", runtime="agy")
    check((code, after, restarts) == (0, "gemini-4-hydrogen-high", 0),
          f"{code} {after} restarts={restarts} {shown[-3:]}")


def test_enter_keeps_the_current_model_where_none_is_recommended() -> None:
    shown: list[str] = []
    chosen = terminal_select.select_one(
        team_launcher._model_field("app", runner=Lists(), current="gpt-9-luna", print_func=shown.append),
        {"runtime": "codex"}, input_func=lambda _p: "", print_func=shown.append)
    check(chosen == "gpt-9-luna" and any("GPT-9-Luna  [current]" in line for line in shown), f"{chosen} {shown}")


def test_long_names_and_descriptions_stay_within_the_width() -> None:
    long = json.dumps({"data": [{"id": "vendor/" + "x" * 120, "supported_parameters": ["tools"]}]})
    _chosen, _asked, shown = plan("hermes", router=long)
    check(max(len(line) for line in shown if "vendor/xxx" in line) == 79, f"a long id is cut at 79: {shown}")
    shown = []
    field = team_launcher.Field(
        name="model",
        kind="single",
        title="main model",
        choices=(model_menu.Choice("claude-opus-5-6", "Opus 5.6", "Very detailed model description " * 5),),
        default="claude-opus-5-6",
        allow_custom=True,
    )
    model_menu.ask(
        field,
        field.choices,
        model_menu.Menu(runtime="claude", recommended="claude-opus-5-6"),
        input_func=lambda _p: "",
        print_func=shown.append,
    )
    row = next(line for line in shown if line.startswith("  1) Opus 5.6"))
    check(len(row) <= 79 and row.endswith("...  [recommended, default]"),
          f"a long description is shortened and the marks stay: {len(row)} {row!r}")


def test_going_back_from_an_optional_roles_model_asks_its_own_question_again() -> None:
    from scripts import (detective_onboarding, documentation_onboarding, plan_onboarding, research_onboarding,
                         router_onboarding)

    implementers = ("main", "ops")
    for name, prompt_role, leading, on in (
            ("router", router_onboarding.prompt_router, (implementers,), "on"),
            ("detective", detective_onboarding.prompt_detective, (), "on"),
            ("librarian", documentation_onboarding.prompt_documentation, (implementers,), "librarian"),
            ("researcher", research_onboarding.prompt_research, (implementers,), "researcher"),
            ("planner", plan_onboarding.prompt_plan, (implementers,), "planner")):
        asked: list[str] = []
        queue = [on, "b", "off"]

        def ask(prompt: str) -> str:
            asked.append(prompt)
            return queue.pop(0) if queue else ""

        keywords = {"runner": Lists(), "owner_args": (), "unverified_because": "", "input_func": ask,
                    "print_func": lambda _line: None}
        with OpenRouter(openrouter()):
            try:
                got = prompt_role(*leading, **keywords)
            except (SystemExit, terminal_select.Back) as exc:
                check(False, f"{name}: going back ended the run: {type(exc).__name__} {exc} {asked}")
        titles = [prompt.split(" [")[0] for prompt in asked]
        check(len(titles) == 3 and titles[0] == titles[2] and titles[1] == f"{name} model" and not queue,
              f"{name}: its question, its model, back, its question again: {titles} {got}")


# -- one list of every CLI's models (round 2) ---------------------------------------------------------------------------
def test_no_question_asks_for_a_runtime() -> None:
    asked: list[str] = []
    shown: list[str] = []
    with OpenRouter(openrouter()):
        plan_ = team_launcher._prompt_switchyard_role_plan(
            runner=Lists(), commercial=False, input_func=lambda prompt: asked.append(prompt) or "",
            print_func=shown.append)
    check(not [line for line in [*asked, *shown] if "director runtime" in line or " runtime [" in line
               or line.endswith(" runtime:")], f"no runtime is asked or named as a question: {asked}")
    for chosen in plan_:
        mine = [prompt.split(" [")[0] for prompt in asked if prompt.startswith(f"{chosen.role} ")]
        check(mine == [f"{chosen.role} model", f"{chosen.role} effort"], f"{chosen.role}: its model, then effort: {mine}")


class ManyWays(Lists):
    """Copilot and agy also offer Claude Opus 5.6, which Claude Code and the API credits do."""

    def answer(self, argv: list[str]) -> str | None:
        if argv[-3:] == ["copilot", "help", "config"]:
            return COPILOT_HELP.replace('"claude-sonnet-9"', '"claude-opus-5.6"')
        if argv[-2:] == ["agy", "models"]:
            return AGY_MODELS + "claude-opus-5-6-high\tClaude Opus 5.6 (High)\n"
        return super().answer(argv)


def test_the_ways_to_one_model_stand_together_the_makers_own_cli_first() -> None:
    """Each distinct model is listed once; native-CLI models (Anthropic, OpenAI, Google) come first."""
    saved_lines = os.environ.get("LINES")
    os.environ["LINES"] = "50"
    try:
        _chosen, _asked, shown = one_list(cli="claude", runner=ManyWays())
    finally:
        if saved_lines is None:
            os.environ.pop("LINES", None)
        else:
            os.environ["LINES"] = saved_lines
    rows = rows_of(shown)
    check(rows.count("Claude Opus 5.6") == 1, f"each distinct model appears once: {rows}")
    check(not [row for row in rows if any(s in row for s in ("monthly API credits", "through Antigravity",
                                                             "through GitHub Copilot", "through Hermes", "effort"))],
          f"no duplicate harness/billing suffixes: {rows}")
    # Anthropic, OpenAI and Google native models all come before Hermes/other models.
    check(rows.index("GPT-9-Astra") < rows.index("Qwen4 Max")
          and rows.index("gemini-3.7-pro") < rows.index("Qwen4 Max"),
          f"Anthropic, OpenAI and Google native models precede Hermes models: {rows}")
    one = model_menu.Choice("claude-opus-5-6", "Claude Opus 5.6")
    listed = [choice.value for choice in model_rows.rows((("agy", (one,)), ("claude", (one,))))]
    check(listed == ["claude claude-opus-5-6"],
          f"the maker's own CLI wins and deduplicates the model, whatever order the lists are read in: {listed}")


#: For each distinct model row: its expected (runtime, model) resolved directly from the model.
ROWS = (
    ("claude", "Claude Haiku 5.5", "claude-haiku-5-5"),
    ("codex", "GPT-9-Luna", "gpt-9-luna"),
    ("agy", "gemini-3.7-pro", "gemini-3.7-pro"),
    ("hermes", "Qwen4 Max", "qwen/qwen4-max"),
    ("copilot", "kimi-k9", "kimi-k9"),
)


def test_a_row_of_each_cli_gives_what_the_two_questions_gave() -> None:
    for runtime, row, model in ROWS:
        chosen, asked, shown = one_list(row, cli="codex")
        before, _asked, _shown = plan(runtime, "c", model) if runtime != "agy" else plan(runtime, model)
        effort = ""
        if team_launcher.runtime_catalog.runtime_takes_effort(runtime):
            effort = terminal_select.select_one(team_launcher._effort_field("main"), {"runtime": runtime},
                                                input_func=lambda _p: "", print_func=lambda _l: None)
        check((chosen.cli, chosen.model, chosen.effort) == (runtime, before.model, effort),
              f"{row!r}: {(chosen.cli, chosen.model, chosen.effort)} against {(runtime, before.model, effort)} {shown[-6:]}")
        check(("main effort [" in asked[-1]) is bool(effort), f"{row!r}: effort asked only where the way has levels: {asked}")
    chosen, _asked, shown = one_list("Hermes's own default model, as its setup names it")
    check((chosen.cli, chosen.model) == ("hermes", ""), f"Hermes's own setup has a row too: {chosen} {shown[-6:]}")
    # Antigravity leveled families collapse to one row and delay-select effort at the effort stage.
    chosen, asked, shown = one_list("gemini-4-neon", "low", cli="codex", runner=ResearchLists())
    check((chosen.cli, chosen.model, chosen.effort) == ("agy", "gemini-4-neon-low", "")
          and asked[-1] == "main effort [medium]: ",
          f"agy live family delay-selects effort into the concrete model id: {chosen} {asked}")
    chosen, asked, shown = one_list("Gemini Neon", "high", cli="codex", runner=Lists(unreadable=True))
    check((chosen.cli, chosen.model, chosen.effort) == ("agy", "gemini-4-neon-high", "")
          and asked[-1] == "main effort [medium]: ",
          f"agy recorded family delay-selects effort into the concrete model id: {chosen} {asked}")
    # A model offered by multiple non-native harnesses (hermes + copilot) asks which harness, defaulting to Hermes.
    saved_hermes = model_rows.HERMES_CONFIGURED_MODELS
    model_rows.HERMES_CONFIGURED_MODELS = (*saved_hermes, model_menu.Choice("moonshotai/kimi-k9", "Kimi K9"))
    try:
        chosen, asked, shown = one_list("Kimi K9", "", cli="codex")
        check((chosen.cli, chosen.model) == ("hermes", "moonshotai/kimi-k9")
              and any("which way [Hermes]" in p for p in asked),
              f"multi-harness non-native model asks which way, defaulting to Hermes: {chosen} {asked}")
        chosen, asked, shown = one_list("Kimi K9", "2", cli="codex")
        check((chosen.cli, chosen.model) == ("copilot", "kimi-k9")
              and any("which way [Hermes]" in p for p in asked),
              f"choosing the second harness picks Copilot: {chosen} {asked}")
    finally:
        model_rows.HERMES_CONFIGURED_MODELS = saved_hermes


def test_enter_takes_the_roles_recommended_model_which_is_in_the_first_part() -> None:
    for cli in ("claude", "codex", "agy", "hermes"):
        enter = EXPECTED[cli][0]
        chosen, asked, shown = one_list(cli=cli)
        check((chosen.cli, chosen.model) == (cli, enter), f"{cli}: Enter takes {enter or 'no model'}: {chosen}")
        first = shown[:next(i for i, line in enumerate(shown) if "('c')" in line)]
        check(any("default]" in line for line in first), f"{cli}: the default stands on the first screen: {first}")


def test_keeping_and_going_back_on_the_one_list() -> None:
    chosen, _asked, shown = one_list("k", cli="codex")
    check((chosen.cli, chosen.model) == ("codex", "")
          and any("Name no model: Codex's own default  ('k')" in line for line in shown)
          and not any("('b')" in line for line in shown),
          f"a new role keeps by naming none; the first question has no earlier one: {chosen} {shown[-6:]}")
    held = team_launcher.RoleSelection(role="main", cli="agy", model="gemini-3.5-flash")
    for answer in ("k", ""):
        chosen, _asked, shown = one_list(answer, cli="codex", configured=held)
        check((chosen.cli, chosen.model) == ("agy", "gemini-3.5-flash")
              and any("Keep the current one (gemini-3.5-flash)" in line for line in shown),
              f"{answer!r} keeps what it has, on its runtime: {chosen} {shown[-6:]}")
    for answer in ("b",):
        try:
            went = one_list(answer, back_label="Go back")
        except terminal_select.Back:
            went = None
        check(went is None, f"back is raised to the question before: {went}")


def test_a_typed_name_asks_for_its_way_only_when_it_must() -> None:
    chosen, asked, _shown = one_list("c", "gpt-9-luna")
    check((chosen.cli, chosen.model) == ("codex", "gpt-9-luna") and not any("which way" in p for p in asked),
          f"one CLI has it, so nothing more is asked: {chosen} {asked}")
    chosen, asked, shown = one_list("c", "claude-opus-5-6")
    check((chosen.cli, chosen.model) == ("claude", "claude-opus-5-6") and not any("which way" in p for p in asked),
          f"native CLI (claude) is chosen directly for Claude models without asking: {chosen} {asked}")
    chosen, asked, shown = one_list("c", "vendor/unknown-9", "Hermes")
    check((chosen.cli, chosen.model) == ("hermes", "vendor/unknown-9")
          and any("no list has 'vendor/unknown-9'" in line for line in shown), f"no list has it: {chosen} {shown[-10:]}")
    chosen, asked, shown = one_list("c", "gpt-77-zeta", "", cli="claude")
    check((chosen.cli, chosen.model) == ("codex", "gpt-77-zeta") and "main model, which way [Codex]: " in asked,
          f"for a name no list has, Enter takes its maker's own CLI, before the role's default: {chosen} {asked}")
    for typed in (("c", "gemini-4-hydrogen-high"), ("gemini-4-hydrogen-high",)):
        chosen, asked, shown = one_list(*typed, cli="codex")
        check((chosen.cli, chosen.model) == ("codex", "gpt-9-astra") and not any("which way" in p for p in asked)
              and any("gemini-helium-high" in line for line in shown),
              f"{typed}: a retired name is refused, its replacement named, and the list asked again: {chosen} {shown[-8:]}")
    chosen, asked, _shown = one_list("GPT-9-Astra", cli="claude")
    check((chosen.cli, chosen.model) == ("codex", "gpt-9-astra") and len(asked) == 2,
          f"a row's whole name takes that row: {chosen} {asked}")
    chosen, asked, _shown = one_list("Claude Opus 5.6", cli="codex")
    check((chosen.cli, chosen.model) == ("claude", "claude-opus-5-6") and len(asked) == 2,
          f"a row's whole name takes it directly: {chosen} {asked}")
    chosen, _asked, shown = one_list("claude-opus-5-6")
    check((chosen.cli, chosen.model) == ("claude", "claude-opus-5-6"),
          f"a deduplicated model id typed at the list picks its single row directly: {chosen} {shown[-8:]}")


def test_a_list_that_cannot_be_read_is_said_once_and_the_catalogue_stands_in() -> None:
    shown: list[str] = []
    with OpenRouter(None):
        plan_ = team_launcher._prompt_switchyard_role_plan(
            runner=Lists(unreadable=True), commercial=False, input_func=lambda _p: "", print_func=shown.append,
            owner_user="")
    check(sum("release's catalogue of" in line for line in shown) == 1
          and sum("the release's Hermes models" in line for line in shown) == 1,
          f"said once for the whole run: {[line for line in shown if line.startswith('  (')]}")
    check([(c.role, c.cli, c.model) for c in plan_][-1] == ("ops", "codex", "gpt-6.1-sol"), f"{plan_}")


def test_the_one_list_keeps_to_the_projects_setting_row_by_row() -> None:
    saved_hermes = model_rows.HERMES_CONFIGURED_MODELS
    model_rows.HERMES_CONFIGURED_MODELS = (*saved_hermes, model_menu.Choice("z-ai/glm-5.3:free", "GLM 5.3 Free"))
    try:
        with model_menu.project_policy(model_policy.Policy(commercial=True, declared=True, project="porter")):
            _chosen, _asked, shown = one_list()
        text = "\n".join(shown)
        check("glm-5.3:free" not in text and any("not shown, because this project" in line or
                                                 "not shown, because porter is commercial" in line for line in shown),
              f"the free offer's row is left out and counted: {[line for line in shown if 'shown' in line]}")
        # Typed rather than picked, it is refused at the question, naming the role, and the question goes on.
        with model_menu.project_policy(model_policy.Policy(commercial=True, declared=True, project="porter")):
            chosen, asked, shown = one_list("c", "z-ai/glm-5.3:free", "", "GPT-9-Luna")  # Hermes alone lists it: no way asked
        refused = [line for line in shown if "role main" in line and "glm-5.3:free" in line]
        check((chosen.cli, chosen.model) == ("codex", "gpt-9-luna") and len(refused) == 1
              and asked.count("main model (exact name, Enter for the list): ") == 2,
              f"a refused typed name is said and asked again: {chosen} {refused} {asked}")
    finally:
        model_rows.HERMES_CONFIGURED_MODELS = saved_hermes


def test_add_role_asks_the_one_list_and_enter_names_no_model() -> None:
    config = SimpleNamespace(project="syrd1096-nobody")

    def ask_for(*answers: str) -> tuple[tuple[str, str], list[str]]:
        queue, shown = list(answers), []
        with OpenRouter(openrouter()):
            return model_rows.for_new_role(
                config, "perf", runtimes=("claude", "codex", "agy"), owner_args=(), runner=Lists(),
                input_func=lambda _p: queue.pop(0) if queue else "", print_func=shown.append), shown

    got, shown = ask_for("")
    check(got == ("codex", "") and any("Go back (change nothing)" in line for line in shown), f"{got} {shown[-6:]}")
    got, _shown = ask_for("gemini-3.7-pro")
    check(got == ("agy", "gemini-3.7-pro"), f"the row chosen decides the runtime: {got}")


def test_set_role_runtime_with_neither_flag_asks_the_one_list() -> None:
    code, after, asked, shown, restarts = set_role(["k"], runtime="")
    check((code, after, restarts) == (0, "claude-sonnet-5-6", 0) and asked == ["audit model [Claude Opus 5.6]: "],
          f"one question, and keeping changes nothing: {code} {after} {asked}")
    code, after, asked, shown, _ = set_role(["Claude Haiku 5.5"], runtime="")
    check((code, after) == (0, "claude-haiku-5-5") and len(asked) == 1, f"a row on the same runtime: {after} {asked}")
    code, after, asked, shown, restarts = set_role(["GPT-9-Luna"], runtime="", dry_run=True)
    check((code, after, restarts) == (0, "claude-sonnet-5-6", 0) and len(asked) == 1
          and any("would move audit from claude to codex" in line for line in shown),
          f"a row of another CLI moves the role to it: {shown[-3:]}")
    code, after, _asked, shown, restarts = set_role(["b"], runtime="")
    check((code, after, restarts) == (1, "claude-sonnet-5-6", 0) and "switchyard: nothing was changed" in shown,
          f"there is no earlier question: {code} {shown[-3:]}")
    code, after, _asked, shown, _ = set_role(["cancel"], runtime="")
    check((code, after) == (1, "claude-sonnet-5-6") and "switchyard: cancelled; nothing was changed" in shown,
          f"{code} {shown[-2:]}")


def test_naming_no_model_drops_one_the_account_refuses() -> None:
    code, after, asked, shown, restarts = set_role(["k"], cli="agy", held="gemini-gone-9", runtime="")
    check((code, after, restarts, len(asked)) == (0, None, 1, 1),
          f"'k' names none, so the refused model is dropped and the role restarted: {code} {after} {restarts} {shown[-4:]}")
    code, after, _asked, shown, restarts = set_role(["k"], cli="agy", held="gemini-3.7-pro", runtime="")
    check((code, after, restarts) == (0, "gemini-3.7-pro", 0),
          f"'k' on a model the account has keeps it and restarts nothing: {code} {after} {restarts} {shown[-4:]}")


def test_set_role_runtime_refuses_on_the_way_what_the_account_cannot_run() -> None:
    code, after, _asked, shown, restarts = set_role(["c", "gemini-nope", "Antigravity", "cancel"], runtime="")
    check((code, after, restarts) == (1, "claude-sonnet-5-6", 0)
          and any("does not offer 'gemini-nope'; it offers: " in line for line in shown),
          f"agy's account does not offer it: {code} {after} {shown[-4:]}")
    code, after, asked, shown, _ = set_role([""], cli="agy", held="gemini-gone-1", runtime="")
    check((code, after) == (0, "gemini-4-neon-medium")
          and any("does not offer audit's configured model 'gemini-gone-1'" in line for line in shown)
          and not any("Keep the current one (gemini-gone-1)" in line for line in shown),
          f"a configured model the account lost is said, not kept, and Enter repairs it: {code} {after} {shown[:3]}")


def test_a_local_model_role_is_offered_to_keep_its_local_model() -> None:
    from hermes_local_profile_test import MODEL, profile

    def local(config_path: Path) -> None:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
        raw["roles"][0].update(model=MODEL, hermes_local=profile().entry())
        config_path.write_text(json.dumps(raw), encoding="utf-8")

    handed: list[dict] = []
    saved = role_runtime.switch_role_runtime

    def switch(_config: object, **kwargs: object) -> object:
        handed.append(kwargs)
        return SimpleNamespace(configured_changed=False, forced=False, reason="", describe=lambda: "switchyard: unchanged")

    role_runtime.switch_role_runtime = switch
    try:
        code, after, asked, shown, _ = set_role(["k"], held="", cli="hermes", runtime="", prepare=local)
    finally:
        role_runtime.switch_role_runtime = saved
    text = "\n".join(shown)
    check((code, after, len(asked)) == (0, MODEL, 1)
          and [(kwargs["runtime"], kwargs["model"]) for kwargs in handed] == [("hermes", None)],
          f"keeping hands the switch no model to change: {code} {after} {handed} {shown[-6:]}")
    check("Keep the current one (" in text and MODEL.split("/")[-1][:12] in text and "Name no model" not in text
          and "needs --no-local-qwen" in text and "through Hermes" not in "\n".join(
              line for line in shown if "Keep the current" not in line),
          f"what keep names is the local model, and no hosted Hermes row is offered: {shown}")


def test_set_role_runtime_with_flags_asks_nothing() -> None:
    for extra, expected in (({"model": "claude-haiku-5-5"}, "claude-haiku-5-5"), ({"effort": "low"}, "claude-sonnet-5-6")):
        code, after, asked, _shown, _ = set_role([], **extra)
        check((code, after, asked) == (0, expected, []), f"{extra}: {code} {after} {asked}")
    # An effort with no --cli says what it changes too: the role keeps its runtime and its model, at a terminal or not.
    for held, effort, terminal in (("claude-sonnet-5-6", "low", True), ("claude-sonnet-5-6", "low", False),
                                   ("claude-sonnet-5-6", "", True), ("", "low", True)):
        code, after, asked, shown, _ = set_role([], held=held, runtime="", effort=effort, interactive=terminal)
        check((code, after or "", asked) == (0, held, []),
              f"--effort {effort!r} without --cli, model {held!r}, terminal {terminal}: {code} {after} {asked} {shown[-3:]}")
    code, after, asked, shown, _ = set_role([], cli="agy", held="gemini-3.7-pro", runtime="agy", compact_at="150K")
    check((code, after, asked) == (0, "gemini-3.7-pro", []), f"--compact-at: {code} {after} {asked} {shown[-3:]}")


# -- the real prompt on a terminal -------------------------------------------------------------------------------------
CHILD = r'''
import builtins, json, sys
sys.path[:0] = [sys.argv[1], sys.argv[1] + "/tests"]
import model_menu_test as t
from scripts import team_launcher
cli = sys.argv[2]
screens = []
def show(line):
    screens.append(line)
    print(line, flush=True)
def ask(prompt):
    screens.append(prompt)
    screens.append(None)
    if " effort [" in prompt:  # the effort question is as it was; which rows have one differs
        return ""
    return builtins.input(prompt)
results = []
with t.OpenRouter(t.openrouter(extra=40)):
    for _ in range(3):
        chosen = team_launcher._prompt_role_runtime_plan(
            "main", default_cli=cli, runner=t.Lists(), input_func=ask, print_func=show)
        results.append([chosen.cli, chosen.model])
tallest, lines = 0, 0
for line in screens:
    if line is None:
        tallest, lines = max(tallest, lines), 0
    else:
        lines += max(1, -(-len(line) // 80))
widest, inside = 0, False
for line in screens:
    if line is None:
        inside = False
    elif line == "main model:" or inside:  # the model screens
        inside, widest = True, max(widest, len(line))
print("RESULT " + json.dumps({"models": results, "tallest": tallest, "widest": widest}), flush=True)
'''


def on_a_terminal(cli: str, typed: str, *, lines: int = 24, cols: int = 80) -> tuple[dict, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("TICKET_BOARD_", "DIRECTORCTL", "TMUX"))}
    env["LINES"] = str(lines)
    env["COLUMNS"] = str(cols)
    master, slave = pty.openpty()
    proc = subprocess.Popen([sys.executable, "-B", "-c", CHILD, str(ROOT), cli], stdin=slave, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, env=env, cwd=str(ROOT))
    os.close(slave)
    os.write(master, typed.encode())
    chunks, deadline = [], time.monotonic() + 120
    while proc.poll() is None and time.monotonic() < deadline:
        ready, _w, _x = select.select([proc.stdout, master], [], [], 0.5)
        if proc.stdout in ready:
            chunks.append(os.read(proc.stdout.fileno(), 65536).decode("utf-8", "replace"))
        if master in ready:
            try:
                os.read(master, 65536)  # the terminal's echo, drained
            except OSError:
                pass
    if proc.poll() is None:
        proc.kill()
    chunks.append(proc.stdout.read().decode("utf-8", "replace"))
    os.close(master)
    out = "".join(chunks)
    return next((json.loads(line.split("RESULT ", 1)[1]) for line in out.splitlines() if "RESULT " in line), {}), out


def test_each_cli_on_a_real_terminal() -> None:
    for cli in ("claude", "codex", "agy", "hermes"):
        enter = EXPECTED[cli][0]
        # Three roles' questions: Enter, the third row, and a typed unlisted non-native name (Enter takes Hermes).
        got, out = on_a_terminal(cli, "\n3\nc\nmy-model\n\n")
        models = got.get("models", [None, None, None])
        check(models[0] == [cli, enter] and models[2] == ["hermes", "my-model"] and models[1] not in (models[0], models[2]),
              f"{cli}: Enter, a number and a typed name through the real input: {got} {out[-1500:]}")
        check(got["widest"] <= 79 and got["tallest"] <= 24,
              f"{cli}: the question fits 80 by 24: {got['widest']} columns, {got['tallest']} lines\n{out[-3000:]}")


def test_unlisted_prior_current_model_is_kept_and_accepted() -> None:
    """A role whose current model is no longer in RECORDED_MODELS (Opus 5.5, gpt-5.6-sol) keeps it on Enter or k,
    and neither retired-model validation nor model_policy refuses it."""
    from scripts.ticket_board import model_policy, runtime_catalog
    for runtime, model in (("claude", "claude-opus-5-5"), ("codex", "gpt-5.6-sol")):
        check(model not in {c.value for c in runtime_catalog.RECORDED_MODELS[runtime]},
              f"{model} should no longer be in RECORDED_MODELS[{runtime!r}]")
        check(not runtime_catalog.retired_model_refusal(runtime, model),
              f"{model} must not be refused as retired")
        check(not model_menu.refusal(runtime, model),
              f"{model} must not be refused by model_menu.refusal")
        check(not model_policy.refusal(model_policy.Policy(commercial=True, declared=True), runtime, model),
              f"{model} must not be refused by commercial model_policy")
        code, after, _asked, shown, restarts = set_role(["k"], held=model, cli=runtime, runtime=None)
        check((code, after) == (0, model) and (runtime != "claude" or restarts == 0),
              f"{runtime}/{model} answer='k': got {(code, after, restarts)} {shown[-4:]}")
    # On codex (no recommended model for audit), Enter also keeps an unlisted current model.
    code, after, _asked, shown, restarts = set_role([""], held="gpt-5.6-sol", cli="codex", runtime=None)
    check((code, after) == (0, "gpt-5.6-sol"),
          f"codex/gpt-5.6-sol answer='': got {(code, after, restarts)} {shown[-4:]}")
    # On claude (which recommends claude-opus-5-6), Enter moves to the recommended model while 'k' keeps Opus 5.5.
    code, after, _asked, shown, restarts = set_role(["", ""], held="claude-opus-5-5", cli="claude", runtime=None)
    check((code, after, restarts) == (0, "claude-opus-5-6", 1),
          f"claude/claude-opus-5-5 answer='': got {(code, after, restarts)} {shown[-4:]}")


def test_cli_flag_still_selects_claude_sdk_and_claude_glm() -> None:
    """`--cli claude-sdk` and `--cli claude-glm` still assign a role to monthly API credits or GLM."""
    from scripts.ticket_board import model_policy
    code, after, _asked, shown, restarts = set_role(["", ""], cli="codex", runtime="claude-sdk", held="gpt-6.1-sol")
    check((code, after, restarts) == (0, "claude-opus-5-6", 1),
          f"--cli claude-sdk: got {(code, after, restarts)} {shown[-4:]}")
    real_read = model_policy.read_policy
    try:
        model_policy.read_policy = lambda project: model_policy.Policy(commercial=False, declared=True, project=project)
        code, after, _asked, shown, restarts = set_role(["", ""], cli="codex", runtime="claude-glm", held="gpt-6.1-sol")
        check((code, after, restarts) == (0, "glm-5.4", 1),
              f"--cli claude-glm: got {(code, after, restarts)} {shown[-4:]}")
    finally:
        model_policy.read_policy = real_read


def test_commercial_project_qwen_row_follows_host_and_training_rules() -> None:
    """On a commercial project, Qwen4 Max on Hermes is judged by host & training policy (not maker)."""
    from scripts.ticket_board import model_policy, training_policy

    commercial = model_policy.Policy(commercial=True, declared=True, project="acme")
    # Pre-account / allowed-host commercial policy: Qwen4 Max stays (host-based rule, not maker-based);
    # Hermes's own default is omitted because an unnamed model cannot be checked.
    with model_menu.project_policy(commercial):
        shown: list[str] = []
        answers = iter(["more", ""])
        model_rows.ask("main", runtimes=("claude", "codex", "agy", "hermes"), default_runtime="claude",
                       runner=Lists(), input_func=lambda _p: next(answers), print_func=shown.append)
        text = "\n".join(shown)
        check("Qwen4 Max" in text, f"commercial pre-account menu keeps Qwen4 Max (not maker-banned): {text}")
        check(model_rows.HERMES_OWN not in text, f"commercial menu omits Hermes's unnamed default: {text}")

    # With a Chinese host (Alibaba Cloud) or unrestricted OpenRouter, Qwen4 Max is refused by Rule 1.
    alibaba = training_policy.Account(training_policy.Service("alibaba", "Alibaba"), host="alibabacloud.com")
    openrouter = training_policy.Account(training_policy.Service("openrouter", "OpenRouter"), host="openrouter.ai")
    groq_or = training_policy.Account(training_policy.Service("openrouter", "OpenRouter"),
                                      host="openrouter.ai", only_hosts=("groq",))
    check(bool(model_policy.refusal(commercial, "hermes", "qwen/qwen4-max", accounts=lambda: (alibaba,))),
          "Alibaba Cloud host must be refused on a commercial project")
    check(bool(model_policy.refusal(commercial, "hermes", "qwen/qwen4-max", accounts=lambda: (openrouter,))),
          "unrestricted OpenRouter must be refused on a commercial project")
    check(not model_policy.RULES[0].why(commercial, model_policy.Choice("hermes", "qwen/qwen4-max",
                                                                        accounts=lambda: (groq_or,))),
          "OpenRouter restricted to an allowed non-Chinese host passes Rule 1 for Qwen4 Max")


def test_account_listed_models_override_recorded_in_unified_menu() -> None:
    """When agy models or Codex's cache lists different models than RECORDED_MODELS, the unified menu shows them."""
    class CustomAccount(Lists):
        def answer(self, argv: list[str]) -> str | None:
            if argv[-2:] == ["agy", "models"]:
                return "gemini-4-custom-low  Gemini Custom (Low)\ngemini-4-custom-high  Gemini Custom (High)\ngemini-custom-plain  Gemini Plain\n"
            if "models_cache.json" in argv[-1]:
                return json.dumps({"models": [
                    {"slug": "gpt-6.9-preview", "display_name": "GPT-6.9-Preview", "visibility": "list"}]})
            return super().answer(argv)

    shown: list[str] = []
    model_rows.ask("main", runtimes=("claude", "codex", "agy", "hermes"), default_runtime="claude",
                   runner=CustomAccount(), input_func=lambda _p: "", print_func=shown.append)
    text = "\n".join(shown)
    check("GPT-6.9-Preview" in text and "GPT-6.1-Sol" not in text,
          f"Codex account cache overrides recorded list: {text}")
    check("gemini-4-custom" in text and "gemini-custom-plain" in text and "Gemini Neon" not in text,
          f"agy account list overrides recorded list and collapses levels: {text}")


def test_audit_regressions_kept_and_typed_defaults() -> None:
    """Audit findings 1-4: Enter keeps claude-sdk and existing Codex models; agy recommended level can change effort
    from the list (and keep names its level); unlisted non-native typed names default to Hermes."""
    rts = ("claude", "claude-sdk", "codex", "agy", "hermes")
    # 1. claude-sdk role + Enter stays on claude-sdk with its model (including when no model is named).
    for model in ("claude-opus-5-6", "claude-sonnet-5-6", ""):
        got = model_rows.ask("audit", runtimes=rts, default_runtime="claude-sdk", current=("claude-sdk", model),
                             runner=None, input_func=lambda _p: "", print_func=lambda _l: None)
        check(got == ("claude-sdk", model), f"claude-sdk/{model!r} + Enter must keep it: {got}")
    # 2. agy role on gemini-4-neon-medium: choosing Gemini Neon row asks effort -> high; keep line names Medium.
    shown: list[str] = []
    ans = iter(["Gemini Neon", "high"])
    got = model_rows.ask("audit", runtimes=rts, default_runtime="agy", current=("agy", "gemini-4-neon-medium"),
                         runner=None, input_func=lambda _p: next(ans), print_func=shown.append)
    check(got == ("agy", "gemini-4-neon-high"), f"agy Neon Medium -> Gemini Neon -> high: {got}")
    check(any("Keep the current one (Gemini Neon (Medium))" in line for line in shown),
          f"keep line must name the level: {shown}")
    # 3. Codex role with list containing gpt-6.1-sol: Enter keeps existing model; new role defaults to gpt-6.1-sol
    # even when the account's own Codex cache lists another model (gpt-6.3-astra) first.
    for held in ("gpt-5.6-sol", "gpt-6-luna"):
        got = model_rows.ask("audit", runtimes=rts, default_runtime="codex", current=("codex", held),
                             runner=None, input_func=lambda _p: "", print_func=lambda _l: None)
        check(got == ("codex", held), f"codex/{held} + Enter must keep it: {got}")
    class AstraFirstCodex(Lists):
        def answer(self, argv: list[str]) -> str | None:
            if "models_cache.json" in argv[-1]:
                return json.dumps({"models": [
                    {"slug": "gpt-6.3-astra", "display_name": "GPT-6.3-Astra", "visibility": "list"},
                    {"slug": "gpt-6.1-sol", "display_name": "GPT-6.1-Sol", "visibility": "list"}]})
            return super().answer(argv)
    got_new = model_rows.ask("main", runtimes=rts, default_runtime="codex", current=None,
                             runner=AstraFirstCodex(), input_func=lambda _p: "", print_func=lambda _l: None)
    check(got_new == ("codex", "gpt-6.1-sol"), f"new codex role + Enter promotes gpt-6.1-sol over first: {got_new}")
    # 4. Typed unlisted non-native name defaults to Hermes even when role default is Claude.
    ans = iter(["c", "z-ai/glm-5.3:free", ""])
    got = model_rows.ask("director", runtimes=("claude", "codex", "agy", "hermes"), default_runtime="claude",
                         runner=None, input_func=lambda _p: next(ans), print_func=lambda _l: None)
    check(got == ("hermes", "z-ai/glm-5.3:free"), f"unlisted z-ai/glm-5.3:free + Enter defaults to hermes: {got}")


def main() -> int:
    tests = [value for name, value in sorted(globals().items()) if name.startswith("test_") and callable(value)]
    for test in tests:
        test()
    print(f"model_menu_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
