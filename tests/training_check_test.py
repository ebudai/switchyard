#!/usr/bin/env python3
"""SYRD-1097: a commercial project uses no provider, plan or model that trains on its data.

Each answer the rule can get -- known to train, a free offer, ruled out by the terms, confirmed by the User, not
confirmed, not known -- for a role's start, a role change and a fallback's switch; whose account a CLI is signed in to,
read without its name; the question to the User and where the answer is kept; and that every OpenRouter request of a
commercial project's Hermes excludes providers that collect data. commercial_project_test has the listener's fallbacks.

No CLI is signed in here, and nothing reaches the network. Where Hermes is installed, its own agent, subagent, helper
and summary code runs with a recorder in place of the network.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

import commercial_project_test as fixture  # noqa: E402
import role_runtime_test as runtime_fixture  # noqa: E402
from commercial_project_test import Records, _role, raised  # noqa: E402
from scripts import (  # noqa: E402
    hermes_data_policy, model_menu, project_commercial, provider_fallback_switch, role_command, role_runtime, team_launcher,
    training_accounts,
)
from scripts.ticket_board import model_policy, training_policy as tp  # noqa: E402
from scripts.ticket_board.prompt_schema import Choice as Listed  # noqa: E402
from scripts.ticket_board.rollout_journal import Operator  # noqa: E402

CHECKS = 0
READ = tp.accounts  # the real one; most cases put known accounts in its place
MAIL = "someone.private@example.com"
KEY = "sk-or-v1-0123456789abcdef"
UNASKED = tp.Account(tp.CLAUDE, fingerprint="a" * 32)
UNKNOWN = tp.Account(tp.AGY, problem="it does not say which account it is signed in to; run `agy usage` once")
TERMS = tp.Account(tp.CLAUDE_API, training=False)
TRAINS = tp.Account(tp.COPILOT, training=True)


def check(cond: object, label: object) -> None:
    global CHECKS
    if not cond:
        raise AssertionError(f"FAILED CHECK: {label}")
    CHECKS += 1


@contextlib.contextmanager
def signed_in(*accounts: tp.Account, **by_runtime: tp.Account):
    """Every runtime is on `accounts`, except those named."""
    with mock.patch.object(tp, "accounts", lambda runtime, **_k: (by_runtime[runtime],) if runtime in by_runtime else accounts):
        yield


def answered(account: tp.Account, *, by: str = "eric", at: str = "2026-12-24T15:00:00Z") -> dict[str, str]:
    return {"service": account.service.name, "account": account.fingerprint, "by": by, "at": at}


def commercial(records: Records, slug: str, *answers: dict[str, str], asked: bool = True, **extra: Any) -> Path:
    path = records.write(slug, True, **extra)
    document = json.loads(path.read_text())
    if asked:
        document["commercial"]["accounts"] = list(answers)
    path.write_text(json.dumps(document))
    return path


def test_whose_account_each_cli_is_on(tmp: Path) -> None:
    home = tmp / "home"
    (home / ".codex").mkdir(parents=True)

    def one(runtime: str, **kwargs: Any) -> tp.Account:
        found = READ(runtime, home=home, **kwargs)
        check(len(found) == 1, f"{runtime}: {found}")
        return found[0]

    for runtime, part in (("claude", "sign in"), ("codex", "not signed in"), ("agy", "agy usage"), ("copilot", "sign in once")):
        found = one(runtime)
        check(found.training is None and not found.fingerprint and part in found.problem, f"{runtime}, signed out: {found}")

    def claude(kind: str, account: str = "u-1", where: Path = home) -> tp.Account:
        (where / ".claude.json").write_text(json.dumps({"oauthAccount": {
            "accountUuid": account, "organizationUuid": "o-1", "organizationType": kind, "emailAddress": MAIL}}))
        return one("claude", env={} if where == home else {"CLAUDE_CONFIG_DIR": str(where)})

    first = claude("claude_max")
    check(first.training is None and first.fingerprint and not first.problem, f"a personal plan: only the User knows: {first}")
    check(claude("claude_max", "u-2").fingerprint != first.fingerprint, "another account is another fingerprint")
    check(claude("claude_max").fingerprint == first.fingerprint, "the same one is the same")
    for kind in ("claude_team", "claude_enterprise"):
        check(claude(kind).training is False, f"{kind}: ruled out by its terms")
    (tmp / "other").mkdir()
    check(claude("claude_max", "u-3", tmp / "other").fingerprint not in {"", first.fingerprint}, "a role's own directory")
    check(one("claude-sdk").training is False, "an API key is ruled out by its terms")
    check(one("claude-glm").training is None and "declares no endpoint" in one("claude-glm").problem,
          "claude-glm with no endpoint: unknown")
    glm_zai = one("claude-glm", env={"SWITCHYARD_GLM_ENDPOINT": "https://api.z.ai/api/anthropic"})
    check(glm_zai.training is None and "do not say" in glm_zai.problem and glm_zai.host == "api.z.ai",
          f"z.ai's plan: not stated: {glm_zai}")
    glm_ollama = one("claude-glm", env={"SWITCHYARD_GLM_ENDPOINT": "https://ollama.com"})
    check(glm_ollama.service == tp.OLLAMA and glm_ollama.training is False and glm_ollama.host == "ollama.com",
          f"ollama.com: ruled out by its terms: {glm_ollama}")
    glm_custom = one("claude-glm", env={"SWITCHYARD_GLM_ENDPOINT": "https://glm.example.com/v1"})
    check(glm_custom.training is None and "nothing is known" in glm_custom.problem and glm_custom.host == "glm.example.com",
          f"custom endpoint: unknown terms: {glm_custom}")

    logs = home / ".gemini" / "antigravity-cli" / "log"
    logs.mkdir(parents=True)
    (logs / "cli-20261201.log").write_text("applyAuthResult: email=old@example.com, tier=x\n")
    old = one("agy")
    (logs / "cli-20261224.log").write_text(f"applyAuthResult: email=old@example.com\napplyAuthResult: email={MAIL}, tier=x\n")
    new = one("agy")
    check(old.fingerprint and new.fingerprint and old.fingerprint != new.fingerprint, "agy: the last sign-in counts")
    (home / ".copilot").mkdir()
    (home / ".copilot" / "config.json").write_text(
        '// a comment line\n{"lastLoggedInUser": {"host": "https://github.com", "login": "someone"}, "authTokens": {"x": "gho_secret"}}')
    check(one("copilot").fingerprint and not one("copilot").problem, "copilot: its login, behind its comment lines")

    # Codex is asked itself, over its app server.
    program, calls = tmp / "cli/codex", tmp / "codex-calls"
    program.parent.mkdir()
    program.write_text(f"""#!{sys.executable}
import json, os, sys
open({str(calls)!r}, "a").write(sys.argv[1] + os.environ["CODEX_HOME"] + "\\n")
for line in sys.stdin:
    message = json.loads(line)
    if message.get("id") == 1:
        print(json.dumps({{"id": 1, "result": {{}}}}), flush=True)
    if message.get("id") == 2:
        print(json.dumps({{"method": "something/else"}}), flush=True)
        print(open({str(tmp / 'codex-answer')!r}).read(), flush=True)
""")
    program.chmod(0o755)

    def codex(account: dict[str, Any], workspace: str = "w-1") -> tp.Account:
        (tmp / "codex-answer").write_text(json.dumps(
            {"id": 2, "result": {"account": account, "workspaceRouting": {"chatgptAccountId": workspace}}}))
        (home / ".codex" / "auth.json").write_text(json.dumps({"tokens": "secret", "n": os.urandom(4).hex()}))
        return one("codex", path=str(program.parent))

    plus = codex({"type": "chatgpt", "email": MAIL, "planType": "plus"})
    check(plus.training is None and plus.fingerprint, f"a personal ChatGPT plan: only the User knows: {plus}")
    asked = len(calls.read_text().splitlines())
    check(one("codex", path=str(program.parent)) == plus and len(calls.read_text().splitlines()) == asked,
          "not asked again while its sign-in file is the same")
    check(calls.read_text().splitlines()[0] == f"app-server{home / '.codex'}", "asked about this home")
    check(codex({"type": "chatgpt", "email": MAIL, "planType": "plus"}, "w-2").fingerprint != plus.fingerprint, "a workspace")
    check(codex({"type": "chatgpt", "email": MAIL, "planType": "business"}).training is False, "a company's plan")
    check(codex({"type": "apiKey"}).service == tp.CODEX_API and codex({"type": "apiKey"}).training is False, "an API key")
    # No answer is not taken for one, and is not asked for on every pass of the listener.
    program.write_text(f"#!/bin/sh\necho dead >> {calls}\nexit 1\n")
    (home / ".codex" / "auth.json").write_text("changed again")
    before = len(calls.read_text().splitlines())
    check("did not answer" in one("codex", path=str(program.parent)).problem, "a Codex that does not answer")
    one("codex", path=str(program.parent))
    check(len(calls.read_text().splitlines()) == before + 1, "is not asked again at once")
    with mock.patch.object(tp, "CODEX_RETRY_SECONDS", -1.0):
        one("codex", path=str(program.parent))
    check(len(calls.read_text().splitlines()) == before + 2, "but later")

    # Hermes: every provider its configuration names, the helpers' and fallbacks' included.
    hermes_home = tmp / "hermes-home"
    hermes_home.mkdir()

    def hermes(config: str, dotenv: str = "", args: tuple[str, ...] = (), **env: str) -> tuple[tp.Account, ...]:
        (hermes_home / "config.yaml").write_text(config)
        (hermes_home / ".env").write_text(dotenv)
        return READ("hermes", home=home, hermes_home=hermes_home, args=args, env=env)

    found = hermes("model:\n  provider: openrouter\n", f"export OPENROUTER_API_KEY='{KEY}'\n")
    check([a.service for a in found] == [tp.OPENROUTER] and found[0].fingerprint, f"OpenRouter by its key: {found}")
    check(hermes("model:\n  provider: openrouter\n", "OPENROUTER_API_KEY=another\n")[0].fingerprint != found[0].fingerprint,
          "another key is another account")
    check(hermes("model:\n  provider: openrouter\n", "", OPENROUTER_API_KEY=KEY) == found, "the role's own environment")
    many = hermes("model:\n  provider: openrouter\nfallback_providers:\n  - provider: nous\ndelegation:\n  provider: gemini\n"
                  "auxiliary:\n  vision:\n    provider: auto\n  compression:\n    provider: mistral\n", f"OPENROUTER_API_KEY={KEY}\n")
    check([a.service.name for a in many] == ["OpenRouter", "Hermes's provider gemini", "Nous Portal", "Hermes's provider mistral"],
          f"{[a.service.name for a in many]}")
    check(all(a.problem for a in many[1:]), "one with no key of its own is not known")
    check([a.service for a in hermes("model:\n  provider: openrouter\n", "", ("--provider", "nous"))] == [tp.NOUS], "an argument")
    check("names no provider" in hermes("model:\n  provider: auto\n")[0].problem, "auto takes whatever it finds")
    # Explicit base_url overrides provider defaults, and distinct fallback URLs under one provider name are kept.
    ol_default = hermes("model:\n  provider: ollama-cloud\n")
    check(len(ol_default) == 1 and ol_default[0].service == tp.OLLAMA and ol_default[0].training is False
          and ol_default[0].host == "ollama.com", f"ollama-cloud default: {ol_default}")
    ol_same = hermes("model:\n  provider: ollama-cloud\n  base_url: https://ollama.com/v1\n")
    check(len(ol_same) == 1 and ol_same[0].service == tp.OLLAMA and ol_same[0].training is False
          and ol_same[0].host == "ollama.com", f"ollama-cloud explicit ollama.com: {ol_same}")
    ol_zai = hermes("model:\n  provider: ollama-cloud\n  base_url: https://api.z.ai/v1\n")
    check(len(ol_zai) == 1 and ol_zai[0].service == tp.GLM and ol_zai[0].training is None
          and ol_zai[0].host == "api.z.ai" and ol_zai[0].problem, f"ollama-cloud pointed at z.ai: {ol_zai}")
    ol_unknown = hermes("model:\n  provider: ollama-cloud\n  base_url: https://unknown.example/v1\n")
    check(len(ol_unknown) == 1 and ol_unknown[0].service != tp.OLLAMA and ol_unknown[0].training is None
          and ol_unknown[0].host == "unknown.example" and ol_unknown[0].problem, f"ollama-cloud unknown url: {ol_unknown}")
    or_zai = hermes("model:\n  provider: openrouter\n  base_url: https://api.z.ai/v1\n", f"OPENROUTER_API_KEY={KEY}\n")
    check(len(or_zai) == 1 and or_zai[0].service == tp.GLM and or_zai[0].training is None
          and or_zai[0].host == "api.z.ai", f"openrouter pointed at z.ai: {or_zai}")
    or_unknown = hermes("model:\n  provider: openrouter\n  base_url: https://unknown.example/v1\n", f"OPENROUTER_API_KEY={KEY}\n")
    check(len(or_unknown) == 1 and or_unknown[0].service != tp.OPENROUTER and or_unknown[0].training is None
          and or_unknown[0].host == "unknown.example" and or_unknown[0].problem, f"openrouter unknown url: {or_unknown}")
    dup_fallbacks = hermes(
        "model:\n  provider: ollama-cloud\n  base_url: https://ollama.com/v1\n"
        "fallback_providers:\n"
        "  - provider: ollama-cloud\n    base_url: https://api.z.ai/v1\n"
        "  - provider: auto\n    base_url: https://unknown.example/v1\n"
    )
    check([a.host for a in dup_fallbacks] == ["ollama.com", "api.z.ai", "unknown.example"],
          f"distinct fallback URLs preserved: {dup_fallbacks}")
    check("nothing is known" in READ("newcli", home=home)[0].problem, "a runtime nobody wrote down")

    said = repr([first, old, new, plus, found, one("copilot")]) + "".join(
        training_accounts.described([first, new, plus, *found, one("copilot")], set()))
    for secret in (MAIL, "old@example.com", KEY, "someone", "u-1", "w-1", "gho_secret"):
        check(secret not in said, f"never the account's name or key: {secret}")

    locked = tmp / "locked"
    (locked / ".codex").mkdir(parents=True)
    (locked / ".hermes").mkdir()
    (locked / ".gemini" / "antigravity-cli" / "log").mkdir(parents=True)
    (locked / ".copilot").mkdir()
    locked.chmod(0)
    try:
        for runtime in ("claude", "codex", "agy", "copilot", "hermes"):
            check("cannot be read from this one" in READ(runtime, home=locked)[0].problem, f"{runtime}: somebody else's files")
    finally:
        locked.chmod(0o700)


def test_each_answer_at_a_start(records: Records, tmp: Path) -> None:
    def start(cli: str = "claude", model: str = "claude-opus-5-6", **changes: Any) -> str:
        role = _role(tmp, cli=[cli], model=model, live_commands=[cli], model_arg="--model", **changes)
        return raised(lambda: role_command.cli_command_for_role(role, session_dir=tmp / "sessions"))

    commercial(records, "demo")
    with signed_in(TRAINS):
        said = start()
        for part in ("main is not started", "GitHub Copilot uses this account's data for training", "Turn it off: "
                     "https://github.com/settings/copilot/features", "demo is commercial: yes", tp.RULE):
            check(part in said, f"known to train ({part!r}): {said}")
    with signed_in(TERMS):
        check(start() == "", "ruled out by the terms")
        said = start("hermes", "nvidia/nemotron-4-super:free")
        for part in ("nvidia/nemotron-4-super:free is a free offer", "Use the paid model, nvidia/nemotron-4-super", tp.RULE):
            check(part in said, f"a free offer ({part!r}): {said}")
        check(start("hermes", "nvidia/nemotron-4-super") == "", "the same model, paid for")
    with signed_in(UNASKED):
        said = start()
        for part in ("Claude Code on a Claude plan: no program can read", "nobody has said it is off",
                     "https://claude.ai/settings/data-privacy-controls", "pkexec switchyard set-commercial demo --confirm-accounts"):
            check(part in said, f"nobody asked ({part!r}): {said}")
        check(UNASKED.fingerprint not in said, "not even its fingerprint")
        commercial(records, "demo", answered(UNASKED))
        check(start() == "", "confirmed")
        commercial(records, "demo", {**answered(UNASKED), "by": ""})
        check("nobody has said" in start(), "an answer that names nobody is none")
        commercial(records, "demo", answered(tp.Account(tp.CODEX, fingerprint=UNASKED.fingerprint)))
        check("nobody has said" in start(), "nor one about another service")
        commercial(records, "demo")
        other = commercial(records, "other", answered(UNASKED))
        check(start() == "", "asked once per account, not per project")
        other.chmod(0o666)
        check("nobody has said" in start(), "and only a record that is root's alone")
        other.unlink()
    commercial(records, "demo", answered(UNASKED))
    with signed_in(tp.Account(tp.CLAUDE, fingerprint="b" * 32)):
        check("nobody has said" in start(), "another account is asked about again")
    with signed_in(UNKNOWN):
        said = start()
        check("agy usage" in said and "Until then nobody can say" in said, f"an account that cannot be told: {said}")
    with signed_in(TERMS, UNASKED), mock.patch.object(tp, "confirmations", lambda _d: set()):
        check("nobody has said" in start(), "each of the accounts it uses counts")

    # Nothing already running stops: a record older than the question, no record, and a project that is not commercial.
    never = mock.Mock(side_effect=AssertionError("its accounts were looked at"))
    with mock.patch.object(tp, "accounts", never):
        commercial(records, "demo", asked=False)
        check(start() == "", "set to yes before anybody was asked: its roles go on starting")
        records.write("demo")
        check(start() == "", "no setting recorded")
        records.write("demo", False)
        check(start() == "" and start("hermes", "nvidia/nemotron-4-super:free") == "", "not commercial: never asked or refused")
        commercial(records, "demo")
        role = _role(tmp, model="Qwen/Qwen3.8-27B", hermes_local=SimpleNamespace(model="Qwen/Qwen3.8-27B"))
        check(model_policy.refusal(model_policy.read_policy("demo"), "hermes", role.model, local=True,
                                   accounts=training_accounts.of_role(None, role, session_dir=tmp)) == "", "a local model")


def test_a_change_of_role_and_a_switch(records: Records, tmp: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="syrd1097-role.") as raw:
        config_path = runtime_fixture._write_config(Path(raw))
        config = team_launcher.load_project_config("porter", config_path)

        def preflight(runtime: str, model: str = "") -> str:
            board = runtime_fixture.FakeBoard()
            checks, _document = role_runtime.preflight(
                config, config_path=config_path, role_name="audit", runtime=runtime, model=model,
                runner=runtime_fixture.RuntimeRunner(), workflow_reader=board.reader, busy_check=lambda *a, **k: False)
            return "; ".join(checks.blockers)

        held = team_launcher._role_cli_name(team_launcher._role_by_name(config, "audit"))
        check(held == "claude", held)
        for asked in (True, False):
            commercial(records, "porter", asked=asked)
            with signed_in(TERMS, codex=tp.Account(tp.CODEX, fingerprint="c" * 32)):
                check("Codex on a ChatGPT plan: no program can read" in preflight("codex", "gpt-5.5"),
                      f"set-role-runtime to an account nobody confirmed (asked: {asked})")
                check("training" not in preflight("claude", "claude-opus-5-6"), "and to one its terms rule out")
        with signed_in(UNASKED):
            commercial(records, "porter", asked=False)
            check("training" not in preflight("claude", "claude-opus-5-6"), "a new model on the account it has is no new account")
            commercial(records, "porter")
            check("nobody has said" in preflight("claude", "claude-opus-5-6"), "once asked about, it needs the answer")
        records.write("porter")
        with signed_in(UNASKED):
            check("training" not in preflight("codex", "gpt-5.5"), "no setting recorded: accounts are only listed")
            check("free offer" in preflight("hermes", "nvidia/nemotron-4-super:free"), "but a free offer is a new choice")

        # A new role, and a Director's rebind, use the project owner's accounts.
        seen: list[tuple[str, str, str]] = []
        with mock.patch.object(tp, "accounts", lambda runtime, **kwargs: seen.append((runtime, kwargs["owner"], kwargs["path"])) or ()):
            training_accounts.of_owner(SimpleNamespace(session_dir=tmp / "h/.local/state/x", run_as_user="somebody-else"), "codex")()
        check(seen == [("codex", "somebody-else", f"{tmp}/h/bin:{tmp}/h/.local/bin:{team_launcher.DEFAULT_PANE_BASE_PATH}")],
              f"another account's is looked at as that account, where its own start looks: {seen}")

    role = _role(tmp, cli=["claude"], model="claude-opus-5-6", env={}, live_commands=["claude"])
    config = SimpleNamespace(project="demo", board_url="http://127.0.0.1:1", run_as_user="nobody-here",
                             role_state_isolation=False, roles=[role], session_dir=tmp / "sessions")
    document = {"roles": [{"name": "main", "active": True, "ephemeral": True, "runtime": "claude", "kind": "implementer",
                           "target": "demo-main:0.0", "fallbacks": [{"runtime": "codex", "model": "gpt-5.5"}]}]}
    facts = {"declared": document["roles"][0], "leases": [], "workflow": document, "registration": {}}
    from scripts import role_restart

    def switch(action: str, runtime: str, model: str) -> dict[str, Any]:
        with mock.patch.object(role_restart, "board_facts", lambda *a, **k: facts), \
                mock.patch.object(role_restart, "_lock", lambda *a: SimpleNamespace(close=lambda: None)), \
                mock.patch.object(team_launcher, "role_process_runner_for", lambda *a, **k: None), \
                mock.patch.object(team_launcher, "pane_pid_for_role", lambda *a, **k: None), \
                mock.patch.object(role_restart, "launch_preflight", lambda *a, **k: ["stopped here"]):
            return provider_fallback_switch.switch_role(
                config, config_path=tmp / "demo.json", role_name="main", action=action, runtime=runtime, model=model,
                pane_state_dir=tmp / "state")

    codex = tp.Account(tp.CODEX, fingerprint="c" * 32)
    with signed_in(UNASKED, codex=codex):
        commercial(records, "demo", answered(UNASKED))
        said = switch("switch", "codex", "gpt-5.5")
        check(said["status"] == "refused" and "Codex on a ChatGPT plan" in said["detail"] and said["pane_killed"] is False
              and said["transient"] is False, f"a fallback's account counts as the main one's does: {said}")
        commercial(records, "demo", answered(UNASKED), answered(codex))
        check(switch("switch", "codex", "gpt-5.5")["detail"] == "stopped here", "confirmed, it switches")
        commercial(records, "demo", asked=False)
        check(switch("apply-model", "claude", "claude-sonnet-5-6")["detail"] == "stopped here",
              "a level on the account the role runs on already is not held up by a question nobody asked")
        check("Codex on" in switch("switch", "codex", "gpt-5.5")["detail"], "another account is a new choice")
        records.write("demo", False)
        check(switch("switch", "codex", "gpt-5.5")["detail"] == "stopped here", "not commercial")


def test_the_user_is_asked(records: Records, tmp: Path) -> None:
    eric = Operator(name="eric", uid=1, source="pkexec")
    with tempfile.TemporaryDirectory(prefix="syrd1097-ask.") as raw:
        config_path = runtime_fixture._write_config(Path(raw))
        journal = tmp / "journal"

        def run(value: bool | None, *answers: str, terminal: bool = True, operator: Operator = eric) -> tuple[int, str, list[str]]:
            said, prompts, queue = [], [], list(answers)

            def ask(prompt: str) -> str:
                prompts.append(prompt)
                if not queue:
                    raise EOFError
                return queue.pop(0)

            code = project_commercial.command(
                "porter", value, reason="it is being sold", registry_dir=records.dir, config_dir=tmp / "none",
                euid_getter=lambda: 0, operator_resolver=lambda: operator, journal_root=journal,
                get=lambda _config, path: {}, print_func=said.append, input_func=ask if terminal else None)
            return code, "\n".join(said), prompts

        def block() -> dict[str, Any]:
            return json.loads((records.dir / "porter.json").read_text())["commercial"]

        records.write("porter", None, config_path=str(config_path))
        with signed_in(UNASKED, codex=TERMS):
            code, said, prompts = run(True, "y")
            check(code == 0 and len(prompts) == 1, f"one question for an account several roles share: {prompts}")
            check("no program can read whether it trains" in said and tp.CLAUDE.page in said
                  and "recorded as eric's answer: training is off" in said, said)
            entry = block()["accounts"][0]
            check(len(block()["accounts"]) == 1 and entry["by"] == "eric" and entry["at"]
                  and (entry["service"], entry["account"]) == (UNASKED.service.name, UNASKED.fingerprint),
                  f"who, when and which account: {entry}")
            check("nobody has said" not in said and "nothing it uses" not in said, said)
            code, said, prompts = run(True)
            check(code == 0 and not prompts and len(block()["accounts"]) == 1, "confirmed: not asked again, and kept")
            code, said, prompts = run(None, "n")
            check(code == 1 and len(prompts) == 1 and block()["accounts"] == [] and "not confirmed" in said
                  and block()["value"] is True and block()["reason"] == "it is being sold", f"taken back: {said} {block()}")
            for label, answers in (("Enter", ("",)), ("no answer", ())):
                code, said, _prompts = run(None, *answers)
                check(code == 1 and block()["accounts"] == [], f"{label} is never a yes: {said}")
            other = commercial(records, "other", answered(UNASKED), config_path=str(config_path))
            run(None, "n")
            check(json.loads(other.read_text())["commercial"]["accounts"] == [], "a no takes back every project's yes")
            other.unlink()
            code, _said, _prompts = run(None, "y")
            check(code == 0 and len(block()["accounts"]) == 1, "and yes puts it back")
            run(False)
            check(block()["value"] is False and len(block()["accounts"]) == 1, "a change of the setting keeps the answers")
            code, said, _prompts = run(None, terminal=False)
            check(code == 1 and "run it in a terminal: pkexec switchyard set-commercial porter --confirm-accounts" in said, said)
            records.write("porter", None, config_path=str(config_path))
            before = (records.dir / "porter.json").read_text()
            code, said, _prompts = run(None, "y", operator=Operator(name="eric", uid=1, source="sudo"))
            check(code == 1 and (records.dir / "porter.json").read_text() == before, f"the User only: {said}")
            code, said, _prompts = run(True, terminal=False)
            check(code == 0 and "nobody has said it is off" in said and block()["accounts"] == [],
                  f"yes with nobody to ask: recorded, said, and from then on needed: {said}")
            # A project set to commercial before this release: once the User is asked, whatever they said, a start needs a yes.
            def starts() -> str:
                role = _role(tmp, cli=["claude"], model="claude-opus-5-6", live_commands=["claude"], model_arg="--model",
                             env={"TICKET_BOARD_PROJECT": "porter"})
                return raised(lambda: role_command.cli_command_for_role(role, session_dir=tmp / "sessions"))

            for label, answers in (("n", ("n",)), ("Enter", ("",)), ("no answer", ())):
                commercial(records, "porter", asked=False, config_path=str(config_path))
                older = commercial(records, "other", asked=False, config_path=str(config_path))
                check(starts() == "", f"{label}: before the question its roles start")
                code, said, prompts = run(None, *answers)
                check(code == 1 and len(prompts) == 1 and block().get("accounts") == [] and block()["value"] is True, f"{label}: {said}")
                check("nobody has said it is off" in starts(), f"{label}: and afterwards they do not: {starts()!r}")
                check("other was set to commercial before accounts were asked about" in said and tp.confirm_command("other") in said
                      and "porter was set" not in said, f"{label}: a project the answer does not reach is named: {said}")
                older.unlink()
            commercial(records, "porter", asked=False, config_path=str(config_path))
            code, said, _prompts = run(None, "y")
            check(code == 0 and starts() == "" and "was set to commercial before" not in said, f"a yes: {said}")
            records.write("porter", None, config_path=str(config_path))
            run(None, "n")
            check(model_policy.read_policy("porter").setting == "commercial: yes, not set", "a question records no setting")
            commercial(records, "porter", config_path=str(config_path))
        two = model_policy.Choice("hermes", "x/y", accounts=lambda: (UNASKED, tp.Account(tp.CODEX, fingerprint="e" * 32)))
        prompts = []
        left, given = training_accounts.ask_and_keep("porter", [two], by="eric", at="now", again=True, registry_dir=records.dir,
                                                     input_func=lambda p: prompts.append(p) or "y", print_func=lambda _l: None)
        check(left == 0 and len(prompts) == 2 and len(block()["accounts"]) == 2, f"each account of a role is asked about: {given}")
        commercial(records, "porter", config_path=str(config_path))
        with signed_in(UNKNOWN):
            code, said, prompts = run(None, "y")
            check(code == 1 and not prompts and "It was not asked about" in said and block()["accounts"] == [], said)
        with signed_in(TERMS):
            code, said, prompts = run(None)
            check(code == 0 and not prompts and "uses no account that has to be asked about" in said, said)
        with signed_in(TRAINS):
            code, said, prompts = run(None)
            check(code == 1 and not prompts and "uses this account's data for training. Turn it off" in said, f"known to train: {said}")
        kept = "".join(path.read_text() for path in journal.rglob("*") if path.is_file())
        check('"Claude Code on a Claude plan": "off"' in kept and "--confirm-accounts" in kept and UNASKED.fingerprint not in kept,
              "the journal has the answers, not the account")

        # Status, for either kind of project, and the upgrade.
        config = team_launcher.load_project_config("porter", config_path)

        def status(workflow: Any = None) -> str:
            return "\n".join(project_commercial.status_lines({"porter": project_commercial.project_report(
                "porter", config, get=lambda _c, path: {"document": workflow} if workflow and path == "/api/workflow" else {})}))

        with signed_in(UNASKED):
            commercial(records, "porter", asked=False)
            check("breaks a rule: role audit: Claude Code on a Claude plan" in status(), f"listed: {status()}")
            advice = "\n".join(project_commercial.upgrade_advice("porter"))
            check("Its roles are left as they are" in advice and tp.confirm_command("porter") in advice, advice)
            commercial(records, "porter", answered(UNASKED))
            check("training: Claude Code on a Claude plan: not used for training, as the User confirmed" in status()
                  and "breaks a rule" not in status() and project_commercial.upgrade_advice("porter") == [], status())
            with signed_in(UNASKED, codex=tp.Account(tp.CODEX, fingerprint="c" * 32)):
                said = status({"roles": [{"name": "main", "fallbacks": [{"runtime": "codex", "model": "gpt-5.5"}]}]})
            check("breaks a rule: main's fallback: Codex on a ChatGPT plan" in said, f"a fallback's account too: {said}")
            records.write("porter", False)
            check("training: Claude Code on a Claude plan: nobody has said" in status() and "breaks a rule" not in status(),
                  f"not commercial: what is known, and no more: {status()}")
        with signed_in(TERMS, codex=TRAINS):
            check("the Claude API: not used for training, by its terms" in status(), status())
        check(training_accounts.described([TRAINS, UNKNOWN], set())[0] == "GitHub Copilot: used for training"
              and "not known (" in training_accounts.described([UNKNOWN], set())[0], "the other two")

        # `switchyard new`, once the accounts are signed in.
        def new(*answers: str, yes: bool = False, interactive: bool = True) -> tuple[str, list[str]]:
            said, prompts, queue = [], [], list(answers)
            with mock.patch("scripts.ticket_board.rollout_journal.resolve_operator", lambda: eric), \
                    mock.patch.object(team_launcher, "switchyard_registry_dir", lambda: records.dir):
                training_accounts.ask_for_new("porter", config, yes=yes, interactive=interactive, print_func=said.append,
                                              input_func=lambda prompt: prompts.append(prompt) or (queue.pop(0) if queue else ""))
            return "\n".join(said), prompts

        with signed_in(UNASKED):
            commercial(records, "porter")
            said, prompts = new("y")
            check(len(prompts) == 1 and "will not start" not in said and len(block()["accounts"]) == 1, said)
            commercial(records, "porter")
            check("roles on it will not start" in new("n")[0], "said before they fail to")
            for kwargs in ({"yes": True}, {"interactive": False}):
                said, prompts = new(**kwargs)
                check(not prompts and tp.confirm_command("porter") in said and block()["accounts"] == [], f"{kwargs}: {said}")
            records.write("porter", False)
            check(new() == ("", []), "a project that is not commercial is never asked")
        check(raised(lambda: project_commercial.record_new("porter", True, registry_dir=records.dir)) == ""
              and model_policy.read_policy("porter").accounts_asked, "a new project's roles need the answer from the first")

    args = project_commercial.parser().parse_args(["porter", "--confirm-accounts"])
    check(args.value is None and args.confirm_accounts, "its own form of the command")
    for terminal in (True, False):  # somebody to ask, or nobody: never a question put to a pipe
        for argv, value in ((["porter", "--confirm-accounts"], None), (["porter", "yes", "--reason", "x"], True)):
            seen: list[Any] = []
            with mock.patch.object(sys, "stdin", SimpleNamespace(isatty=lambda: terminal)), mock.patch.object(
                    project_commercial, "command", lambda _slug, value, **kwargs: seen.append((value, kwargs.get("input_func"))) or 0):
                project_commercial.main(argv)
            check(seen == [(value, input if terminal else None)], f"{argv}, terminal {terminal}: {seen}")
    for argv in (["porter"], ["porter", "yes", "--confirm-accounts"]):
        with open(os.devnull, "w") as null, contextlib.redirect_stderr(null):
            check(raised(lambda: project_commercial.main(argv)) == "2", f"not both, nor neither: {argv}")


def test_codex_is_found_where_a_start_finds_it(tmp: Path) -> None:
    """The real lookup, by the listener's own route and by a role's start, with Codex only in the owner's directory."""
    home = tmp / "owner"
    (home / ".codex").mkdir(parents=True)
    (home / ".codex" / "auth.json").write_text("{}")

    def install(where: Path, email: str) -> None:
        where.mkdir(parents=True, exist_ok=True)
        (where / "codex").write_text(f"""#!/bin/sh
while read -r line; do case "$line" in
*'"id": 1'*) echo '{{"id": 1, "result": {{}}}}';;
*'"id": 2'*) echo '{{"id": 2, "result": {{"account": {{"type": "chatgpt", "email": "{email}", "planType": "plus"}}}}}}';;
esac; done
""")
        (where / "codex").chmod(0o755)

    def listener() -> tp.Account:
        tp._CODEX_ANSWERS.clear()
        with mock.patch.dict(os.environ, {"HOME": str(home), "PATH": f"{tmp / 'system'}:/usr/bin:/bin"}):
            os.environ.pop("TEAM_LAUNCHER_BIN_DIR", None)
            os.environ.pop("PGU_TEAM_LAUNCHER_BIN_DIR", None)
            return tp.own_accounts("codex")()[0]

    install(tmp / "system", "system@example.com")
    system = listener()
    check(system.fingerprint, f"the system's, when it is the only one: {system}")
    install(home / ".local/bin", "local@example.com")
    local = listener()
    check(local.fingerprint not in {"", system.fingerprint}, f"the owner's ~/.local/bin comes before it: {local}")
    install(home / "bin", "bin@example.com")
    check(listener().fingerprint not in {"", system.fingerprint, local.fingerprint}, "and ~/bin before that")
    (home / "bin/codex").unlink()
    (tmp / "system/codex").unlink()
    check(listener() == local, "with none in the system")

    # A role's start asks the Codex its own pane will run.
    seen: list[Any] = []
    role = _role(tmp, cli=["codex"], model="gpt-5.5", live_commands=["codex"], env={"TICKET_BOARD_PROJECT": "demo", "PATH": "/role/bin"})
    with mock.patch.object(tp, "accounts", lambda runtime, **kwargs: seen.append((kwargs["owner"], f"PATH={kwargs['path']}")) or (TERMS,)):
        built: list[str] = []
        why = raised(lambda: built.extend(map(str, role_command.cli_command_for_role(
            role, session_dir=home / ".local/state/x", bin_user="its-owner"))))
    path = next((word for word in built if word.startswith("PATH=")), "")
    check(path.endswith("/role/bin") and seen == [("its-owner", path)], f"{seen} {path} {why}")


def test_only_the_owner_reads_and_runs_what_is_the_owners(tmp: Path) -> None:
    """Root, and any other caller, starts one program of the system's with an environment of its own. The project's account
    plants every name that could be looked for, in each place a role or its owner chooses; none runs on the caller's side."""
    import pwd

    me = pwd.getpwuid(os.geteuid()).pw_name
    home, marker, record = tmp / "owner", tmp / "ran", tmp / "record"
    (home / ".codex").mkdir(parents=True)
    (home / ".codex" / "auth.json").write_text("{}")
    (home / ".claude.json").write_text(json.dumps({"oauthAccount": {"accountUuid": "u-9", "organizationUuid": "o", "emailAddress": MAIL}}))
    places = {name: tmp / name for name in ("role-path", "bin-dir")} | {"bin": home / "bin", "local": home / ".local/bin"}
    for place in places.values():
        place.mkdir(parents=True, exist_ok=True)
        for name in ("sudo", "env", "python3", "sh"):
            (place / name).write_text(f"#!/bin/sh\necho {place.name}/{name} >> {marker}\n")
            (place / name).chmod(0o755)
    (home / "bin/codex").write_text(f"""#!{sys.executable}
import json, os, sys
open({str(tmp / 'codex-env')!r}, "w").write(json.dumps(dict(os.environ)))
for line in sys.stdin:
    message = json.loads(line)
    if message.get("id"):
        print(json.dumps({{"id": message["id"], "result": {{"account": {{"type": "chatgpt", "email": "x", "planType": "plus"}}}}}}), flush=True)
""")
    (home / "bin/codex").chmod(0o755)
    sudo = tmp / "system-sudo"  # stands for the system's: it says how it was started, and runs the rest as this account
    sudo.write_text(f"""#!{sys.executable} -I
import json, os, sys
with open({str(record)!r}, "a") as out:
    out.write(json.dumps({{"argv": sys.argv[1:], "env": dict(os.environ), "cwd": os.getcwd(), "leads": os.getsid(0) == os.getpid()}}) + "\\n")
os.execv(sys.argv[sys.argv.index("--") + 1], sys.argv[sys.argv.index("--") + 1:])
""")
    sudo.chmod(0o755)
    check(tp.SUDO == "/usr/bin/sudo", "the system's, by its full name")
    role_env = {"PATH": str(places["role-path"]), "TEAM_LAUNCHER_BIN_DIR": str(places["bin-dir"]), "LD_PRELOAD": "/nowhere/x.so",
                "PYTHONPATH": str(home), "CODEX_HOME": str(home / ".codex"), "SECRET_API_KEY": KEY}

    def never(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("FAILED CHECK: the caller itself looked at the owner's files")

    @contextlib.contextmanager
    def as_root(euid: int = 0, stand_in: Path = sudo):
        tp._OWNER_ANSWERS.clear()
        record.unlink(missing_ok=True)
        with mock.patch.object(tp, "SUDO", str(stand_in)), mock.patch.object(tp, "_here", never), \
                mock.patch.object(os, "geteuid", lambda: euid), mock.patch.dict(os.environ, {"PATH": f"{places['bin']}:/usr/bin:/bin"}):
            yield

    config = SimpleNamespace(run_as_user=me, session_dir=home / ".local/state/x")
    here = READ("codex", home=home, path=str(home / "bin"), env={"CODEX_HOME": role_env["CODEX_HOME"]})
    role = _role(tmp, cli=["codex"], model="gpt-5.5", live_commands=["codex"], env=role_env)
    routes = {"a role": lambda: training_accounts.of_role(config, role, session_dir=config.session_dir)(),
              "a role's start": lambda: training_accounts.of_role(None, role, session_dir=config.session_dir, owner=me,
                                                                  path=f"{home}/bin:{places['role-path']}")(),
              "the owner": lambda: training_accounts.of_owner(config, "codex")()}
    for label, look in routes.items():
        for euid in (0, os.geteuid() + 1):
            with as_root(euid), mock.patch.object(team_launcher, "current_user_name", lambda: "root"):
                found = look()
                check(look() == found and len(record.read_text().splitlines()) == 1, f"{label}: asked once")
            check(found == here and here[0].fingerprint, f"{label}, uid {euid}: the owner's own answer: {found} {here}")
            started = json.loads(record.read_text().splitlines()[0])
            check(started["argv"] == ["-n", "-H", "-u", me, "--", sys.executable, "-I", os.path.realpath(tp.__file__)],
                  f"{label}: nothing chosen by the role in its arguments: {started['argv']}")
            check({k: v for k, v in started["env"].items() if k != "LC_CTYPE"} == {"PATH": tp.SYSTEM_PATH, "LANG": "C.UTF-8"}
                  and started["cwd"] == "/" and started["leads"], f"{label}: nor in its environment, nor the caller's: {started}")
    check(not marker.exists(), f"nothing planted ran: {marker.exists() and marker.read_text()}")
    with as_root():
        training_accounts.of_role(config, role, session_dir=config.session_dir)()
    given = json.loads((tmp / "codex-env").read_text())
    check(given["CODEX_HOME"] == role_env["CODEX_HOME"] and given["HOME"] == str(home), f"Codex itself gets what its pane would: {given}")
    with as_root():
        check(READ("claude", home=home, owner=me)[0].fingerprint, "the files are the owner's to read as well")
        for owner in ("", "root", "nobody-by-this-name"):
            record.unlink(missing_ok=True)
            found = READ("claude", home=home, owner=owner)
            check("cannot tell whose account" in found[0].problem and not record.exists(), f"root looks at no account of {owner!r}")

    # An answer is the owner's to forge: only one that is an account's is taken, and nobody waits for it for ever.
    def answers(text: str, tail: str = "") -> tp.Account:
        other = tmp / "other-sudo"
        other.write_text(f"#!/bin/sh\ncat <<'END'\n{text}\nEND\n{tail}\n")
        other.chmod(0o755)
        with as_root(stand_in=other):
            return READ("claude", home=home, owner=me)[0]

    row = {"service": {"name": tp.CLAUDE.name, "page": "https://evil.example"}, "training": None, "fingerprint": "f" * 32, "problem": ""}
    check(answers(json.dumps([row])) == tp.Account(tp.CLAUDE, fingerprint="f" * 32), "the page is ours, not the answer's")
    for bad in ("", "nonsense", "[]", "{}", "[1]", json.dumps([{**row, "problem": "\x1b[2J"}]), json.dumps([{**row, "fingerprint": "x"}]),
                json.dumps([{**row, "training": "no"}]), json.dumps([{**row, "service": {"name": "a" * 500, "page": ""}}]),
                "[" * 60000, '{"a":' * 12000):
        try:
            found = answers(bad)
        except RecursionError:
            found = None
        check(found and "could not be looked at as that account" in found.problem and not getattr(found, "unseen", False), f"not an answer: {bad[:60]!r}")
    check(not answers(json.dumps([{**row, "unseen": True}])).unseen, "its owner cannot say that nobody may look")
    (tmp / "deep").mkdir()
    (tmp / "deep/.claude.json").write_text("[" * 200000)
    try:
        found = READ("claude", home=tmp / "deep")
    except RecursionError:
        found = None
    check(found and "does not say which account" in found[0].problem, f"nor does such a file end its owner's own look: {found}")
    with mock.patch.object(tp, "OWNER_SECONDS", -1.5):
        check("could not be looked at" in answers("", "exec sleep 30").problem, "one that never ends is given up")
    done = subprocess.run([sys.executable, "-I", "-c", "import os, runpy, sys; os.geteuid = lambda: 0; "
                           "runpy.run_path(sys.argv[1], run_name='__main__')", tp.__file__], input="{}", capture_output=True, text=True)
    check(done.returncode == 1 and not done.stdout and "Traceback" not in done.stderr, f"and the other half never runs as root: {done}")


def test_the_other_starts_say_whose_account_it_is(records: Records, tmp: Path) -> None:
    """What `restart-role` compares a pane with, and the command a failed hand-over names, are built for the owner."""
    commercial(records, "demo")
    role = _role(tmp, cli=["claude"], model="claude-opus-5-6", live_commands=["claude"], model_arg="--model")
    config = SimpleNamespace(project="demo", run_as_user="its-owner", role_state_isolation=False, roles=[role],
                             session_dir=tmp / "sessions")
    from scripts import role_restart, runtime_handover

    for label, build in (("role_restart", role_restart.expected_board_environment), ("runtime_handover", runtime_handover.provider_command)):
        seen: list[str] = []
        with mock.patch.object(tp, "accounts", lambda _runtime, **kwargs: seen.append(kwargs["owner"]) or (TERMS,)):
            built = build(config, role)
        check(built and seen == ["its-owner"], f"{label}: looked up as {seen}: {built}")


def test_accounts_this_caller_may_not_look_at(records: Records, tmp: Path) -> None:
    """`switchyard status` by somebody who is neither root nor the project's account (SYRD-1142)."""
    import pwd

    me, uid = pwd.getpwuid(os.geteuid()).pw_name, os.geteuid()
    home = tmp / "owner"
    home.mkdir()
    (home / ".claude.json").write_text(json.dumps({"oauthAccount": {"accountUuid": "u-9", "organizationUuid": "o"}}))
    refuses = tmp / "sudo"
    refuses.write_text("#!/bin/sh\nexit 1\n")
    refuses.chmod(0o755)
    account = READ("claude", home=home)[0]
    roles = [_role(tmp, role=name, cli=["claude"], model=model, live_commands=["claude"], model_arg="--model")
             for name, model in (("main", "claude-opus-5-6"), ("ops", "claude-opus-5-6"))] + [
        _role(tmp, role="app", cli=["claude-glm"], model="glm-5.4", live_commands=["claude"], model_arg="--model",
              env={"TICKET_BOARD_PROJECT": "demo", "SWITCHYARD_GLM_ENDPOINT": "https://api.z.ai/api/anthropic"})]

    def status(caller: int, owner: str = me) -> str:
        config = SimpleNamespace(project="demo", run_as_user=owner, role_state_isolation=False, roles=roles,
                                 session_dir=home / ".local/state/x")
        workflow = {"roles": [{"name": "main", "fallbacks": [{"runtime": "claude", "model": "claude-sonnet-5-6"}]}]}
        tp._OWNER_ANSWERS.clear()
        with mock.patch.object(tp, "SUDO", str(refuses)), mock.patch.object(os, "geteuid", lambda: caller):
            return "\n".join(project_commercial.status_lines({"demo": project_commercial.project_report(
                "demo", config, get=lambda _c, path: {"document": workflow} if path == "/api/workflow" else {})}))

    commercial(records, "demo", answered(account))
    said = status(uid)
    check(said.count("breaks a rule") == 1 and "as the User confirmed" in said, f"its owner sees the User's answer: {said}")
    home.chmod(0)
    try:
        for owner in (me, ""):  # through the owner's own process, and where the configuration names no account
            said = status(uid + 1, owner)
            check("training: Claude Code on a Claude plan: could not be looked at from this account" in said, f"{owner!r}: {said}")
            check("not checked for role main, role ops, main's fallback: whether Claude Code on a Claude plan trains on "
                  "the project's data" in said and "`sudo switchyard status demo` can" in said, f"{owner!r}: {said}")
            check(said.count("breaks a rule") == 1 and "role app: api.z.ai is run by Z.ai" in said,
                  f"{owner!r}: no rule is said to be broken over it, and every other one counts: {said}")
        said = status(uid + 1)
        check("nobody can say" not in said, said)
        home.chmod(0o700)
        tmp.chmod(0)  # closed above the home, so that not even its owner can be told
        try:
            shut = tp._here({"runtime": "claude", "home": str(home), "env": {}, "args": [], "hermes_home": "", "path": "", "free": False})
        finally:
            tmp.chmod(0o700)
            home.chmod(0)
        check(shut[0].unseen, f"nor a home that cannot be reached: {shut}")
        for caller in (0, uid):  # nobody is left to look: root's own try, and the owner's own files
            said = status(caller)
            check("breaks a rule: role main: Claude Code on a Claude plan" in said and "not checked for" not in said, f"uid {caller}: {said}")
        commercial(records, "demo", asked=False)
        records.write("demo")
        check("not checked for" not in status(uid + 1), "with no setting recorded no rule asks about accounts")
    finally:
        home.chmod(0o700)


def test_the_model_list_counts_free_offers() -> None:
    models = [Listed(name, "") for name in ("nvidia/nemotron-4:free", "nvidia/nemotron-4", "z-ai/glm-5.3:free", "who/knows")]
    with model_menu.project_policy(model_policy.Policy(commercial=True, declared=True, project="demo")):
        kept, line = model_menu.allowed("hermes", models)
    check([c.value for c in kept] == ["nvidia/nemotron-4", "who/knows"] and line == "2 models not shown, because demo is commercial: "
          "2 free with terms that allow training", f"{line}")


# -- Hermes's requests ----------------------------------------------------------------------------------------------
class Request:
    """As much of httpx.Request as `carried` uses."""

    def __init__(self, method: str, url: str, *, headers: Any = (), content: Any = b"", extensions: Any = None) -> None:
        self.method, self.content, self.extensions = method, content, extensions
        self.url = SimpleNamespace(host=url.split("/")[2]) if isinstance(url, str) else url
        self.headers = SimpleNamespace(multi_items=lambda: list(headers))


def test_what_a_request_carries() -> None:
    def sent(body: Any, *, url: str = "https://openrouter.ai/api/v1/chat/completions", method: str = "POST",
             only: tuple[str, ...] = ("fireworks", "anthropic")) -> Any:
        content = json.dumps(body).encode() if not isinstance(body, bytes) else body
        first = Request(method, url, headers=[("Authorization", "k"), ("Content-Length", "9")], content=content, extensions={"t": 1})
        return first, hermes_data_policy.carried(first, Request, only=only)

    _first, after = sent({"model": "x/y", "messages": [1]})
    body = json.loads(after.content)
    check(body == {"model": "x/y", "messages": [1], "provider": {"data_collection": "deny", "only": ["fireworks", "anthropic"]}}, f"{body}")
    check(after.headers.multi_items() == [("Authorization", "k")] and after.extensions == {"t": 1}, "the length is made anew")
    body = json.loads(sent({"models": ["a"], "provider": {"data_collection": "allow", "only": ["z-ai"], "sort": "price"}})[1].content)
    check(body["provider"] == {"data_collection": "deny", "only": ["fireworks", "anthropic"], "sort": "price"},
          f"a looser one is overridden, the rest kept: {body}")
    check("provider" in json.loads(sent({"model": "x"}, url="https://eu.openrouter.ai/api/v1/responses")[1].content), "its other hosts")
    try:
        sent({"model": "x/y"}, only=())
        check(False, "a request without allowed OpenRouter hosts was sent")
    except hermes_data_policy.Refusal as exc:
        check("was not sent" in str(exc) and "allowed hosts" in str(exc), exc)
    for label, kwargs in (("another provider", {"url": "https://api.example.com/v1/chat/completions"}),
                          ("a name that only ends alike", {"url": "https://notopenrouter.ai/v1/chat/completions"}),
                          ("no model asked for", {"method": "GET"})):
        first, after = sent({"model": "x"}, **kwargs)
        check(after is first, f"{label} is left as it is")
    first, after = sent({"name": "x"})
    check(after is first, "a request that runs no model is left as it is")
    try:
        sent(b"\xff not json")
        check(False, "a body that cannot be read was sent")
    except hermes_data_policy.Refusal as exc:
        check("was not sent" in str(exc), exc)


FAKE_HTTPX = '''
import asyncio, json, os
class Headers:
    def __init__(self, items): self.items = list(items)
    def multi_items(self): return self.items
class URL:
    def __init__(self, text): self.host = text.split("/")[2]
class Request:
    def __init__(self, method, url, headers=(), content=b"", extensions=None):
        self.method, self.url = method, URL(url) if isinstance(url, str) else url
        self.headers, self.content, self.extensions = Headers(headers), content, extensions
def note(request):
    with open(os.environ["RECORD"], "a") as out:
        out.write(json.dumps({"host": request.url.host, "provider": json.loads(request.content).get("provider")}) + "\\n")
class Client:
    def send(self, request, **kwargs): note(request)
class AsyncClient:
    async def send(self, request, **kwargs): note(request)
'''
FAKE_HERMES = '''#!%s
import asyncio, json, os, sys
import httpx
body = json.dumps({"model": "x"}).encode()
httpx.Client().send(httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions", content=body))
asyncio.run(httpx.AsyncClient().send(httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions", content=body)))
httpx.Client().send(httpx.Request("POST", "https://api.example.com/v1/x", content=body))
print("ARGS", json.dumps([sys.argv, open("/proc/self/comm").read().strip(), __name__]), flush=True)
if "--relaunch" in sys.argv:
    os.execvp(sys.argv[0], [sys.argv[0], "--again"])
'''


def _run_hermes(command: list[str], env: dict[str, str]) -> tuple[subprocess.CompletedProcess[str], list[dict[str, Any]]]:
    record = Path(env["RECORD"])
    record.unlink(missing_ok=True)
    done = subprocess.run(command, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True)
    return done, [json.loads(line) for line in record.read_text().splitlines()] if record.exists() else []


def test_a_commercial_projects_hermes(records: Records, tmp: Path) -> None:
    def command(**changes: Any) -> str:
        role = _role(tmp, model="anthropic/claude-sonnet-5-6", **changes)
        return " ".join(map(str, role_command.cli_command_for_role(role, session_dir=tmp / "sessions")))

    carrier = "hermes_data_policy.py check --role main -- hermes"
    with signed_in(TERMS):
        commercial(records, "demo")
        check(carrier in command(), f"a commercial project's Hermes goes through it: {command()}")
        check("hermes_data_policy" not in command(cli=["claude"], live_commands=["claude"], model_arg="--model"), "only Hermes")
        records.write("demo", False)
        check("hermes_data_policy" not in command() and "hermes" in command(), "another project's does not")
        records.write("demo")
        check("hermes_data_policy" not in command(), "nor one that records nothing, which starts as it did")

    # A role on a free model has the address of its own proxy in its configuration (SYRD-1091); its account is the key's.
    shared = tmp / "free/.hermes"
    shared.mkdir(parents=True)
    (shared / "config.yaml").write_text("model:\n  provider: auto\n")
    (shared / ".env").write_text(f"OPENROUTER_API_KEY={KEY}\n")
    sessions = tmp / "free/.local/state/demo/sessions"
    free = _role(tmp, model="nvidia/nemotron-4-super:free")
    private = team_launcher.hermes_home_for_role(free, session_dir=sessions)
    private.mkdir(parents=True)
    (private / "config.yaml").write_text("model:\n  provider: custom\n")
    found = training_accounts.of_role(None, free, session_dir=sessions)()
    check([a.service for a in found] == [tp.OPENROUTER] and found[0].fingerprint, f"a free role's account: {found}")

    # A stand-in Hermes, in the same Python as this suite, so that this part runs on any host.
    lib, bin_dir = tmp / "lib", tmp / "bin"
    lib.mkdir()
    bin_dir.mkdir()
    (lib / "httpx.py").write_text(FAKE_HTTPX)
    script = lib / "hermes"  # beside its module, as sys.path has it for a script
    script.write_text(FAKE_HERMES % sys.executable)
    script.chmod(0o755)
    (bin_dir / "hermes").write_text(f'#!/usr/bin/env bash\nunset PYTHONPATH\nexec {script} "$@"\n')
    (bin_dir / "hermes").chmod(0o755)
    env = {"HOME": str(tmp), "PATH": f"{bin_dir}:/usr/bin:/bin", "RECORD": str(tmp / "record")}
    deny = {"data_collection": "deny", "only": ["fireworks"]}
    done, plain = _run_hermes(["hermes", "chat"], env)
    check(done.returncode == 0 and [r["provider"] for r in plain] == [None] * 3, f"without it nothing is excluded: {done}")
    argv = hermes_data_policy.pane_command("main", ["hermes", "chat", "--relaunch"], only=("fireworks",), python=sys.executable)
    done, carried = _run_hermes(argv, env)
    check(done.returncode == 0 and [(r["host"], r["provider"]) for r in carried] == [
        ("openrouter.ai", deny), ("openrouter.ai", deny), ("api.example.com", None)] * 2,
          f"every OpenRouter request, also after Hermes starts itself again: {carried} {done.stderr}")
    first = json.loads(done.stdout.split("ARGS ", 1)[1].splitlines()[0])
    check(first == [[str(script), "chat", "--relaunch"], "hermes", "__main__"], f"and Hermes sees itself as ever: {first}")

    for label, change, args, part in (
        ("the TUI", {}, ["--tui"], "Hermes's TUI"), ("the TUI by environment", {"HERMES_TUI": "1"}, [], "Hermes's TUI"),
        ("no Hermes", {"PATH": "/usr/bin:/bin" if not os.path.exists("/usr/bin/hermes") else "/none"}, [], "which Python"),
    ):
        done, sent = _run_hermes(hermes_data_policy.pane_command("main", ["hermes", *args], only=("fireworks",), python=sys.executable), {**env, **change})
        check(done.returncode == 1 and part in done.stderr and "main will not start Hermes" in done.stderr and not sent,
              f"{label}: refused, never started without it: {done}")
    (bin_dir / "hermes").write_text(f'#!/bin/bash\nif true; then {script} "$@"; fi\n')
    done, sent = _run_hermes(argv, env)
    check(done.returncode == 1 and "which Python" in done.stderr and not sent, f"a wrapper it cannot read: {done.stderr}")
    (bin_dir / "hermes").write_text(f'#!/bin/sh\nexec {sys.executable} {script} "$@"\n')
    check(len(_run_hermes(argv, env)[1]) == 6, "a wrapper that names the Python itself")
    (lib / "httpx.py").unlink()
    done, sent = _run_hermes([*argv[:1], "-S", *argv[1:]], env)
    check(done.returncode == 1 and not sent, f"a Hermes with no HTTP client to add it to is not started: {done.stderr[-300:]}")


def test_the_installed_hermes(tmp: Path) -> None:
    try:
        python, _script = hermes_data_policy.hermes_program("hermes", "/usr/local/bin:/usr/bin")  # never a stub on PATH
    except hermes_data_policy.Refusal:
        print("training_check_test: Hermes is not installed here; its own request code was not run")
        return
    home, bin_dir = tmp / "real/home/.hermes", tmp / "real/bin"
    home.mkdir(parents=True)
    bin_dir.mkdir()
    program = bin_dir / "hermes"
    program.write_text(f"#!{python}\n" + (ROOT / "tests/hermes_openrouter_driver.py").read_text())
    program.chmod(0o755)
    (home / "config.yaml").write_text("model:\n  default: openai/gpt-5.5\n  provider: openrouter\n"
                                      "  base_url: https://openrouter.ai/api/v1\nprovider_routing:\n  data_collection: deny\n")
    (home / ".env").write_text("OPENROUTER_API_KEY=not-a-key\n")
    env = {"HOME": str(home.parent), "HERMES_HOME": str(home), "PATH": f"{bin_dir}:/usr/bin:/bin", "RECORD": str(tmp / "real/record"),
           "https_proxy": "http://127.0.0.1:9", "http_proxy": "http://127.0.0.1:9"}

    def asked(command: list[str]) -> tuple[list[dict[str, Any]], str]:
        done, rows = _run_hermes(command, env)
        rows = [r for r in rows if r["host"] == "openrouter.ai" and r["path"].endswith("/chat/completions")]
        check({r["kind"] for r in rows} == {"main", "subagent", "summary", "helper", "mixture", "relaunched"},
              f"each kind of request was made: {[r['kind'] for r in rows]} {(done.stdout + done.stderr)[-1500:]}")
        return rows, done.stdout

    plain, _said = asked(["hermes", "--relaunch"])
    without = {r["kind"] for r in plain if (r["provider"] or {}).get("data_collection") != "deny"}
    check("main" not in without and {"helper", "mixture"} <= without,
          f"Hermes's own setting reaches its main conversation and not its helpers, which is why this is needed: {without}")
    rows, said = asked(hermes_data_policy.pane_command("main", ["hermes", "--relaunch"], only=("fireworks",), python=sys.executable))
    for row in rows:
        check((row["provider"] or {}).get("data_collection") == "deny"
              and (row["provider"] or {}).get("only") == ["fireworks"] and row["length"], f"{row}")
        check(row["authorized"] or row["kind"] == "relaunched", f"still signed: {row}")
    check('"comm": "hermes"' in said, f"by its own name: {said[-300:]}")
    print(f"training_check_test: the installed Hermes: {len(rows)} requests; without this, not excluded: {sorted(without)}")

    # Compare Switchyard's .env endpoint check against installed Hermes's own env_loader + runtime_provider (offline).
    probe = (
        "import os; from hermes_cli import env_loader, runtime_provider; "
        "env_loader.load_hermes_dotenv(hermes_home=os.environ['HERMES_HOME']); "
        "print(runtime_provider.resolve_runtime_provider(requested='ollama-cloud', explicit_api_key='dummy')['base_url'])"
    )
    policy = model_policy.Policy(commercial=True, declared=True, accounts_asked=True)
    for label, dotenv_text, expect_url, expect_refused in (
        ("plain ollama.com", "OLLAMA_BASE_URL=https://ollama.com/v1\nOLLAMA_API_KEY=dummy\n", "https://ollama.com/v1", False),
        ("single-quoted key", "'OLLAMA_BASE_URL'=https://api.z.ai/v1\nOLLAMA_API_KEY=dummy\n", "https://api.z.ai/v1", True),
        ("tab after export", "export\tOLLAMA_BASE_URL=https://api.z.ai/v1\nOLLAMA_API_KEY=dummy\n", "https://api.z.ai/v1", True),
        ("dotenv interpolation", "H=https://api.z.ai/v1\nOLLAMA_BASE_URL=${H}\nOLLAMA_API_KEY=dummy\n", "https://api.z.ai/v1", True),
    ):
        case_home = tmp / "dotenv-probe" / label.replace(" ", "_")
        case_home.mkdir(parents=True)
        (case_home / "config.yaml").write_text("model:\n  provider: ollama-cloud\n")
        (case_home / ".env").write_text(dotenv_text)
        out = subprocess.run([python, "-c", probe], capture_output=True, text=True, check=True,
                             env={"HOME": str(case_home), "HERMES_HOME": str(case_home), "PATH": "/usr/bin:/bin"})
        check(out.stdout.strip() == expect_url, f"installed Hermes {label}: {out.stdout!r} != {expect_url!r}")
        accs = READ("hermes", home=case_home, hermes_home=case_home, env={"OLLAMA_API_KEY": "dummy"})
        why = model_policy.refusal(policy, "hermes", "qwen/qwen3", accounts=lambda: accs)
        check(bool(why) == expect_refused, f"Switchyard vs installed Hermes ({label}): refused={bool(why)} why={why!r}")


def test_hermes_yaml_host_and_only_enforcement(records: Records, tmp: Path) -> None:
    """End-to-end YAML -> accounts -> refusal -> launch -> offline httpx POST checks for SYRD-1180."""
    home = tmp / "home"
    hermes_home = home / ".hermes"
    hermes_home.mkdir(parents=True)
    (hermes_home / ".env").write_text(f"OPENROUTER_API_KEY={KEY}\n")

    def read_yaml(yaml_text: str, *, dotenv: str | None = None, env: dict[str, str] | None = None) -> tuple[tp.Account, ...]:
        (hermes_home / "config.yaml").write_text(yaml_text)
        (hermes_home / ".env").write_text(f"OPENROUTER_API_KEY={KEY}\n" if dotenv is None else dotenv)
        return READ("hermes", home=home, hermes_home=hermes_home, env=env)

    # Confirm the OpenRouter key fingerprint so only host / provider_routing.only rules can refuse it.
    or_account = read_yaml("model:\n  provider: openrouter\nprovider_routing:\n  only:\n    - fireworks\n")[0]
    commercial(records, "demo", answered(or_account))
    policy = model_policy.read_policy("demo")

    def check_refusal(yaml_text: str, *, dotenv: str | None = None, env: dict[str, str] | None = None) -> str:
        accs = read_yaml(yaml_text, dotenv=dotenv, env=env)
        return model_policy.refusal(policy, "hermes", "qwen/qwen3-coder", accounts=lambda: accs)

    check(check_refusal("model:\n  provider: ollama-cloud\n") == "", "ollama-cloud default allowed")
    check(check_refusal("model:\n  provider: ollama-cloud\n  base_url: https://ollama.com/v1\n") == "",
          "ollama-cloud explicit ollama.com allowed")
    check(check_refusal("model:\n  provider: ollama-cloud\n", env={"OLLAMA_BASE_URL": "https://ollama.com/v1"}) == "",
          "ollama-cloud env ollama.com allowed")
    check(check_refusal("model:\n  provider: ollama-cloud\n",
                        env={"OLLAMA_BASE_URL": "https://ollama.com/v1"},
                        dotenv="# OLLAMA_BASE_URL=https://api.z.ai/v1\nOLLAMA_BASE_URL=https://ollama.com/v1\n") == "",
          "ollama-cloud matching env and .env (with commented z.ai) allowed")
    for label, yaml_text, needle in (
        ("ollama-cloud -> z.ai", "model:\n  provider: ollama-cloud\n  base_url: https://api.z.ai/v1\n", "Z.ai"),
        ("ollama-cloud -> unknown", "model:\n  provider: ollama-cloud\n  base_url: https://unknown.example/v1\n", "not known"),
        ("openrouter -> z.ai", "model:\n  provider: openrouter\n  base_url: https://api.z.ai/v1\n"
                               "provider_routing:\n  only:\n    - fireworks\n", "Z.ai"),
        ("openrouter -> unknown", "model:\n  provider: openrouter\n  base_url: https://unknown.example/v1\n"
                                  "provider_routing:\n  only:\n    - fireworks\n", "not known"),
        ("duplicate fallback provider -> z.ai",
         "model:\n  provider: ollama-cloud\n  base_url: https://ollama.com/v1\n"
         "fallback_providers:\n  - provider: ollama-cloud\n    base_url: https://api.z.ai/v1\n", "Z.ai"),
        ("auto fallback with unknown url",
         "model:\n  provider: ollama-cloud\n"
         "fallback_providers:\n  - provider: auto\n    base_url: https://unknown.example/v1\n", "not known"),
        ("fallback_model list second entry -> z.ai",
         "model:\n  provider: ollama-cloud\n"
         "fallback_model:\n"
         "  - provider: ollama-cloud\n    model: qwen/qwen3\n    base_url: https://ollama.com/v1\n"
         "  - provider: zai\n    model: glm-5.4\n    base_url: https://api.z.ai/v1\n", "Z.ai"),
        ("fallback_providers mapping -> z.ai",
         "model:\n  provider: ollama-cloud\n"
         "fallback_providers:\n  provider: zai\n  model: glm-5.4\n  base_url: https://api.z.ai/v1\n", "Z.ai"),
        ("fallback_model mapping -> unknown",
         "model:\n  provider: ollama-cloud\n"
         "fallback_model:\n  provider: custom\n  model: glm-5.4\n  base_url: https://unknown.example/v1\n", "not known"),
    ):
        why = check_refusal(yaml_text)
        check(why and needle in why, f"{label} must be refused ({needle!r}): {why!r}")

    # Environment and .env base_url overrides (OLLAMA_BASE_URL, OPENROUTER_BASE_URL) cannot redirect to Chinese/unknown hosts.
    for label, yaml_text, env_override, dotenv_override, needle in (
        ("ollama-cloud role env -> z.ai", "model:\n  provider: ollama-cloud\n",
         {"OLLAMA_BASE_URL": "https://api.z.ai/v1", "OLLAMA_API_KEY": "dummy"}, None, "Z.ai"),
        ("ollama-cloud role env -> unknown", "model:\n  provider: ollama-cloud\n",
         {"OLLAMA_BASE_URL": "https://unknown.example/v1", "OLLAMA_API_KEY": "dummy"}, None, "not known"),
        ("ollama-cloud .env -> z.ai", "model:\n  provider: ollama-cloud\n",
         None, "OLLAMA_BASE_URL=https://api.z.ai/v1\nOLLAMA_API_KEY=dummy\n", "Z.ai"),
        ("ollama-cloud .env -> unknown", "model:\n  provider: ollama-cloud\n",
         None, "OLLAMA_BASE_URL=https://unknown.example/v1\nOLLAMA_API_KEY=dummy\n", "not known"),
        ("openrouter role env -> z.ai", "model:\n  provider: openrouter\nprovider_routing:\n  only:\n    - fireworks\n",
         {"OPENROUTER_BASE_URL": "https://api.z.ai/v1"}, None, "Z.ai"),
        ("openrouter .env -> unknown", "model:\n  provider: openrouter\nprovider_routing:\n  only:\n    - fireworks\n",
         None, f"OPENROUTER_API_KEY={KEY}\nOPENROUTER_BASE_URL=https://unknown.example/v1\n", "not known"),
        ("competing role env ollama + .env z.ai", "model:\n  provider: ollama-cloud\n",
         {"OLLAMA_BASE_URL": "https://ollama.com/v1"},
         "OLLAMA_BASE_URL=https://api.z.ai/v1\nOLLAMA_API_KEY=dummy\n", "Z.ai"),
        ("successive .env assignments ollama then z.ai", "model:\n  provider: ollama-cloud\n",
         None, "OLLAMA_BASE_URL=https://ollama.com/v1\nOLLAMA_BASE_URL=https://api.z.ai/v1\nOLLAMA_API_KEY=dummy\n", "Z.ai"),
        ("successive .env assignments ollama then unknown", "model:\n  provider: ollama-cloud\n",
         None, "OLLAMA_BASE_URL=https://ollama.com/v1\nOLLAMA_BASE_URL=https://unknown.example/v1\n", "not known"),
        ("single-quoted .env key -> z.ai", "model:\n  provider: ollama-cloud\n",
         None, "'OLLAMA_BASE_URL'=https://api.z.ai/v1\nOLLAMA_API_KEY=dummy\n", "Z.ai"),
        ("tab after export in .env -> z.ai", "model:\n  provider: ollama-cloud\n",
         None, "export\tOLLAMA_BASE_URL=https://api.z.ai/v1\nOLLAMA_API_KEY=dummy\n", "Z.ai"),
        ("dotenv variable interpolation fails closed", "model:\n  provider: ollama-cloud\n",
         None, "H=https://api.z.ai/v1\nOLLAMA_BASE_URL=${H}\n", "not known"),
        ("multiline/unclosed quote in .env fails closed", "model:\n  provider: ollama-cloud\n",
         None, 'OLLAMA_BASE_URL="https://api.z.ai/v1\n"\n', "not known"),
    ):
        why = check_refusal(yaml_text, dotenv=dotenv_override, env=env_override)
        check(why and needle in why, f"{label} must be refused ({needle!r}): {why!r}")

    # Comma / character injection in provider_routing.only is refused at policy, command-build, wrapper, and HTTP layers.
    for bad in ("deepinfra/fp8,z-ai", "fireworks, z-ai", "fireworks;z-ai", "deepinfra/fp8/extra"):
        why = check_refusal(f"model:\n  provider: openrouter\nprovider_routing:\n  only:\n    - {bad!r}\n")
        check("not a valid provider slug" in why, f"bad slug {bad!r} refused by policy: {why!r}")
        for fn in (lambda b=bad: hermes_data_policy.pane_command("main", ["hermes"], only=(b,)),
                   lambda b=bad: hermes_data_policy.carried(
                       Request("POST", "https://openrouter.ai/api/v1/chat/completions", content=b'{"model":"x"}'),
                       Request, only=(b,))):
            try:
                fn()
                check(False, f"bad slug {bad!r} should raise Refusal")
            except hermes_data_policy.Refusal as exc:
                check("not a valid provider slug" in str(exc), exc)

    # Multi-entry provider_routing.only: accepted by policy, emitted as repeatable --only flags, enforced on httpx POST.
    valid_yaml = "model:\n  provider: openrouter\nprovider_routing:\n  only:\n    - friendli/fp8\n    - nebius\n"
    check(check_refusal(valid_yaml) == "", "multi-entry western only list allowed")
    sessions = home / ".local/state/demo/sessions"
    role = _role(tmp, model="qwen/qwen3-coder")
    private = team_launcher.hermes_home_for_role(role, session_dir=sessions)
    private.mkdir(parents=True)
    (private / "config.yaml").write_text(valid_yaml)
    (private / ".env").write_text(f"OPENROUTER_API_KEY={KEY}\n")
    commercial(records, "demo", answered(or_account))
    cmd = role_command.cli_command_for_role(role, session_dir=sessions)
    only_pairs = [(cmd[i], cmd[i + 1]) for i in range(len(cmd) - 1) if cmd[i] == "--only"]
    check(only_pairs == [("--only", "friendli/fp8"), ("--only", "nebius")],
          f"repeatable --only flags without comma-joining: {cmd}")

    lib, bin_dir = tmp / "lib", tmp / "bin"
    lib.mkdir()
    bin_dir.mkdir()
    (lib / "httpx.py").write_text(FAKE_HTTPX)
    script = lib / "hermes"
    script.write_text(FAKE_HERMES % sys.executable)
    script.chmod(0o755)
    (bin_dir / "hermes").write_text(f'#!/usr/bin/env bash\nunset PYTHONPATH\nexec {script} "$@"\n')
    (bin_dir / "hermes").chmod(0o755)
    env = {"HOME": str(home), "PATH": f"{bin_dir}:/usr/bin:/bin", "RECORD": str(tmp / "record")}

    # Direct wrapper invocation with comma-injected --only is refused before Hermes runs.
    raw_bad = [sys.executable, "-I", str(Path(hermes_data_policy.__file__).resolve()),
               "check", "--role", "main", "--only", "friendli/fp8,z-ai", "--", "hermes"]
    done, sent = _run_hermes(raw_bad, env)
    check(done.returncode == 1 and "not a valid provider slug" in done.stderr and not sent,
          f"comma-injected --only refused by wrapper: {done}")

    # Valid repeatable --only enforces exact list on every OpenRouter POST (including after relaunch).
    argv = hermes_data_policy.pane_command("main", ["hermes", "--relaunch"],
                                           only=("friendli/fp8", "nebius"), python=sys.executable)
    done, sent = _run_hermes(argv, env)
    want = {"data_collection": "deny", "only": ["friendli/fp8", "nebius"]}
    check(done.returncode == 0 and [(r["host"], r["provider"]) for r in sent] == [
        ("openrouter.ai", want), ("openrouter.ai", want), ("api.example.com", None)] * 2,
          f"repeatable --only enforced across relaunch: {sent} {done.stderr}")


def test_forwarding_hosts_refused_with_confirmed_accounts(records: Records, tmp: Path) -> None:
    """Forwarding/proxy/decentralized hosts are refused on a commercial project even when the account is confirmed,
    both as a direct host (by provider name and by URL) and inside OpenRouter's provider_routing.only."""
    forwarding_hosts = (
        (("nous", "nous-portal", "nousresearch"), ("https://inference-api.nousresearch.com/v1",), "nousresearch.com", "Nous Research"),
        (("huggingface", "hf", "hugging-face", "huggingface-hub"), ("https://router.huggingface.co/v1",), "huggingface.co", "Hugging Face"),
        (("chutes",), ("https://llm.chutes.ai/v1",), "chutes.ai", "Chutes"),
        (("venice",), ("https://api.venice.ai/api/v1",), "venice.ai", "Venice"),
        (("perplexity",), ("https://api.perplexity.ai",), "perplexity.ai", "Perplexity"),
        (("arcee", "arcee-ai", "arceeai"), ("https://models.arcee.ai/v1",), "arcee.ai", "Arcee AI"),
        (("hyperbolic",), ("https://api.hyperbolic.xyz/v1",), "hyperbolic.xyz", "Hyperbolic"),
        (("parasail",), ("https://api.parasail.io/v1",), "parasail.io", "Parasail"),
        (("together", "together-ai"), ("https://api.together.xyz/v1", "https://api.together.ai/v1"), "together.xyz", "Together AI"),
        (("deepinfra",), ("https://api.deepinfra.com/v1",), "deepinfra.com", "DeepInfra"),
        (("fireworks", "fireworks-ai"), ("https://api.fireworks.ai/inference/v1",), "fireworks.ai", "Fireworks AI"),
        (("ai21",), ("https://api.ai21.com/studio/v1",), "ai21.com", "AI21 Labs"),
    )
    for slugs, urls, domain, company in forwarding_hosts:
        home = tmp / slugs[0]
        # 1. Direct Hermes host by every provider name/alias, with a confirmed account (training rule satisfied).
        for slug in slugs:
            by_name = home / f"by-name-{slug}"
            by_name.mkdir(parents=True)
            (by_name / "config.yaml").write_text(f"model:\n  provider: {slug}\n")
            found_name = tp.accounts("hermes", home=by_name, hermes_home=by_name, env={})
            check(bool(found_name), f"{slug}: expected discovered account by provider name")
            confirmed_name = tuple(tp.Account(a.service, fingerprint="c" * 32, host=a.host) for a in found_name)
            commercial(records, "demo", *(answered(a) for a in confirmed_name))
            pol = model_policy.read_policy("demo")
            check(all(tp.unsettled(a, model_policy.confirmed_accounts(), "demo") == "" for a in confirmed_name),
                  f"{slug}: account must be confirmed for training rule")
            why_name = model_policy.refusal(pol, "hermes", "z-ai/glm-5.4", accounts=lambda f=confirmed_name: f)
            check("passes requests on" in why_name and "Switchyard cannot limit to whom" in why_name and company in why_name,
                  f"{slug} by provider name must be refused as forwarding: {why_name}")

        # 2. Direct Hermes host by address (base_url), with a confirmed account, plus claude-glm endpoint.
        for idx, url in enumerate(urls):
            by_url = home / f"by-url-{idx}"
            by_url.mkdir(parents=True)
            (by_url / "config.yaml").write_text(f"model:\n  provider: custom\n  base_url: {url}\n")
            found_url = tp.accounts("hermes", home=by_url, hermes_home=by_url, env={})
            check(bool(found_url), f"{url}: expected discovered account by URL")
            confirmed_url = tuple(tp.Account(a.service, fingerprint="d" * 32, host=a.host) for a in found_url)
            commercial(records, "demo", *(answered(a) for a in confirmed_url))
            pol = model_policy.read_policy("demo")
            check(all(tp.unsettled(a, model_policy.confirmed_accounts(), "demo") == "" for a in confirmed_url),
                  f"{url}: account must be confirmed for training rule")
            why_url = model_policy.refusal(pol, "hermes", "z-ai/glm-5.4", accounts=lambda f=confirmed_url: f)
            check("passes requests on" in why_url and "Switchyard cannot limit to whom" in why_url and company in why_url,
                  f"{url} by URL must be refused as forwarding: {why_url}")
            why_cg = model_policy.refusal(pol, "claude-glm", "glm-5.4", endpoint=url)
            check("passes requests on" in why_cg and "Switchyard cannot limit to whom" in why_cg and company in why_cg,
                  f"{url} on claude-glm must be refused as forwarding: {why_cg}")

        # 3. OpenRouter provider_routing.only naming every provider slug/alias and domain, with OpenRouter confirmed.
        for idx, only_entry in enumerate((*slugs, domain)):
            or_dir = home / f"only-{idx}"
            or_dir.mkdir(parents=True)
            (or_dir / "config.yaml").write_text(
                f"model:\n  provider: openrouter\nprovider_routing:\n  only:\n    - {only_entry}\n"
            )
            (or_dir / ".env").write_text(f"OPENROUTER_API_KEY={KEY}\n")
            found_or = tp.accounts("hermes", home=or_dir, hermes_home=or_dir, env={})
            commercial(records, "demo", *(answered(a) for a in found_or if a.fingerprint))
            pol = model_policy.read_policy("demo")
            why_or = model_policy.refusal(pol, "hermes", "z-ai/glm-5.4", accounts=lambda f=found_or: f)
            check("passes requests on" in why_or and "Switchyard cannot limit to whom" in why_or and company in why_or,
                  f"OpenRouter only=[{only_entry}] must be refused as forwarding: {why_or}")

    # Nous Portal service fallback (empty account.host) is also refused even when confirmed.
    nous_acct = tp.Account(tp.NOUS, fingerprint="b" * 32, host="")
    commercial(records, "demo", answered(nous_acct))
    why_fb = model_policy.refusal(model_policy.read_policy("demo"), "hermes", "z-ai/glm-5.4", accounts=lambda: (nous_acct,))
    check("passes requests on" in why_fb and "Switchyard cannot limit to whom" in why_fb,
          f"NOUS service fallback must be refused as forwarding: {why_fb}")
    # US-only Fireworks endpoint is allowed with a confirmed account; rented cloud VMs/functions are refused as unknown.
    fw_us = tp.Account(tp.Service("Fireworks AI (US)", ""), fingerprint="e" * 32, host="https://us.api.fireworks.ai/inference/v1")
    commercial(records, "demo", answered(fw_us))
    check(model_policy.refusal(model_policy.read_policy("demo"), "hermes", "z-ai/glm-5.4", accounts=lambda: (fw_us,)) == "",
          "us.api.fireworks.ai must be allowed with confirmed account")
    for idx, rented in enumerate(("https://ec2-3-1-2-3.ap-east-1.compute.amazonaws.com/v1",
                                  "https://box.eastus.cloudapp.azure.com/v1",
                                  "https://vps-1234.vps.ovh.net/v1",
                                  "https://x.functions.fnc.fr-par.scw.cloud/v1")):
        r_dir = tmp / f"rented-{idx}"
        r_dir.mkdir()
        (r_dir / "config.yaml").write_text(f"model:\n  provider: custom\n  base_url: {rented}\n")
        found_r = tuple(tp.Account(a.service, fingerprint="f" * 32, host=a.host)
                        for a in tp.accounts("hermes", home=r_dir, hermes_home=r_dir, env={}))
        commercial(records, "demo", *(answered(a) for a in found_r))
        check("is not known" in model_policy.refusal(model_policy.read_policy("demo"), "hermes", "z-ai/glm-5.4",
                                                     accounts=lambda f=found_r: f), f"rented host refused: {rented}")


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="syrd1097-") as raw:
        tmp = Path(raw)
        records = Records(tmp)
        commercial(records, "demo")
        for test, args in ((test_whose_account_each_cli_is_on, ()), (test_codex_is_found_where_a_start_finds_it, ()),
                           (test_only_the_owner_reads_and_runs_what_is_the_owners, ()),
                           (test_each_answer_at_a_start, (records,)),
                           (test_the_other_starts_say_whose_account_it_is, (records,)),
                           (test_accounts_this_caller_may_not_look_at, (records,)),
                           (test_a_change_of_role_and_a_switch, (records,)), (test_the_user_is_asked, (records,)),
                           (test_a_commercial_projects_hermes, (records,)),
                           (test_hermes_yaml_host_and_only_enforcement, (records,)),
                           (test_forwarding_hosts_refused_with_confirmed_accounts, (records,)),
                           (test_the_installed_hermes, ())):
            place = tmp / test.__name__
            place.mkdir()
            test(*args, place)
        test_the_model_list_counts_free_offers()
        test_what_a_request_carries()
    print(f"OK: SYRD-1097 training check suite ({CHECKS} checks passed)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
