#!/usr/bin/env python3
"""SYRD-1096: a role's model is chosen from one numbered list of every model its CLI offers.

The User's example was Hermes's `hermes model` screen: the provider's models, numbered, then entering a name and
keeping the current one, the default named in the prompt, and no prices. Every model question of `switchyard new` and
`set-role-runtime` now shows that screen, read where it costs no model call: `agy models`, Claude Code's and Codex's
own cached lists, `copilot help config` and, for Hermes, OpenRouter's public list, free variants included.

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
from typing import Callable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(ROOT / "tests"))

from scripts import model_menu, role_runtime, team_launcher  # noqa: E402
from scripts.ticket_board import model_policy, terminal_select  # noqa: E402
from role_model_repair_test import OWNER, _agreeing_board, _idle_state, _model_in, _ready, _repair, _write_tenant  # noqa: E402
from role_runtime_test import FakeBoard, RuntimeRunner  # noqa: E402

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
         role: str = "main") -> tuple[object, list[str], list[str]]:
    """One role's questions, the runtime taken by Enter, then `answers`; every later question takes Enter."""
    queue, asked, shown = ["", *answers], [], []

    def ask(prompt: str) -> str:
        asked.append(prompt)
        return queue.pop(0) if queue else ""

    with OpenRouter(openrouter() if router == "" else router):
        try:
            chosen = team_launcher._prompt_role_runtime_plan(
                role, default_cli=cli, runner=runner or Lists(), owner_args=(), input_func=ask, print_func=shown.append)
        except terminal_select.Cancelled as exc:
            check(False, f"{cli}: the question gave up after {answers}: {type(exc).__name__} {asked}")
    return chosen, asked, shown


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
    "claude-sdk": ("claude-fable-5-2", "claude-opus-5-6", "listed by Claude Code's model list in this account"),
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
        chosen, asked, _shown = plan(cli, "b", "")
        check(sum(prompt.startswith("main runtime [") for prompt in asked) == 2 and chosen.model == enter,
              f"{cli}: going back asks the runtime again, then the model: {asked}")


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
                             ("claude-sdk", "Claude Code's model list in this account could not be read", "claude-opus-5-5"),
                             ("codex", "Codex's model list in this account could not be read", "gpt-5.6-sol"),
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
        if prompt.startswith("director runtime"):
            return "hermes"  # its list is read before any account exists
        return "cancel" if prompt.startswith("director model") else ""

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


def test_without_a_terminal_nothing_is_read_from_it_and_the_default_stands() -> None:
    def never(_prompt: str) -> str:
        raise AssertionError("FAILED CHECK: a non-interactive run asked")

    for cli in ("claude", "codex", "agy", "copilot"):
        chosen = team_launcher._prompt_role_runtime_plan(
            "main", default_cli=cli, runner=Lists(), interactive=False, input_func=never, print_func=lambda _l: None)
        check(chosen.model == EXPECTED[cli][0], f"{cli}: {chosen}")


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
        try:
            board = _agreeing_board() if cli == "agy" else FakeBoard()
            code = _repair(config_path, board=board, runner=runner, interactive=True, input_func=ask,
                           print_func=shown.append, **kwargs)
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
    code, after, asked, _shown, _ = set_role(["", "b", "", "k"], runtime="")
    check([prompt.split(" [")[0] for prompt in asked] == ["audit runtime", "audit model", "audit runtime", "audit model"]
          and (code, after) == (0, "claude-sonnet-5-6"),
          f"without --cli, going back asks the runtime again: {asked} {after}")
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
    _code, _after, asked, shown, _ = set_role([], prepare=journal_left(undone=False))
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
    many = json.dumps({"data": [{"id": f"maker{n:02d}/model-9", "supported_parameters": ["tools"]} for n in range(30)]})
    _chosen, _asked, shown = plan("hermes", router=many)
    start = shown.index("main model:")
    end = next(i for i, line in enumerate(shown) if i > start and line.startswith("  (number, part of a name"))
    check(end - start + 2 <= 24 and "  (1-6 of 30: 'more' for the next page)" in shown,
          f"{end - start + 2} lines with the prompt: {shown[start:end + 1]}")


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
    _chosen, _asked, shown = plan("claude-sdk", runner=Lists(unreadable=True))
    row = next(line for line in shown if line.startswith("  1) Opus 5.5"))
    check(len(row) <= 79 and row.endswith("...  [recommended, default]"),
          f"a long description is shortened and the marks stay: {len(row)} {row!r}")


def test_router_and_researcher_go_back_to_their_runtime_question() -> None:
    from scripts import research_onboarding, router_onboarding

    for name, ask_runtime in (("router", router_onboarding.prompt_router_runtime),
                              ("researcher", research_onboarding.prompt_researcher_runtime)):
        asked: list[str] = []
        queue = ["", "b", "", "k"]

        def ask(prompt: str) -> str:
            asked.append(prompt)
            return queue.pop(0) if queue else ""

        try:
            chosen = ask_runtime(runner=Lists(), owner_args=(), unverified_because="", input_func=ask,
                                 print_func=lambda _line: None)
        except SystemExit as exc:
            check(False, f"{name}: going back ended the run: {exc}")
        check([prompt.split(" [")[0] for prompt in asked[:4]]
              == [f"{name} runtime", f"{name} model", f"{name} runtime", f"{name} model"] and chosen.model == "",
              f"{name}: {asked} {chosen}")


def test_set_role_runtime_with_flags_asks_nothing() -> None:
    for extra, expected in (({"model": "claude-haiku-5-5"}, "claude-haiku-5-5"), ({"effort": "low"}, "claude-sonnet-5-6")):
        code, after, asked, _shown, _ = set_role([], **extra)
        check((code, after, asked) == (0, expected, []), f"{extra}: {code} {after} {asked}")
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
    return builtins.input(prompt)
results = []
with t.OpenRouter(t.openrouter(extra=40)):
    for _ in range(3):
        results.append(team_launcher._prompt_role_runtime_plan(
            "main", default_cli=cli, runner=t.Lists(), input_func=ask, print_func=show).model)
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
    elif line == "main model:" or inside:  # the model screens; the runtime and effort questions are as they were
        inside, widest = True, max(widest, len(line))
print("RESULT " + json.dumps({"models": results, "tallest": tallest, "widest": widest}), flush=True)
'''


def on_a_terminal(cli: str, typed: str) -> tuple[dict, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("TICKET_BOARD_", "DIRECTORCTL", "TMUX"))}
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
    for cli, (enter, second, _source) in EXPECTED.items():
        takes_effort = team_launcher.runtime_catalog.runtime_takes_effort(cli)
        after = "\n" if takes_effort else ""
        # Three roles' questions: runtime by Enter, then Enter, 2, and a typed name at the model.
        typed = f"\n\n{after}\n2\n{after}\nc\nmy-model\n{after}"
        got, out = on_a_terminal(cli, typed)
        check(got.get("models", [None])[0] == enter and got["models"][2] == "my-model" and got["models"][1] not in (enter, "my-model"),
              f"{cli}: Enter, a number and a typed name through the real input: {got} {out[-1200:]}")
        check(got["widest"] <= 79 and got["tallest"] <= 24,
              f"{cli}: the question fits 80 by 24: {got['widest']} columns, {got['tallest']} lines\n{out[-2500:]}")


def main() -> int:
    tests = [value for name, value in sorted(globals().items()) if name.startswith("test_") and callable(value)]
    for test in tests:
        test()
    print(f"model_menu_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
