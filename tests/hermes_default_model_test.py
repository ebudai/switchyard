#!/usr/bin/env python3
"""SYRD-1141: a Hermes role that names no model cannot start to spend money on OpenRouter without anyone agreeing.

* what the account's Hermes default is, read as the installed Hermes reads its config.yaml;
* `set-role-runtime`, run for real but for the board and the process start: a free default becomes the role's model; a
  paid or unreadable one needs a yes, or the flag where nobody can be asked; a local model, another provider and a named
  model are as before;
* `switchyard new`, through its sign-in phase: the same, before any role starts;
* a role already configured this way: its start says it once, changes and stops nothing, and its registration -- the
  real script, then a real board -- tells the Director once.

That a role which took the free default sends no request for another model, helper tasks included, is shown with the
installed Hermes in `hermes_openrouter_test.py` (`adopted`).
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import socket
import subprocess
import fixture_processes  # SYRD-1252: the stand-ins are started through it
import sys
import tempfile
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator
from unittest import mock

sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tests"), str(ROOT)]

import role_model_repair_test as repair  # noqa: E402
from role_runtime_test import FakeBoard, _idle_state, _ready  # noqa: E402
from scripts import role_runtime, runtime_handover, team_launcher  # noqa: E402
from scripts.ticket_board import model_policy  # noqa: E402

FREE, PAID = "z-ai/glm-5.3:free", "anthropic/claude-opus-4"
FLAG = "--allow-paid-openrouter"
#: The start is stood in for, so there is no worker to watch for its first seconds.
SETTLED = runtime_handover.RuntimeHandover(settle_seconds=0.0)
CHECKS = 0


def check(cond: object, detail: object) -> None:
    global CHECKS
    CHECKS += 1
    if not cond:
        raise AssertionError(f"FAILED CHECK: {detail}")


def setup(default: str = "", provider: str = "openrouter", **more: str) -> str:
    """A Hermes config.yaml, its helpers left to choose for themselves."""
    return json.dumps({"model": {"default": default, "provider": provider, **more},
                       "auxiliary": {"compression": {"provider": "auto"}}})


HERE, AWAY, OPENROUTER = "http://127.0.0.1:1/v1", "https://llm.example.net/v1", "https://openrouter.ai/api/v1"


def own(provider: str, address: str, *, listed: bool = True, name: str = "") -> str:
    """A setup on a provider it describes itself, in the older list or the newer section."""
    name = name or provider.removeprefix("custom:")
    entry = {"base_url": address, "key_env": "OPENROUTER_API_KEY"}
    return json.dumps({"model": {"default": PAID, "provider": provider},
                       **({"custom_providers": [{"name": name, **entry}]} if listed else {"providers": {name: entry}})})


@contextlib.contextmanager
def commercial(value: bool | None) -> Iterator[None]:
    """Root's record of the project `porter`; None: it records nothing."""
    with tempfile.TemporaryDirectory(prefix="s1141p.") as raw:
        if value is not None:
            record = Path(raw) / "porter.json"
            record.write_text(json.dumps({"commercial": {"value": value}}), encoding="utf-8")
            record.chmod(0o600)
        with mock.patch.object(model_policy, "REGISTRY_DIR", Path(raw)), \
                mock.patch.object(model_policy, "TRUSTED_OWNER_UIDS", frozenset({0, os.getuid()})):
            yield


# -- what the default is --------------------------------------------------------------------------------------------


def test_what_the_default_is() -> None:
    from scripts import hermes_default_model as default_model

    for text, kind, model in (
            (setup(FREE), "free", FREE), (setup(PAID), "paid", PAID), (setup("openrouter/free"), "paid", "openrouter/free"),
            (f"model: {FREE}\n", "free", FREE), (json.dumps({"model": {"model": PAID}}), "paid", PAID),
            (setup(PAID, "auto"), "paid", PAID), (setup(PAID, ""), "paid", PAID),
            (setup(PAID, "custom", base_url="https://openrouter.ai/api/v1"), "paid", PAID),
            # Hermes goes to OpenRouter when told so, whatever address stands beside it.
            (setup(PAID, "openrouter", base_url="http://127.0.0.1:1/v1"), "paid", PAID),
            (setup(PAID, "nous"), "other", ""), (setup("qwen", "custom", base_url="http://127.0.0.1:1/v1"), "other", ""),
            (setup("qwen", "auto", base_url="http://localhost:11434/v1"), "other", ""),
            (json.dumps({"model": FREE, "provider": "nous"}), "other", ""),  # Hermes reads the old top-level key too
            # With no provider named, Hermes takes the OpenRouter key and leaves the address alone.
            (json.dumps({"model": {"default": "qwen"}, "base_url": HERE}), "paid", "qwen"), (setup(FREE, "", base_url=HERE), "free", FREE),
            (setup(PAID, "custom"), "paid", PAID), (setup(PAID, "ollama"), "paid", PAID),
            (own("custom:orpaid", OPENROUTER), "paid", PAID), (own("orpaid", OPENROUTER), "paid", PAID),
            (own("Or Paid", OPENROUTER, listed=False, name="or-paid"), "paid", PAID), (own("mine", HERE), "other", ""),
            (own("custom:mine", HERE, listed=False), "other", ""), (own("mine", "${MYURL}"), "unknown", ""),
            (setup(PAID, "${MYPROV}"), "unknown", ""), (setup(PAID, "custom", base_url="${MYURL}"), "unknown", ""),
            (setup(PAID, "", base_url="${MYURL}"), "unknown", ""), (setup(PAID, "nobody-knows"), "unknown", ""),
            (setup(PAID, "anthropic", base_url=OPENROUTER), "unknown", ""), (setup("claude", "anthropic"), "other", ""),
            (None, "unknown", ""), ("", "unknown", ""), ("model: [", "unknown", ""), ("- a\n", "unknown", ""),
            (setup(""), "unknown", ""), (setup("${HERMES_CHOICE}"), "unknown", ""), (setup("a b"), "unknown", "")):
        found = default_model.classify(text)
        check((found.kind, found.model) == (kind, model), f"{text!r} is {kind} {model!r}: {found}")
        check(bool(found.why) is (kind == "unknown"), f"and says why where it is not known: {found}")
    for provider, text, kind in (("nous", setup(PAID), "other"), ("openrouter", setup(PAID, "nous"), "paid"),
                                 ("custom", setup("qwen", "", base_url=HERE), "other"), ("custom", setup("qwen", "", base_url=AWAY), "paid"),
                                 ("auto", setup("qwen", "", base_url=HERE), "paid")):
        found = default_model.classify(text, provider=provider)
        check(found.kind == kind, f"--provider {provider} among the role's arguments, on {text}: {found}")


#: Hermes's own resolver, each case in a process of its own; keys for a few providers, none real, and no network.
RESOLVE = r"""
import json, os, sys
from pathlib import Path
from hermes_cli import auth, runtime_provider
from providers import list_providers
base, cases = Path(sys.argv[1]), json.loads(sys.stdin.read())
def told(number, call):
    read, write = os.pipe()
    if not os.fork():
        home = base / str(number)
        os.environ["HERMES_HOME"] = str(home)
        try:
            answer = call()
        except BaseException as problem:
            answer = f"refused: {problem}"
        os.write(write, str(answer).encode()[:4000])
        os._exit(0)
    os.close(write)
    with os.fdopen(read) as stream:
        answer = stream.read()
    os.wait()
    return answer
names = set(auth.PROVIDER_REGISTRY) | {n for p in list_providers() for n in (p.name, *p.aliases)} | set(sys.argv[2:])
print("RESOLVED " + json.dumps({
    "cases": [told(n, lambda: runtime_provider.resolve_runtime_provider(requested=asked or None)["base_url"])
              for n, (asked, _text) in enumerate(cases)],
    "names": {name: told("none", lambda: auth.resolve_provider(name)) for name in sorted(names)}}))
"""


def test_it_reads_a_setup_as_the_installed_hermes_does() -> None:
    from hermes_local_profile_test import HERMES_PYTHON
    from scripts import hermes_provider as rule

    if not HERMES_PYTHON.exists() or shutil.which("unshare") is None:
        print(f"hermes_default_model_test: {HERMES_PYTHON} is not installed here; the check against it is SKIPPED")
        return
    entries: list[dict[str, Any]] = [{}]
    for address in (HERE, AWAY, OPENROUTER, "${MYURL}"):
        entries += [{"custom_providers": [{"name": "Mine Own", "base_url": address, "api_key": "sk-x"}]},
                    {"providers": {"mine-own": {"api": address, "api_key": "sk-x"}}},
                    {"providers": {"another": {"name": "Mine Own", "url": address}, "ollama": {"base_url": address}}}]
    entries += [{"providers": {"mine-own": {"request_timeout_seconds": 5}}}, {"custom_providers": {"name": "mine-own", "base_url": HERE}},
                {"custom_providers": [{"name": "${MYNAME}", "base_url": OPENROUTER}]}]
    cases = []
    for asked in ("", "custom", "openrouter", "auto"):
        for provider in ("", "auto", "AUTO", "openrouter", "or", "custom", "local", "ollama", "vllm", "mine-own", "custom:mine-own",
                         "anthropic", "deepseek", "nobody-knows", "${MYPROV}"):
            for address in ("", HERE, AWAY, OPENROUTER, "${MYURL}"):
                for more in entries if not asked else entries[:1]:
                    model = {"default": PAID, **({"provider": provider} if provider else {}), **({"base_url": address} if address else {})}
                    cases.append((asked, json.dumps({"model": model, **more})))
    cases += [("", json.dumps({"model": PAID, "provider": provider, "base_url": HERE})) for provider in ("", "auto", "custom")]
    with tempfile.TemporaryDirectory(prefix="s1141h.") as raw:
        for number, (_asked, text) in enumerate([*cases, ("", "{}")]):
            home = Path(raw) / (str(number) if number < len(cases) else "none")
            home.mkdir()
            (home / "config.yaml").write_text(text)
        done = subprocess.run(
            ["unshare", "-rn", str(HERMES_PYTHON), "-I", "-B", "-c", RESOLVE, raw, *rule.OTHERS, *rule.OWN_ADDRESS], input=json.dumps(cases),
            capture_output=True, text=True,
            env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": raw, "HERMES_HOME": f"{raw}/none", "OPENROUTER_API_KEY": "sk-or-v1-FAKEKEY0123456789",
                 "ANTHROPIC_API_KEY": "sk-ant-FAKEKEY0123456789", "DEEPSEEK_API_KEY": "sk-FAKEKEY0123456789",
                 "MYPROV": "openrouter", "MYURL": OPENROUTER, "MYNAME": "mine-own"})
    line = next((line for line in done.stdout.splitlines() if line.startswith("RESOLVED ")), "")
    check(done.returncode == 0 and line, f"the installed Hermes answered: {done.stderr[-1500:]}")
    found = json.loads(line.removeprefix("RESOLVED "))
    there = 0
    for (asked, text), address in zip(cases, found["cases"], strict=True):
        ours = rule.destination(json.loads(text), provider=asked)
        address = "" if address.startswith("refused") else address
        there += "openrouter.ai" in address
        check("openrouter.ai" not in address or ours != rule.ELSEWHERE, f"--provider {asked!r} {text} goes to {address}, and is {ours}")
        # And no more is taken for OpenRouter than is so.
        check(ours != rule.OPENROUTER or not address or "openrouter.ai" in address, f"--provider {asked!r} {text} is {ours}, and goes to {address}")
    check(300 < there < len(cases), f"cases of both kinds: {there} of {len(cases)}")
    for name, kind in found["names"].items():
        kinds = {"custom": rule.OWN_ADDRESS, "openrouter": {"openrouter", "or"}}
        check(name in kinds[kind] if kind in kinds else name not in rule.OWN_ADDRESS, f"{name} is {kind} to Hermes")
        check(name not in rule.OTHERS or kind not in kinds and not kind.startswith("refused"), f"{name} is another provider: {kind}")


# -- set-role-runtime -----------------------------------------------------------------------------------------------


class Runner(repair.RuntimeRunner):
    """The tmux stand-in, whose `cat` answers with the owner's Hermes setup (None: there is none to read)."""

    def __init__(self, text: str | None) -> None:
        super().__init__()
        self.text, self.read = text, []

    def __call__(self, args: Any, **kwargs: Any) -> Any:
        argv = [str(word) for word in args]
        if "cat" in argv and argv[-1].endswith(".hermes/config.yaml"):
            self.read.append(argv)
            return subprocess.CompletedProcess(argv, 1 if self.text is None else 0, self.text or "", "")
        return super().__call__(args, **kwargs)


class Tenant:
    def __init__(self, root: Path, *, cli: str = "hermes", model: str = "", **entry: Any) -> None:
        self.path = repair._write_tenant(root, model=model, cli=cli)
        self.home = root / repair.OWNER
        raw = json.loads(self.path.read_text())
        raw["session_dir"] = str(self.home / ".local/state/porter-ticket-board/pane-sessions")
        raw["roles"][0].update(entry)
        self.path.write_text(json.dumps(raw), encoding="utf-8")
        _idle_state(self.path, "porter-audit:0.0")
        self.board = FakeBoard()
        next(role for role in self.board.document["roles"] if role["name"] == "audit")["runtime"] = cli

    def config(self) -> Any:
        return team_launcher.load_project_config("porter", self.path)

    def model(self) -> str | None:
        return repair._model_in(self.path)

    def note(self) -> dict[str, Any] | None:
        from scripts.ticket_board import hermes_default_note

        config = self.config()
        found = hermes_default_note.path("porter-audit:0.0", team_launcher.role_session_dir(config, config.roles[0]))
        return (json.loads(found.read_text()) or None) if found.exists() else None

    def write_note(self, content: dict[str, Any]) -> None:
        from scripts.ticket_board import hermes_default_note

        hermes_default_note.write("porter-audit:0.0", team_launcher.role_session_dir(self.config(), self.config().roles[0]), content)

    def switch(self, text: str | None, *answers: str, terminal: bool = False, **how: Any) -> SimpleNamespace:
        """The command, on an account whose Hermes setup is `text`; `answers` are typed in order."""
        said: list[str] = []
        prompts: list[str] = []
        left = list(answers)

        def typed(prompt: str) -> str:
            prompts.append(prompt)
            if not left:
                raise EOFError
            return left.pop(0)

        runner, before = Runner(text), self.path.read_text()
        how = {"runtime": "hermes", **how}
        try:
            with mock.patch.object(role_runtime, "_readiness_blockers", _ready), \
                    mock.patch.object(role_runtime, "RuntimeHandover", lambda: SETTLED):
                code = repair._repair(self.path, board=self.board, runner=runner, interactive=terminal, input_func=typed,
                                      print_func=said.append, **how)
        except SystemExit as stop:
            code = 1
            said.append(str(stop))
        return SimpleNamespace(code=code, said="\n".join(said), prompts=prompts, read=runner.read,
                               started="porter-audit" in runner.sessions_started(), changed=self.path.read_text() != before)


@contextlib.contextmanager
def tenants() -> Iterator[Any]:
    with tempfile.TemporaryDirectory(prefix="s1141.") as raw:
        count = iter(range(1000))

        def make(**entry: Any) -> Tenant:
            root = Path(raw) / str(next(count))
            root.mkdir()
            return Tenant(root, **entry)
        yield make


def test_a_switch_with_nobody_to_ask() -> None:
    """First what main did: it started the role on whatever the account's setup names."""
    with commercial(False), tenants() as make:
        for text, said in ((setup(PAID), PAID), (None, "could not be read"), (setup(""), "does not name")):
            for how in ({"cli": "claude"}, {}):  # from another runtime, and a role that is so already
                tenant = make(**how)
                done = tenant.switch(text)
                check(done.code == 1 and not done.started and not done.changed and done.prompts == [],
                      f"{text!r}, nobody to ask: refused, nothing changed: {done}")
                check("can spend money on OpenRouter" in done.said and said in done.said and FLAG in done.said
                      and "--model" in done.said, f"it says so plainly, and names the flag: {done.said}")
            tenant = make(cli="claude")
            done = tenant.switch(text, allow_paid_openrouter=True)
            check(done.code == 0 and done.started and not tenant.model() and "can spend money" in done.said,
                  f"with the flag it runs, and is still told: {done}")
            check(tenant.note()["accepted"] is True, "and the yes is kept")

        tenant = make(cli="claude")
        done = tenant.switch(setup(FREE))
        check(done.code == 0 and done.started and tenant.model() == FREE, f"a free default is the role's model: {done}")
        check(f"audit takes {FREE}, the default of the account's Hermes setup" in done.said and tenant.note() is None
              and "spend" not in done.said, f"and it says so: {done.said}")
        check([argv[-1] for argv in done.read] == [str(tenant.home / ".hermes/config.yaml")]
              and done.read[0][:3] == ["sudo", "-u", repair.OWNER], f"read once, as the project's account: {done.read}")


def test_a_switch_at_a_terminal() -> None:
    with commercial(False), tenants() as make:
        for text in (setup(PAID), None):
            for answers, runs in ((("y",), True), (("yes",), True), (("",), False), (("n",), False), ((), False)):
                tenant = make(cli="claude")
                done = tenant.switch(text, *answers, terminal=True, model="")
                check(len(done.prompts) == 1 and "spend money on OpenRouter?" in done.prompts[0] and "[y/N]" in done.prompts[0],
                      f"asked once, and no is the default: {done.prompts}")
                check((done.code == 0, done.started, done.changed) == (runs, runs, runs), f"{answers}: runs {runs}: {done}")
        # The same default is not asked about again; another one is.
        tenant = make()
        tenant.switch(setup(PAID), "y", terminal=True, model="")
        check(tenant.switch(setup(PAID)).code == 0, "a yes stands for that default")
        check(tenant.switch(setup("openai/gpt-5")).code == 1, "and not for another")
        check(tenant.switch(None).code == 1, "nor for one that cannot be read")

        # Through the list's own "Name no model" (SYRD-1096).
        with mock.patch("scripts.model_menu._public_openrouter_models",
                        return_value=json.dumps({"data": [{"id": PAID, "supported_parameters": ["tools"]}]})):
            tenant = make(cli="claude")
            done = tenant.switch(setup(FREE), "k", terminal=True)
            check(done.code == 0 and tenant.model() == FREE, f"naming no model takes the free default: {done}")
            tenant = make(cli="claude")
            done = tenant.switch(setup(PAID), "k", "n", terminal=True)
            check(done.code == 1 and not done.changed and len(done.prompts) == 2, f"or asks about the paid one: {done}")


def test_what_a_switch_leaves_as_it_was() -> None:
    with commercial(False), tenants() as make:
        for text in (setup(PAID, "nous"), setup("qwen", "custom", base_url="http://127.0.0.1:1/v1")):
            tenant = make(cli="claude")
            done = tenant.switch(text)
            check(done.code == 0 and done.started and not tenant.model() and "OpenRouter" not in done.said,
                  f"another provider, a local model: {done}")
        for model in (FREE, PAID):
            tenant = make(cli="claude")
            done = tenant.switch(None, model=model)
            check(done.code == 0 and tenant.model() == model and done.read == [], f"a named model is the person's: {done}")
        tenant = make(model=PAID)
        done = tenant.switch(None)
        check(done.code == 0 and done.read == [], f"and so is the one a role has: {done}")
        tenant = make(cli=["hermes"], extra_args=["-m", PAID])
        check(tenant.switch(None).read == [], "or its arguments name")
        tenant = make()
        done = tenant.switch(None, runtime="codex")
        check(done.code == 0 and done.read == [], f"a role that leaves Hermes: {done}")

        # Only a level given: the role has no model all the same.
        tenant = make()
        done = tenant.switch(setup(FREE), effort="high")
        check(done.code == 0 and tenant.model() == FREE, f"with --effort alone the free default is taken too: {done}")

        for text, code, words in ((setup(FREE), 0, f"audit would take {FREE}"), (setup(PAID), 1, "can spend money")):
            tenant = make(cli="claude")
            done = tenant.switch(text, dry_run=True)
            check(done.code == code and words in done.said and not done.changed and tenant.note() is None, f"a dry run: {done}")
        tenant = make(cli="claude")
        check(tenant.switch(setup(PAID), dry_run=True, allow_paid_openrouter=True).code == 0 and tenant.note() is None,
              "which keeps no yes")

    import hermes_local_profile_test as local_profile_test
    from scripts import hermes_local_profile

    with commercial(False), tenants() as make:
        # A role that leaves the local model service without naming a model.
        for text, code, model in ((setup(PAID), 1, None), (setup(FREE), 0, FREE)):
            local = local_profile_test.profile(18099)
            tenant = make(model=local.model, hermes_local=local.entry())
            done = tenant.switch(text, local=False, model="")
            check(done.code == code and ("can spend money" in done.said) is bool(code) and len(done.read) == 1
                  and (tenant.model() or None) == (local.model if code else model), f"off the local model service: {done}")
        # What a role was started with on another runtime names no model of Hermes's.
        tenant = make(cli="claude", extra_args=["--model", "claude-opus-5-6"])
        done = tenant.switch(setup(PAID))
        check(done.code == 1 and "can spend money" in done.said, f"another runtime's --model in its arguments: {done}")
        # One whose own arguments name a provider would go past the proxy.
        tenant = make(extra_args=["--provider", "openrouter"])
        done = tenant.switch(setup(FREE, "nous"), effort="high")
        check(done.code == 1 and "its arguments name a provider" in done.said and not done.changed, f"free, but not to be held to it: {done}")

        tenant = make()
        config = tenant.config()
        profile = hermes_local_profile.LocalProfile.__new__(hermes_local_profile.LocalProfile)
        local = replace(config.roles[0], hermes_local=profile)
        from scripts import hermes_default_model as default_model
        check(not default_model.names_no_model(local) and default_model.names_no_model(config.roles[0]),
              "a role on the local model service names its model there")


def test_a_yes_counts_only_for_a_switch_that_goes_ahead() -> None:
    with commercial(False), tenants() as make:
        earlier = {"accepted": False, "kind": "paid", "model": PAID, "told": True}
        for before in (None, earlier):
            for who in ("main", ""):  # neither may switch a role
                tenant = make(cli="claude" if before is None else "hermes")
                if before:
                    tenant.write_note(before)
                with mock.patch.object(repair, "DIRECTOR_ENV", {"TICKET_BOARD_CALLER_ROLE": who}):
                    done = tenant.switch(setup(PAID), allow_paid_openrouter=True)
                check(done.code == 1 and "TICKET_BOARD_CALLER_ROLE=director" in done.said and not done.changed, f"{who!r} is refused: {done}")
                check(tenant.note() == before and (before or not list(tenant.home.rglob("*.hermes_default"))),
                      f"and leaves nothing behind: {tenant.note()}")
            tenant = make(cli="claude" if before is None else "hermes")
            if before:
                tenant.write_note(before)
            held = []

            def fails(*_args: Any, **_kwargs: Any) -> int:
                held.append(tenant.note())
                raise RuntimeError("the worker does not start")

            with mock.patch.object(repair, "_fake_start", fails):
                done = tenant.switch(setup(PAID), effort="high", allow_paid_openrouter=True)
            check(done.code == 1 and "does not start" in done.said and not done.changed, f"a switch that is undone: {done}")
            check((held[0] or {}).get("accepted") is True, "the start itself knows of the yes, and does not report it")
            check((tenant.note() or None) == before, f"which goes with the switch: {tenant.note()}")
        tenant = make()
        done = tenant.switch(setup(PAID), allow_paid_openrouter=True)
        check(done.code == 0 and "nothing to change" in done.said and (tenant.note() or {}).get("accepted") is True, f"a role that is so already: {done}")


def test_a_commercial_project() -> None:
    for value in (True, None):
        with commercial(value), tenants() as make:
            tenant = make(cli="claude")
            done = tenant.switch(setup(FREE), allow_paid_openrouter=True)
            check(done.code == 1 and "name the model" in done.said and not done.changed and done.read == [],
                  f"commercial {value}: refused as before, asking nothing: {done}")
    with commercial(None), tenants() as make:  # it may keep a role it has, but not choose a free offer
        tenant = make()
        done = tenant.switch(setup(FREE), effort="high")
        check(done.code == 1 and "It cannot be the role's own model" in done.said and "helper tasks" in done.said
              and not done.changed, f"a free default it may not choose needs the yes: {done}")
        done = tenant.switch(setup(FREE), effort="high", allow_paid_openrouter=True)
        check(done.code == 0 and not tenant.model(), f"with it the role goes on as it was: {done}")


# -- switchyard new -------------------------------------------------------------------------------------------------


def test_switchyard_new() -> None:
    """Its sign-in phase, the provider's own part stood in for."""
    from scripts import new_project_phases, training_accounts

    def new(tenant: Tenant, text: str | None, *answers: str, terminal: bool = True, yes: bool = False,
            allow: bool = False) -> SimpleNamespace:
        said, prompts, left = [], [], list(answers)

        def typed(prompt: str) -> str:
            prompts.append(prompt)
            if not left:
                raise EOFError
            return left.pop(0)

        stages = SimpleNamespace(begin=lambda *a, **k: None)
        nothing = {name: (lambda *a, **k: False) for name in (
            "stop_before_launch_for_missing_owner_clis", "stop_before_launch_for_unauthenticated_providers",
            "stop_before_launch_for_unknown_models")}
        with mock.patch.multiple(team_launcher, run_first_run_auth_phase=lambda *a, **k: None,
                                 confirm_unknown_models_with_owner=lambda config, report, **k: (config, report),
                                 ensure_owner_file=lambda *a, **k: None, role_isolation_gaps=lambda config: [],
                                 _owner_project_git_runner=lambda **k: None, **nothing), \
                mock.patch.object(training_accounts, "ask_for_new", lambda *a, **k: None):
            done = new_project_phases._run_new_project_sign_in(
                home_base=tenant.home, euid_getter=lambda: 1, input_func=typed, print_func=said.append, interactive=terminal,
                yes=yes, allow_paid_openrouter=allow, first_run_runner=None, owner_user=repair.OWNER, project_dir=tenant.home, resolved_slug="porter",
                runner=Runner(text), stages=stages, config=tenant.config(), config_path=tenant.path)
        return SimpleNamespace(starts=done != 1, said="\n".join(said), prompts=prompts,
                               model="" if done == 1 else done.config.roles[0].model)

    with commercial(False), tenants() as make:
        tenant = make()
        done = new(tenant, setup(FREE), terminal=False)
        check(done.starts and done.model == FREE and tenant.model() == FREE and f"audit takes {FREE}" in done.said,
              f"a free default is the role's model before it starts: {done}")
        for text in (setup(PAID), None):
            tenant = make()
            done = new(tenant, text, "n")
            check(not done.starts and len(done.prompts) == 1 and "audit can spend money on OpenRouter" in done.said,
                  f"asked, and a no starts nothing: {done}")
            check("switchyard set-role-runtime porter audit --cli hermes --model <model>" in done.said
                  and "switchyard porter" in done.said and FLAG in done.said, f"and says how to go on: {done.said}")
            done = new(tenant, text, "y")
            check(done.starts and tenant.note()["accepted"] is True and not tenant.model(), f"a yes starts it: {done}")
            for how in ({"terminal": False}, {"yes": True}):
                done = new(make(), text, **how)
                check(not done.starts and done.prompts == [] and FLAG in done.said, f"{how}: refused, naming the flag: {done}")
                check(new(make(), text, allow=True, **how).starts, "with the flag it starts")
        for how, text in (({}, setup(PAID, "nous")), ({"model": PAID}, None), ({"cli": "claude"}, None)):
            done = new(make(**how), text, terminal=False)
            check(done.starts and "OpenRouter" not in done.said, f"{how}: as before: {done}")

        # Two roles on the same default are one question.
        tenant = make()
        raw = json.loads(tenant.path.read_text())
        raw["roles"].append({**raw["roles"][0], "role": "ops", "slot": 1, "target": "porter-ops:0.0", "tmux_session": "porter-ops",
                             "workdir": str(tenant.home / "ops")})
        tenant.path.write_text(json.dumps(raw))
        done = new(tenant, setup(PAID), "y")
        check(done.starts and len(done.prompts) == 1 and "audit, ops can spend money" in done.said, f"asked once for both: {done}")


def test_the_flag_reaches_the_commands() -> None:
    from scripts import switchyard_dispatch

    entry = SimpleNamespace(config_path=Path("/nowhere"))
    for argv, command in ((["set-role-runtime", "porter", "audit", "--cli", "hermes"], "set_project_role_runtime_command"),
                          (["new", "--slug", "porter"], "switchyard_new_command")):
        for flag in ([], [FLAG]):
            with mock.patch.multiple(team_launcher, _resolve_switchyard_project=lambda *a, **k: entry,
                                     _load_switchyard_project_config_for_command=lambda *a, **k: None,
                                     report_installed_release_version=lambda *a, **k: None), \
                    mock.patch("scripts.archived_copy.refusal", return_value=""), \
                    mock.patch.object(team_launcher, command, return_value=0) as called:
                switchyard_dispatch.switchyard_main([*argv, *flag])
            check(called.call_args.kwargs.get("allow_paid_openrouter", False) is bool(flag), f"{argv[0]} {flag}: {called.call_args}")



# -- a role that is so already --------------------------------------------------------------------------------------


def test_its_start_says_it_once() -> None:
    from hermes_openrouter_test import tenants as hermes_tenants
    from scripts import hermes_local_profile
    from scripts.ticket_board import hermes_default_note as notes

    def start(tenant: Any) -> str:
        said = io.StringIO()
        with contextlib.redirect_stderr(said), mock.patch.object(hermes_local_profile, "account_home", lambda: tenant.home):
            team_launcher.prepare_hermes_home_for_role(tenant.role, session_dir=tenant.store)
        return said.getvalue()

    def due(tenant: Any) -> Any:
        return notes.pending(tenant.role.target, tenant.store)

    with hermes_tenants() as make:
        for shared, kind, model, words in ((setup(FREE), "free", FREE, "helper tasks"), (setup(PAID), "paid", PAID, "not one of"),
                                           ("model: [", "unknown", "", "could not be read")):
            for effort in ("high", ""):  # a config of its own, or the account's
                tenant = make("", shared=shared)
                tenant.role = replace(tenant.role, effort=effort)
                before = (tenant.shared / "config.yaml").read_text()
                said = start(tenant)
                check("app can spend money on OpenRouter" in said and words in said and model in said, f"{kind}: said: {said}")
                check(due(tenant) == {"kind": kind, "model": model}, f"and kept for the Director: {due(tenant)}")
                command = team_launcher.cli_command_for_role(tenant.role, session_dir=tenant.store)
                check("hermes" in command and "-m" not in command and "hermes_openrouter" not in " ".join(command)
                      and (tenant.shared / "config.yaml").read_text() == before, f"it starts as it did: {command}")
                check("spend" not in start(tenant) and due(tenant), "a second start is silent, the Director still to be told")
                notes.told(tenant.role.target, tenant.store)
                check(due(tenant) is None and "spend" not in start(tenant) and due(tenant) is None, "and once told, all is")
        # Another default is another matter; a yes ends it; and what is no longer so is not told.
        (tenant.shared / "config.yaml").write_text(setup("openai/gpt-5"))
        check("openai/gpt-5" in start(tenant) and due(tenant)["model"] == "openai/gpt-5", "a new default is said again")
        notes.write(tenant.role.target, tenant.store, {"kind": "paid", "model": "openai/gpt-5", "accepted": True, "told": False})
        check("spend" not in start(tenant) and due(tenant) is None, "an accepted one is not")
        tenant = make("", shared=setup(PAID))
        start(tenant)
        tenant.role = replace(tenant.role, model=PAID)
        check("spend" not in start(tenant) and due(tenant) is None, "a role given a model since is not reported")
        for model, shared in ((FREE, setup(PAID)), (PAID, setup(PAID)), ("", setup(PAID, "nous")),
                              ("", setup("qwen", "custom", base_url="http://127.0.0.1:1/v1"))):
            tenant = make(model, shared=shared)
            check("spend" not in start(tenant) and due(tenant) is None, f"{model!r} on {shared}: nothing to say")


def register(session_dir: Path, runtime: str, answer: dict[str, Any], status: str = "200 OK") -> tuple[int, Any]:
    """The real `ticket-board-register-runtime` against a stand-in board; what it sent of the note."""
    with tempfile.TemporaryDirectory(prefix="s1141r.", dir="/tmp") as raw, \
            contextlib.closing(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)) as server:
        server.bind(f"{raw}/board.sock")
        server.listen(1)
        bodies: list[dict[str, Any]] = []

        def serve() -> None:
            conn, _ = server.accept()
            with conn, conn.makefile("rb") as stream:
                length = 0
                while (line := stream.readline().strip()):
                    if line.lower().startswith(b"content-length:"):
                        length = int(line.split(b":")[1])
                bodies.append(json.loads(stream.read(length)))
                body = json.dumps(answer).encode()
                conn.sendall(f"HTTP/1.1 {status}\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body)

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        done = subprocess.run(
            [sys.executable, "-B", str(ROOT / "scripts/ticket-board-register-runtime"), "--socket", f"{raw}/board.sock", "--role",
             "app", "--runtime", runtime, "--target", "porter-app:0.0", "--worktree", "/tmp", "--session-dir", str(session_dir),
             "--", "true"], capture_output=True, text=True)
        thread.join(10)
        return done.returncode, bodies[0].get("hermes_default") if bodies else "nothing sent"


def test_its_registration_takes_it_to_the_board() -> None:
    from scripts.ticket_board import hermes_default_note as notes

    with tempfile.TemporaryDirectory(prefix="s1141s.") as raw:
        store, due = Path(raw), {"kind": "paid", "model": PAID}
        notes.write("porter-app:0.0", store, {**due, "accepted": False, "told": False})
        taken = {"role": "app", "hermes_default_noted": True}
        check(register(store, "claude", taken) == (0, None), "a pane on another runtime has nothing to say of Hermes")
        check(register(store, "hermes", {"role": "app"}) == (0, due), "handed to the board")
        check(register(store, "hermes", {"error": "no"}, "403 Forbidden") == (1, due), "and again when that one did not take it")
        check(notes.pending("porter-app:0.0", store) == due, "a board that did not say so has not told the Director")
        check(register(store, "hermes", taken) == (0, due), "until one has")
        check(register(store, "hermes", taken) == (0, None), "and then no more")


def test_the_board_tells_the_director() -> None:
    import psycopg
    import ticket_board_write_api_test as fixture
    from assigned_implementation_queue_test import build_board, workflow
    from scripts.ticket_board.notification_eligibility import NotificationEligibility
    from scripts.ticket_board.local_peer_authority import PeerCredentials
    from scripts.ticket_board.peer_identity import SessionIdentity
    from scripts.ticket_board.server import TicketBoardHandler
    from temporary_cluster import temporary_cluster

    with temporary_cluster(prefix="s1141", shutdown="immediate") as cluster:
        admin = build_board(fixture, cluster, ROOT, "board")
        app = fixture.TicketBoardApp(cluster.root / "frames", cluster.root / "assets", project="pgu", ticket_prefix="PGU",
                                     database_url=fixture.conninfo(cluster.socket_dir, cluster.port, "board", fixture.SERVICE_ROLE))
        document = workflow(ROOT)
        role = next(entry for entry in document["roles"] if entry["name"] == "main")
        role["runtime"] = "hermes"
        app.apply_workflow(document, expected_revision=0, dry_run=False, caller_role="director")
        process = fixture_processes.standin([sys.executable, "-c", "import time; time.sleep(3600)"])
        ticks = int(Path(f"/proc/{process.pid}/stat").read_text().rsplit(")", 1)[1].split()[19])

        def registered(given: Any) -> dict[str, Any]:
            """A new pane's registration, through the board's own handler; its answer."""
            fixture.psql(admin, "DELETE FROM ticket_board.role_runtime_assignments; "
                                "DELETE FROM ticket_board.role_runtime_assignment_history;")
            sent: list[dict[str, Any]] = []
            authority = SimpleNamespace(session_for_peer=lambda _peer: SessionIdentity(process.pid, ticks), session_live=lambda _s: False)
            handler = SimpleNamespace(app=app, role_authority=authority, send_json=sent.append,
                                      require_allowed_peer=lambda: PeerCredentials(pid=process.pid, uid=os.getuid(), gid=os.getgid()))
            payload = {"role": "main", "runtime": "hermes", "target": role.get("target") or "pgu-main:0.0", "worktree": "/tmp/w",
                       "session_dir": "/tmp/s", **({} if given is None else {"hermes_default": given})}
            TicketBoardHandler.handle_register_caller(handler, payload)
            return sent[0]

        def notices() -> list[dict[str, Any]]:
            return json.loads(fixture.psql(admin, "SELECT coalesce(json_agg(json_build_object('message', message, 'to', target_role, "
                                                  "'ticket', ticket_id, 'payload', payload) ORDER BY id), '[]')::text FROM "
                                                  "ticket_board.ticket_notification_queue WHERE payload->>'kind' = 'hermes_default';"))

        try:
            paid = {"kind": "paid", "model": PAID}
            check("hermes_default_noted" not in registered(paid) and notices() == [], "no ticket to hang it on: not told yet")
            fixture.seed_postgres_ticket(admin, "PGU-1", title="PGU-1", state="in_progress", assignee="main", commit_exempt=True)
            check(registered(paid).get("hermes_default_noted") is True, "the board says it has")
            told = notices()
            check(len(told) == 1 and told[0]["to"] == "director" and told[0]["ticket"] == "PGU-1"
                  and told[0]["message"].startswith("main can spend money on OpenRouter") and PAID in told[0]["message"]
                  and f"{FLAG}`" in told[0]["message"] and "Ask the User" in told[0]["message"]
                  and "Nothing was changed or stopped." in told[0]["message"], f"the Director is told: {told}")
            with psycopg.connect(admin) as conn:
                listener = NotificationEligibility(logger=None, ledger=None, workflow=lambda: None, decode_text=str)
                check(listener._notification_is_current(conn, "PGU-1", "director", json.dumps(told[0]["payload"])),
                      "and the listener delivers it")
                check(not listener._notification_is_current(conn, "PGU-1", "main", json.dumps(told[0]["payload"])),
                      "to nobody else")
            registered(paid)
            check(len(notices()) == 1, "the same one twice is one notice")
            for given, words in (({"kind": "free", "model": FREE}, f"--cli hermes --model {FREE}`"),
                                 ({"kind": "unknown", "model": ""}, "could not be made out")):
                check(registered(given).get("hermes_default_noted") is True and words in notices()[-1]["message"], notices()[-1])
            before = len(notices())
            for bad in ({"kind": "paid", "model": "a b"}, {"kind": "paid", "model": "x\x1b[2J"}, {"kind": "paid", "model": ""},
                        {"kind": "odd", "model": PAID}, {"kind": "unknown", "model": PAID}, {"kind": "paid", "model": "a" * 129}, "text"):
                check("hermes_default_noted" not in registered(bad) and len(notices()) == before, f"not a note: {bad}")
            check("hermes_default_noted" not in registered(None), "nor is none")
            try:
                with psycopg.connect(fixture.conninfo(cluster.socket_dir, cluster.port, "board", "ticket_board_listener")) as conn:
                    conn.execute("SELECT ticket_board.note_hermes_default('main', '{}'::jsonb)")
                check(False, "the listener may call it")
            except psycopg.errors.InsufficientPrivilege:
                check(True, "the board service alone")
        finally:
            process.kill()
            process.wait()


TESTS = (test_a_switch_with_nobody_to_ask, test_a_switch_at_a_terminal, test_what_a_switch_leaves_as_it_was,
         test_a_yes_counts_only_for_a_switch_that_goes_ahead, test_a_commercial_project, test_what_the_default_is,
         test_it_reads_a_setup_as_the_installed_hermes_does, test_switchyard_new, test_the_flag_reaches_the_commands,
         test_its_start_says_it_once, test_its_registration_takes_it_to_the_board, test_the_board_tells_the_director)


def main() -> int:
    named = sys.argv[1:]  # some of them by name; all without
    for test in TESTS:
        if not named or test.__name__ in named:
            test()
    print(f"hermes_default_model_test: {CHECKS} checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
