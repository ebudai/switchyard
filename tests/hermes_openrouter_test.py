#!/usr/bin/env python3
"""SYRD-1091: a Hermes role on a free OpenRouter model, end to end, through the installed Hermes with no network at all.

Each scenario of `fixtures/syrd1091_hermes_openrouter/drive.py` runs in a sandbox of its own -- no network but its own
loopback, its own process ids, HOME, /tmp and /run -- where a stand-in answers as OpenRouter and a proxy records every
other host asked for. The account's own Hermes setup there names a paid model, a paid fallback and helpers that choose
for themselves. The launcher makes the role's home and command, and Switchyard's own installer the hooks.

* `work`: a ticket's worth -- turns, a tool, a subagent, compression, a title, `/model` -- and every request is for the
  declared model;
* `adopted`: the same for a role that was given no model and took the account's free default (SYRD-1141);
* `limits`: the per-minute limit and a busy or failing provider are waited out inside the turn; every other refusal ends
  it after one request, and the pane is idle;
* `shorten`: a conversation refused as too long, which Hermes shortens and sends again: the pane is busy all along;
* `busy`: a provider busy for the whole of the wait; a turn the User stops while the proxy waits;
* `refused`: what stops a start; `probe`: `validate-models`' question.

Before them, without Hermes: how each refusal is read, what the proxy lets through, which roles this covers, what
their homes and credentials hold, and what `switchyard status` says.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import pwd
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tests"), str(ROOT)]

import team_launcher_presentation_test as presentation_fixture  # noqa: E402
from scripts import hermes_local_profile, hermes_openrouter, model_validation, provider_fallback_switch, role_credentials, team_launcher  # noqa: E402
from scripts.ticket_board import openrouter_free as free, openrouter_proxy, pane_activity_gate, pane_state  # noqa: E402

SCENARIOS = ("work", "adopted", "limits", "shorten", "busy", "refused", "probe")
MODEL, KEY = "z-ai/glm-5.3:free", "sk-or-v1-FAKEKEY0123456789"
NEEDS = ("bwrap", "tmux", "hermes", "curl", "ps")
ME = pwd.getpwuid(os.geteuid()).pw_name
NOW = 1798120000.0  # 2026-12-24 13:46:40 UTC
DAY = 1798156800.0  # the next UTC day
CHECKS = 0


def check(cond: object, msg: object) -> None:
    global CHECKS
    assert cond, msg
    CHECKS += 1


# -- without Hermes ------------------------------------------------------------------------------------------------


def test_what_a_refusal_means() -> None:
    def kind(status: int, message: str = "x", headers: dict | None = None, **metadata: Any) -> tuple:
        said = free.classify(status, headers or {}, {"message": message, "code": status, "metadata": metadata}, now=NOW)
        return said["kind"], said["reset_at"], said["delay"]

    ms = str(int(DAY * 1000))
    day = "Rate limit exceeded: free-models-per-day"
    check(kind(429, day, {"X-RateLimit-Reset": ms}) == (free.DAY, DAY, None), "the day's, until the reset it gives")
    check(kind(429, day + "-high-balance. ", headers={"X-RateLimit-Reset": ms}) == (free.DAY, DAY, None), "with 1,000 a day too")
    check(kind(429, day, **{"headers": {"X-RateLimit-Reset": ms}}) == (free.DAY, DAY, None), "read from the error's copy")
    check(kind(429, day) == (free.DAY, DAY, None), "with none given: the next UTC day")
    check(kind(429, day, {"X-RateLimit-Reset": str(int((DAY + 86400) * 1000))}) == (free.DAY, DAY, None), "never further off than that")
    check(kind(429, day, {"X-RateLimit-Reset": "soon"}) == (free.DAY, DAY, None), "nor one that is not a time")
    check(kind(429, "Too many", {"X-RateLimit-Reset": ms}) == (free.DAY, DAY, None), "an unnamed limit hours away is the day's")
    minute = "Rate limit exceeded: free-models-per-min. "
    check(kind(429, minute, {"X-RateLimit-Reset": str(int((NOW + 30) * 1000))}) == (free.WAIT, None, 31.0), "the minute's is waited out")
    check(kind(429, minute, {"X-RateLimit-Reset": ms})[0] == free.WAIT, "whatever its reset says")
    check(kind(429, "Provider returned error", provider_name="Decart") == (free.WAIT, None, None), "a busy provider")
    check(kind(429, "Provider returned error", {"Retry-After": "7"}) == (free.WAIT, None, 7.0), "for as long as it asks")
    for status in (408, 500, 502, 503, 504, 524, 529):
        check(kind(status)[0] == free.WAIT, f"{status} passes")
    for status in (400, 401, 404, 413):
        check(kind(status)[0] == free.OTHER, f"{status} is Hermes's to read")
    check(kind(402) == (free.CREDIT, None, None) and kind(402, limit_source="openrouter_key_limit")[0] == free.CREDIT, "no credit")
    check(kind(402, headers={"Retry-After": "9"}, limit_source="openrouter_in_flight_budget") == (free.WAIT, None, 9.0),
          "money promised to running requests comes back")
    check(kind(402, headers={"Retry-After": "9"}, limit_source="openrouter_credits")[0] == free.CREDIT, "a balance does not")
    check(kind(403) == (free.OTHER, None, None), "a 403 is a refusal like any other")
    check(kind(403, limit_source="openrouter_key_limit", resets_at="2026-12-25T00:00:00Z") == (free.CREDIT, DAY, None), "or a budget")
    late = free.classify(200, {}, {"message": "Provider returned error", "code": 502}, now=NOW)
    check((late["kind"], late["status"]) == (free.WAIT, 502), f"an error under a 200 is judged by its own code: {late}")
    check(free.error_of({"choices": [{"error": {"code": 502}}]}) == {"code": 502} and free.error_of({"choices": []}) is None, "")

    counter = free.free_requests({"data": {"free_model_daily_requests": {"used": 1, "limit": 1000, "remaining": 999}}}, now=NOW)
    check(counter == {"used": 1, "limit": 1000, "remaining": 999, "read_at": NOW}, counter)
    for answer in (None, {}, {"data": {}}, {"data": {"free_model_daily_requests": {"used": 1}}},
                   {"data": {"free_model_daily_requests": {"used": 1, "limit": True, "remaining": 1}}}):
        check(free.free_requests(answer, now=NOW) is None, f"no number is made up: {answer}")
    check(free.counter_words(counter, now=NOW) == "999 of 1000 free requests left today", "")
    check(free.counter_words(counter, now=DAY + 1) == "", "yesterday's count says nothing of today")

    for refused in ({"kind": free.DAY, "reset_at": DAY, "status": 429}, {"kind": free.CREDIT, "status": 402}):
        check("999 of 1000" in free.refusal_words(refused, counter, now=NOW), free.refusal_words(refused, counter, now=NOW))


def test_what_the_proxy_lets_through() -> None:
    def proxy(**more: Any) -> openrouter_proxy.OpenRouterProxy:
        return openrouter_proxy.OpenRouterProxy(key=KEY, owner_pid=1, owner_start=1, model=MODEL, record_path=None, **more)

    tool = {"type": "function", "function": {"name": "terminal"}}
    asked = {"model": MODEL, "messages": [{"role": "user", "content": "x"}], "tools": [tool], "stream": True, "max_tokens": 5}
    body, streams = proxy().checked(asked)
    check(json.loads(body) == asked and streams is True, f"a request for the declared model goes as it is: {body}")
    for extra in ({"models": ["openai/gpt-5"]}, {"plugins": [{"id": "web"}]}, {"route": "fallback"}, {"service_tier": "priority"},
                  {"web_search_options": {}}, {"preset": "x"}, {"transforms": ["middle-out"]}, {"anything": 1}):
        check(json.loads(proxy().checked({**asked, **extra})[0]) == asked, f"what could buy anything stays here: {extra}")
    for bad, why in (({**asked, "model": "z-ai/glm-5.3"}, "only its declared free model"), ({**asked, "model": MODEL + ":online"}, "only"),
                     ({**asked, "model": None}, "only its declared"), ({**asked, "tools": [{"type": "openrouter:web_search"}]}, "cost money"),
                     ({**asked, "tools": {"type": "web"}}, "cost money"), ({"model": MODEL}, "no messages"),
                     ({**asked, "messages": [{"role": "user", "content": [{"type": "text", "text": "x"}, {"type": "file", "file": {}}]}]}, "a file"), ([], "not a JSON object"),
                     (None, "not a JSON object")):
        try:
            proxy().checked(bad)
            said = "forwarded"
        except openrouter_proxy.Refused as exc:
            said = str(exc)
        check(why in said, f"{bad}: {said}")
    rules = proxy(provider={"data_collection": "deny"}, effort="high")
    body = json.loads(rules.checked({**asked, "provider": {"sort": "price"}})[0])
    check(body["provider"] == {"data_collection": "deny", "sort": "price"} and body["reasoning"] == {"enabled": True, "effort": "high"},
          f"the account's provider rules and the role's effort, which Hermes sends only to openrouter.ai: {body}")
    helper = json.loads(rules.checked({"model": MODEL, "messages": []})[0])
    check("reasoning" not in helper and helper["provider"], f"a helper call gets no effort: {helper}")
    check(json.loads(rules.checked({**asked, "reasoning": {"effort": "low"}})[0])["reasoning"] == {"effort": "low"}, "Hermes's own stands")
    check(json.loads(proxy(effort="none").checked(asked)[0])["reasoning"] == {"enabled": False}, "effort none is none")
    for paid in ("z-ai/glm-5.3", "", "glm:free"):
        try:
            openrouter_proxy.OpenRouterProxy(key=KEY, owner_pid=1, owner_start=1, model=paid, record_path=None)
            check(False, f"a proxy for {paid!r} was made")
        except ValueError:
            check(True, "")



def test_when_a_turn_is_over() -> None:
    """The proxy's own part in it, with Hermes and OpenRouter played by the test."""
    told: list[int] = []
    answers: list[int] = []
    turns_own = {"model": MODEL, "messages": [], "tools": [{"type": "function"}]}
    helpers = {"model": MODEL, "messages": []}
    replies: list[Any] = []

    def reply(status: int) -> dict[str, Any]:
        return {"kind": free.OTHER, "status": status, "reset_at": None, "delay": None, "message": "x"}

    with patch.object(openrouter_proxy, "DEAD_TURN_SECONDS", 0.05), patch.object(openrouter_proxy, "SHORTENING_SECONDS", 0.6), \
            patch.object(openrouter_proxy.OpenRouterProxy, "_answer", staticmethod(lambda _h, status, _b: answers.append(status))), \
            patch.object(openrouter_proxy.OpenRouterProxy, "_attempt", lambda *_a: replies.pop(0)):
        ends = openrouter_proxy.OpenRouterProxy(key=KEY, owner_pid=1, owner_start=1, model=MODEL, record_path=None,
                                                turn_over=lambda: told.append(1))

        def send(request: dict[str, Any], *upstream: Any) -> None:
            replies[:] = upstream
            ends._chat(SimpleNamespace(), json.dumps(request).encode())

        def said(seconds: float) -> int:
            time.sleep(seconds)
            count = len(told)
            told.clear()
            return count

        for status, seen in ((401, 422), (403, 422), (404, 422), (422, 422), (400, 400), (413, 413)):
            answers.clear()
            send(turns_own, reply(status))
            check(answers == [seen], f"Hermes gets {answers} for a {status}")
            check(said(0.3) == (seen == 422), f"{status}: over at once only where Hermes cannot go on")
            check(said(0.6) == (seen != 422), f"{status}: and after a while where it did not")
        send({**turns_own, "model": "a/b"})
        check(said(0.3) == 1, "another model's refusal is the turn's end")
        send(helpers, reply(404))
        check(said(0.3) == 0, "a helper's refusal is not")
        send(turns_own, reply(413))
        send(turns_own, None)
        check(said(0.9) == 0, "nor one that a shorter conversation followed")
        send(turns_own, reply(413))
        time.sleep(0.3)
        send(helpers, None)
        check(said(0.4) == 0 and said(0.5) == 1, "a helper call that shortens puts the end off, and does not lose it")
        send(turns_own, reply(404))
        ends._open += 1
        check(said(0.3) == 0, "nor while another request runs")
        ends._open -= 1

        # OpenRouter's own delay is kept to; without one the pauses grow.
        slept: list[float] = []
        wait = {**reply(429), "kind": free.WAIT}
        with patch.object(openrouter_proxy.OpenRouterProxy, "_sleep", staticmethod(lambda _h, seconds: slept.append(seconds) or True)):
            send(turns_own, {**wait, "delay": 33.0}, wait, wait, None)
        check(slept[0] == 33.0 and 4 <= slept[1] <= 6 and 8 <= slept[2] <= 12, f"it waited {slept}")

    # The day's count, while the role works and on a new day.
    count = openrouter_proxy.OpenRouterProxy(key=KEY, owner_pid=1, owner_start=1, model=MODEL, record_path=None)
    counted = {"data": {"free_model_daily_requests": {"used": 1, "limit": 1000, "remaining": 999}}}
    check(count.count_is_old(NOW), "it is read at the start")
    with patch.object(count, "_get", return_value=counted), patch.object(openrouter_proxy.time, "time", return_value=NOW):
        count.read_counter()
    check(not count.count_is_old(NOW + 4000), "and not again while no request goes")
    count._sent += 1
    check(not count.count_is_old(NOW + 200) and count.count_is_old(NOW + 301), "five minutes after, once one went")
    count._sent -= 1
    check(count.count_is_old(DAY + 1), "and on a new day")
    reads: list[int] = []
    with patch.object(openrouter_proxy, "COUNTER_SECONDS", 0.25), \
            patch.object(openrouter_proxy.time, "sleep", side_effect=[None, None, SystemExit]), \
            patch.object(count, "count_is_old", return_value=True), patch.object(count, "read_counter", lambda: reads.append(1)):
        with contextlib.suppress(SystemExit):
            count._keep_count()
    check(len(reads) == 3, f"for as long as the pane runs: {reads}")


def test_where_the_key_may_go() -> None:
    env = hermes_openrouter.ENDPOINT_ENV
    check(hermes_openrouter.endpoint({})[0] == "https://openrouter.ai/api", "OpenRouter")
    check(hermes_openrouter.endpoint({env: "http://127.0.0.1:18080/api"})[0] == "http://127.0.0.1:18080/api", "or a stand-in here")
    for other in ("http://127.0.0.1:1@other.example/api", "http://127.0.0.1:x@other.example", "http://127.0.0.1.other.example:80/api",
                  "http://other.example:80/api", "https://127.0.0.1:1/api", "http://127.0.0.1/api", "http://127.0.0.1:1\\@other.example/",
                  "http://127.0.0.1:1/api\n@other.example", "http://localhost:1/api"):
        try:
            hermes_openrouter.endpoint({env: other})
            check(False, f"{other!r} was taken")
        except hermes_openrouter.LaunchError as exc:
            check("offline test" in str(exc), exc)


class Tenant:
    """A disposable tenant whose `app` role is a Hermes role on `model`, and its owner's shared Hermes home."""

    def __init__(self, root: Path, model: str = MODEL, *, shared: str = "model:\n  default: anthropic/claude-opus-4\n  provider: openrouter\n",
                 cli: str = "hermes") -> None:
        config_path = presentation_fixture._write_presentation_config(root)
        raw = json.loads(config_path.read_text(encoding="utf-8"))
        self.home = root / "home"
        self.shared = self.home / ".hermes"
        self.shared.mkdir(parents=True)
        raw["session_dir"] = str(self.home / ".local/state/porter-ticket-board/pane-sessions")
        raw["desktop_access"] = {"mode": "headless"}
        for role in raw["roles"]:
            if role["role"] == "app":
                role.update(cli=[cli], live_commands=[cli], model=model, effort="high", yolo=True)
        config_path.write_text(json.dumps(raw), encoding="utf-8")
        (self.shared / "config.yaml").write_text(shared, encoding="utf-8")
        (self.shared / ".env").write_text(f"OPENROUTER_API_KEY={KEY}\nOPENAI_API_KEY=sk-OTHER\nSUDO_PASSWORD=PRIVATE\n", encoding="utf-8")
        (self.shared / ".env").chmod(0o600)
        (self.shared / "auth.json").write_text("{}", encoding="utf-8")
        self.config = team_launcher.load_project_config("porter", config_path)
        self.role = next(role for role in self.config.roles if role.role == "app")
        self.store = team_launcher.role_session_dir(self.config, self.role)
        self.role_home = team_launcher.role_hermes_home(self.config, self.role)

    def prepare(self) -> list[str]:
        """Make the role's home; its command."""
        with contextlib.redirect_stderr(io.StringIO()), patch.object(hermes_local_profile, "account_home", lambda: self.home):
            team_launcher.prepare_hermes_home_for_role(self.role, session_dir=self.store)
        return team_launcher.cli_command_for_role(self.role, session_dir=self.store, pane_state_dir=self.home / "state")


@contextlib.contextmanager
def tenants():
    with tempfile.TemporaryDirectory(prefix="s1091t.") as raw, patch.dict(os.environ, {"HOME": raw}):
        count = iter(range(100))

        def make(*args: Any, **more: Any) -> Tenant:
            root = Path(raw) / str(next(count))
            root.mkdir()
            return Tenant(root, *args, **more)
        yield make


def test_which_roles_and_what_they_are_given() -> None:
    with tenants() as make:
        for shared, expected in (("", True), ("model:\n  provider: custom\n", True),  # SYRD-1141: Hermes then goes to OpenRouter
                                 ("model:\n  provider: orown\ncustom_providers:\n- name: orown\n  base_url: https://openrouter.ai/api/v1\n", True),
                                 ("model:\n  base_url: http://127.0.0.1:1/v1\n", True), ("model:\n  provider: auto\n", True), ("model: x\n", True),
                                 ("model:\n  provider: custom\n  base_url: https://openrouter.ai/api/v1\n", True),
                                 ("model:\n  provider: nous\n", False), ("model:\n  provider: custom\n  base_url: https://x.example/v1\n", False)):
            tenant = make(shared=shared)
            check(hermes_openrouter.is_free_role(tenant.role, tenant.shared) is expected, f"{shared!r} is {expected}")
        for model, cli in (("z-ai/glm-5.3", "hermes"), ("glm:free", "hermes"), ("", "hermes"), (MODEL, "codex")):
            tenant = make(model, cli=cli)
            check(not hermes_openrouter.is_free_role(tenant.role, tenant.shared), f"{cli} on {model!r} is not one")

        tenant = make()
        command = tenant.prepare()
        at = command.index("--")
        check(command[at - 8:at] == ["python3", "-I", str(ROOT / "scripts/hermes_openrouter.py"), "pane", "--role", "app", "--model", MODEL],
              f"it starts beside its proxy: {command[at - 8:at]}")
        check(command[at + 1:at + 4] == ["hermes", "-m", MODEL], command[at + 1:])
        unset = {command[n + 1] for n, word in enumerate(command[:at]) if word == "-u"}
        check({"OPENROUTER_API_KEY", "OPENAI_API_KEY", "HERMES_INFERENCE_PROVIDER"} <= unset, "no hosted key of the account's environment")
        text = (tenant.role_home / "config.yaml").read_text()
        check(text.startswith(hermes_openrouter.CONFIG_MARK) and KEY not in text and not (tenant.role_home / ".env").exists()
              and not (tenant.role_home / "auth.json").exists(), "a config of its own, and no credential")
        import yaml
        document = yaml.safe_load(text)
        asked = [document["model"], *document["auxiliary"].values()]
        check(len(asked) > 10 and all((part.get("default") or part.get("model")) == MODEL and part["base_url"] == "${SWITCHYARD_OPENROUTER_ADDRESS}"
              and part["api_key"] == "${SWITCHYARD_OPENROUTER_TOKEN}" for part in asked) and document["fallback_providers"] == []
              and not any(document["delegation"].values()),  # a subagent is the main agent's
              f"every helper on the role's proxy and model: {asked}")

        # The same role on the paid model: Hermes as ever, with the account's own setup.
        tenant.role = replace(tenant.role, model="z-ai/glm-5.3")
        paid = tenant.prepare()
        check("hermes_openrouter" not in " ".join(paid) and "OPENROUTER_API_KEY" not in paid and "hermes" in paid, f"unwrapped: {paid}")
        check((tenant.role_home / ".env").resolve() == tenant.shared / ".env"
              and hermes_openrouter.CONFIG_MARK not in (tenant.role_home / "config.yaml").read_text(), "and its links are back")

        # A role that comes to the free model as its fallback is behind the proxy too.
        tenant = make("gpt-6.1-terra", cli="codex")
        tenant.role = provider_fallback_switch.override_role_config(tenant.role, runtime="hermes", model=MODEL, effort="high")
        check("hermes_openrouter.py pane --role app" in " ".join(tenant.prepare())
              and (tenant.role_home / "config.yaml").read_text().startswith(hermes_openrouter.CONFIG_MARK), "a fallback to it")

        # `validate-models` asks through the proxy, and only for a free role.
        asks = model_validation._model_validation_command
        tenant = make()
        words = asks(tenant.role, shared_hermes_home=tenant.shared)
        check(words[:6] == ["python3", "-I", str(ROOT / "scripts/hermes_openrouter.py"), "probe", "--model", MODEL]
              and words[7:10] == ["hermes", "-m", MODEL], words)
        check("hermes_openrouter" not in " ".join(asks(make("z-ai/glm-5.3").role, shared_hermes_home=tenant.shared)), "a paid one as before")

        # A role with an account of its own is given the one key, in a file only its proxy reads.
        artifact, = role_credentials.ROLE_CREDENTIAL_ARTIFACTS["hermes"]
        for tenant, name, held in ((make(), "openrouter.env", [f"OPENROUTER_API_KEY={KEY}"]),
                                   (make("z-ai/glm-5.3"), ".env", [f"OPENROUTER_API_KEY={KEY}", "OPENAI_API_KEY=sk-OTHER"])):
            base, relative = role_credentials._role_credential_target(tenant.config, tenant.role, artifact, role_home=tenant.home)
            check(base / relative == tenant.role_home / name, f"{tenant.role.model}: {base / relative}")
            said: list[str] = []
            opened = lambda _account, base, relative, **_more: (  # noqa: E731
                (base / relative).parent.mkdir(parents=True, exist_ok=True), os.open((base / relative).parent, os.O_DIRECTORY))[1]
            with patch.object(role_credentials, "_open_role_credential_parent", opened), \
                    patch.object(role_credentials, "_fd_credential_state", return_value=""):
                role_credentials.seed_role_credential(
                    account=ME, owner_user=tenant.home.name, artifact=artifact, target=(base, relative),
                    home_base=tenant.home.parent, print_func=said.append)
            kept = [line for line in (base / relative).read_text().splitlines() if line and not line.startswith("#")]
            check(kept == held, f"{name} holds {kept}")
        check(hermes_openrouter.read_key((base / "none", make().shared / ".env")) == KEY, "with none of its own, the account's")

        # A pane whose role has its own key starts its proxy with that one.
        tenant = make()
        tenant.prepare()
        (tenant.role_home / "openrouter.env").write_text("OPENROUTER_API_KEY=sk-or-OWN\n")
        (Path.home() / ".hermes").mkdir()
        (Path.home() / ".hermes/.env").write_text(f"OPENROUTER_API_KEY={KEY}\n")
        for own, expected in ((True, "sk-or-OWN"), (False, KEY)):
            if not own:
                (tenant.role_home / "openrouter.env").unlink()
            given: list[str] = []
            with patch.object(hermes_openrouter.pane_proxy, "serve_beside", side_effect=lambda build: (given.append(build(os.getpid())._real_api_key), (1, "t"))[1]), \
                    patch.object(hermes_openrouter, "_become"):
                hermes_openrouter.run_pane("app", MODEL, ["hermes"], {"HERMES_HOME": str(tenant.role_home)})
            check(given == [expected], f"the key it starts with: own {own}: {given}")


def test_a_config_that_is_no_file_holds_nobody_up() -> None:
    """The project's account writes its config.yaml, and root asks about it too (SYRD-1142)."""

    def answered(action: Any) -> Any:
        """What `action` returns; None when it still waits."""
        found: list[Any] = []
        thread = threading.Thread(target=lambda: found.append(action()), daemon=True)
        thread.start()
        thread.join(20)
        for pipe in (tenant.shared / "config.yaml", tenant.home / "pipe"):  # let one that waits go
            if thread.is_alive() and pipe.exists():
                with contextlib.suppress(OSError):
                    os.close(os.open(pipe, os.O_WRONLY | os.O_NONBLOCK))
        return found[0] if found else None

    with tenants() as make:
        for label in ("a named pipe", "a link to one", "a directory"):
            tenant = make(shared="model:\n  provider: nous\n")
            config = tenant.shared / "config.yaml"
            check(not hermes_openrouter.is_free_role(tenant.role, tenant.shared), "the file is read")
            config.unlink()
            if label == "a named pipe":
                os.mkfifo(config)
            elif label == "a link to one":
                os.mkfifo(tenant.home / "pipe")
                config.symlink_to(tenant.home / "pipe")
            else:
                config.mkdir()
            check(answered(lambda: hermes_openrouter.is_free_role(tenant.role, tenant.shared)) is True,
                  f"{label}: not waited for, and the role stays on its free model")
            with patch.object(team_launcher, "default_pane_state_dir_for_user", return_value=tenant.home / "state"):
                lines = answered(lambda: hermes_openrouter.status_lines([tenant.config]))
            check(lines and lines[1:] == [f"  porter app: {MODEL}", "    not started yet"], f"{label}: `switchyard status`: {lines}")
        tenant = make(shared="model:\n  provider: nous\n")
        (tenant.shared / "config.yaml").rename(tenant.home / "elsewhere.yaml")
        (tenant.shared / "config.yaml").symlink_to(tenant.home / "elsewhere.yaml")
        check(not hermes_openrouter.is_free_role(tenant.role, tenant.shared), "a link to a file is read as ever")


def test_what_status_says() -> None:
    counter = {"used": 60, "limit": 1000, "remaining": 940, "read_at": NOW}
    record = {"free_requests": counter, "refused": None, "answered": None, "waiting": None}
    check(free.status_words(None) == "not started yet", "")
    check(free.status_words(record, now=NOW).startswith("940 of 1000 free requests left today (read 2026-12-24 13:46 UTC)"),
          free.status_words(record, now=NOW))
    check(free.status_words({**record, "free_requests": None}, now=NOW) == "requests left today: not read yet", "")
    refused = {**record, "refused": {"at": NOW, "kind": "day", "status": 429, "reset_at": DAY}}
    check("used up; more from 2026-12-25 00:00 UTC" in free.status_words(refused, now=NOW), free.status_words(refused, now=NOW))
    check("used up" not in free.status_words({**refused, "answered": {"at": NOW + 5, "started_at": NOW + 4}}, now=NOW + 6), "it answers again")
    waiting = {**record, "waiting": {"since": NOW, "why": "Provider returned error"}}
    check("waiting since 2026-12-24 13:46 UTC: Provider returned error" in free.status_words(waiting, now=NOW), "")
    with tenants() as make:
        tenant = make()
        state = tenant.home / "state"
        with patch.object(team_launcher, "default_pane_state_dir_for_user", return_value=state):
            lines = hermes_openrouter.status_lines([tenant.config])
            check(lines[1:] == [f"  porter app: {MODEL}", "    not started yet"], lines)
            free.write_record(free.record_path(state, tenant.role.target), {**record, "free_requests": {**counter, "read_at": time.time()}})
            check("940 of 1000 free requests left today" in "\n".join(hermes_openrouter.status_lines([tenant.config])), "the record's count")
            check(hermes_openrouter.status_lines([make("z-ai/glm-5.3").config]) == [], "no section without such a role")


# -- through the installed Hermes ----------------------------------------------------------------------------------


def run_scenarios(base: Path) -> dict[str, dict[str, Any]]:
    running = {}
    for name in SCENARIOS:
        lab = base / name
        (lab / "home").mkdir(parents=True)
        log = (lab / "log").open("w")
        running[name] = subprocess.Popen(
            ["bwrap", "--unshare-net", "--unshare-pid", "--die-with-parent", "--ro-bind", "/", "/", "--dev", "/dev",
             "--proc", "/proc", "--tmpfs", "/tmp", "--tmpfs", "/home", "--tmpfs", "/run", "--bind", str(lab), "/tmp/lab",
             "--bind", str(lab / "home"), pwd.getpwuid(os.geteuid()).pw_dir, "--ro-bind", str(ROOT), "/tmp/tree", "--clearenv",
             "--setenv", "PATH", "/usr/bin:/bin", "python3", "-B",
             "/tmp/tree/tests/fixtures/syrd1091_hermes_openrouter/drive.py", name],
            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
    ended = {name: proc.wait() for name, proc in running.items()}
    for name, code in ended.items():
        assert code == 0, f"scenario {name} ended {code}:\n{(base / name / 'log').read_text()[-2500:]}"
    return {name: json.loads((base / name / "result.json").read_text()) for name in SCENARIOS}


def every_request(name: str, found: dict[str, Any], lab: Path) -> None:
    """Acceptance: the declared model on every request, with the one key, and that key at no other host."""
    for request in found["asked"]:
        if request["method"] == "GET":
            check(request["path"] in ("/api/v1/key", "/api/v1/models"), request)
            check(request["auth"] == (f"Bearer {KEY}" if request["path"].endswith("key") else None), request)
        else:
            check(request["path"] == "/api/v1/chat/completions" and request["model"] == MODEL, f"{name}: another model: {request}")
            check(request["auth"] == f"Bearer {KEY}" and "models" not in request["fields"], request)
            check(request["provider"] == {"data_collection": "deny", "sort": "throughput"}, f"{name}: the account's provider rules: {request}")
    # What Hermes itself asks of other hosts -- its updates, lists of models -- is through TLS here; none of it has the key.
    holders = {str(path.relative_to(lab)) for path in lab.rglob("*") if path.is_file() and not path.is_symlink() and KEY.encode() in path.read_bytes()}
    check(holders <= {"api.jsonl", "result.json", "home/.hermes/.env"}, f"{name}: the key reached {holders}")
    check(found["shared_config_untouched"] is True, f"{name}: the account's own Hermes config changed")
    check(found["left_at_end"] == [], f"{name}: left running after the pane closed: {found['left_at_end']}")


def judge_work(found: dict[str, Any], _lab: Path) -> None:
    pane = str(found["pane"])
    root = next(row for row in found["processes"] if row["pid"] == pane)
    check(f"/hermes -m {MODEL} " in root["args"] and  # where the listener reads the role's model for its fallbacks
           "hermes_openrouter" not in root["args"], f"the pane's root process is Hermes itself: {root}")
    helpers = [row for row in found["processes"] if row["ppid"] == pane and "hermes_openrouter.py" in row["args"]]
    check(len(helpers) == 1, f"its proxy is a helper of it: {helpers}")
    check(".env" not in found["home"] and "auth.json" not in found["home"], found["home"])
    check(found["first"]["source"] in pane_activity_gate.IDLE_TURN_END_SOURCES and found["first"]["turn_process"]["pane_pid"] == found["pane"],
          found["first"])
    turns = [r for r in found["api"] if r["tools"]]
    helpers = [r for r in found["api"] if not r["tools"]]
    check(turns[0]["reasoning"] == {"enabled": True, "effort": "high"} and all(r["reasoning"] is None for r in helpers), "the role's effort")
    check(any(r["tools"] != turns[0]["tools"] and "say hello" in r["last"] for r in turns), "the subagent ran, on the same model")
    check(any("REPLY-0" in r["last"] for r in helpers), "so did the title")
    check(any("summary" in r["last"] for r in helpers), "and the compression")
    check("131.1K" in found["first_screen"], "Hermes has the model's context from OpenRouter's public list")  # else the scenario ends
    # What a command the model runs can get at.
    check(KEY not in found["env"] and "LEFTOVER" not in found["env"] and "sk-OTHERVENDOR" not in found["env"], "no key in a command's environment")
    check(found["curl"].count(" 403\n") == 2 and "only this pane's own Hermes" in found["curl"], f"the pane's token is no use to one: {found['curl']}")
    # `/model` to a paid one: nothing goes, and the pane does not stand as busy.
    check("this role runs only its declared free model" in found["other_model_screen"].replace("\n", " "), found["other_model_screen"])
    check(found["other_model"]["source"] == free.DEAD_TURN_SOURCE, found["other_model"])


def judge_adopted(found: dict[str, Any], _lab: Path) -> None:
    check(found["model"] == MODEL and len(found["said"]) == 1 and f"main takes {MODEL}" in found["said"][0], found["said"])
    turns, helpers = ([r for r in found["api"] if bool(r["tools"]) is kind] for kind in (True, False))
    check(any(r["tools"] != turns[0]["tools"] and "say hello" in r["last"] for r in turns), "the subagent ran")
    check(any("REPLY-0" in r["last"] for r in helpers) and any("summary" in r["last"] for r in helpers), "the title and the compression too")


def judge_limits(found: dict[str, Any], _lab: Path) -> None:
    for word, least in (("MINUTELIMIT", 17), ("BUSY", 11), ("LATEBUSY", 11), ("FAILS", 11)):
        case = found[word]
        check(case["requests"] == 3 and case["took"] >= least, f"{word}: two refusals waited out in one turn: {case['requests']}, {case['took']}")
        check(case["state"]["source"] == "hermes.on_session_end" and case["record"]["refused"] is None and case["record"]["waiting"] is None,
              f"{word}: the turn finished as any does, and nothing holds the role: {case}")
    for word, kind, words in (("DAYLIMIT", "day", "this account's free requests for today are used up (0 of 1000 free requests left today)"),
                              ("NOCREDIT", "credit", "a person has to look at the account's balance"), ("NOMODEL", None, "No endpoints found"),
                              ("ODD404", None, "Nothing here"), ("NOKEY", None, "User not found"), ("BAD", None, "Provider returned error"),
                              ("TOOBIG", None, "413")):
        case = found[word]
        # (After a 413 it may shorten the conversation first.)
        check(case["requests"] == 1 or word == "TOOBIG", f"{word}: Hermes does not ask again: {case['requests']}")
        check(case["state"]["source"] == case["after"]["source"] == free.DEAD_TURN_SOURCE and case["after"]["state"] == "idle",
              f"{word}: the pane is idle: {case['after']}")
        check(free.DEAD_TURN_SOURCE in pane_activity_gate.TRUSTED_IDLE_SOURCES - pane_activity_gate.IDLE_TURN_END_SOURCES,
              "which the gate believes, and no reminder takes for a finished turn")
        check(words in " ".join(case["screen"].split()), f"{word}: and says why: {case['screen']}")
        record, after = case["record"], found[f"{word}_answered"]
        standing = free.standing_refusal(record)
        check((standing or {}).get("kind") == kind, f"{word}: {standing}")
        if kind is None:
            check(words in record["last_refusal"], record["last_refusal"])
        else:
            registration = {"runtime": "hermes", "generation": 1, "pid": record["pane_pid"], "start_time": record["pane_start_time"]}
            check(free.of_process(record, registration) and not free.of_process(record, {**registration, "start_time": 1}), "of that process")
            evidence = free.evidence(record, registration, target="t", session="s", grace=1, recheck=2)
            check(evidence["limit"] == "openrouter_free" and bool(evidence["reset_at"]) is (kind == "day"), evidence)
        check(free.standing_refusal(after["record"]) is None and after["state"]["source"] == "hermes.on_session_end",
              f"{word}: a later answer ends it: {after}")


def judge_shorten(found: dict[str, Any], _lab: Path) -> None:
    turns, again = found["sent"], found["sent_in_vain"]
    check(len(turns) == 2 and turns[1] < turns[0], f"Hermes shortened it and went on: {found['sent']}")
    check(["idle", free.DEAD_TURN_SOURCE] not in found["seen"], f"and the pane never stood as idle on the way: {found['seen']}")
    check(len(again) > 1 and found["in_vain"]["source"] == free.DEAD_TURN_SOURCE, f"where shortening is in vain, it is idle after: {again}")


def judge_busy(found: dict[str, Any], _lab: Path) -> None:
    check(found["ended"]["source"] == found["after"]["source"] == free.DEAD_TURN_SOURCE and 2 <= found["requests"] <= 3, found["ended"])
    check(found["record"]["refused"] is None and "429" in found["record"]["last_refusal"], f"a busy provider holds nobody: {found['record']}")
    check("stayed busy (HTTP 429)" in " ".join(found["screen"].split()), found["screen"])
    check(found["given_up"]["waiting"] is None and found["given_up_requests"] == 1,
          f"a turn the User stops is given up, and not sent again: {found['given_up_requests']}")


def judge_refused(found: dict[str, Any], _lab: Path) -> None:
    for name, reason in (("key_in_home", "holds OPENROUTER_API_KEY"), ("other_config", "is not this profile's config"),
                         ("paid_model", "is not a free OpenRouter model"), ("no_key", "no OPENROUTER_API_KEY in")):
        check(found[name]["rc"] == 1 and reason in found[name]["err"] and "nothing falls back to a paid model" in found[name]["err"], found[name])
        check("sk-" not in found[name]["err"] + found[name]["out"], f"{name} shows no key")
    check(found["asked"] == [] and not [r for r in found["left"] if "hermes_openrouter.py" in r["args"]], "it asks nothing and leaves nothing")


def judge_probe(found: dict[str, Any], _lab: Path) -> None:
    check(found["ok"]["rc"] == 0 and "REPLY-0" in found["ok"]["out"], found["ok"])
    check(found["day"]["rc"] == 1 and "free-models-per-day" in found["day"]["err"], found["day"])
    check(found["busy"]["rc"] == 1 and "HTTP 429: Provider returned error" in found["busy"]["err"], found["busy"])
    check(found["left"] == [], f"its home is removed: {found['left']}")


def main() -> int:
    test_what_a_refusal_means()
    test_what_the_proxy_lets_through()
    test_when_a_turn_is_over()
    test_where_the_key_may_go()
    test_which_roles_and_what_they_are_given()
    test_a_config_that_is_no_file_holds_nobody_up()
    test_what_status_says()
    missing = [name for name in NEEDS if shutil.which(name) is None]
    if missing:
        print(f"SKIP: the installed Hermes cannot be driven here: {', '.join(missing)} not found ({CHECKS} checks passed)")
        return 0
    with tempfile.TemporaryDirectory(prefix="s1091.") as raw:
        base = Path(raw)
        results = run_scenarios(base)
        for name, found in results.items():
            every_request(name, found, base / name)
            globals()[f"judge_{name}"](found, base / name)
    print(f"OK: SYRD-1091 Hermes on a free OpenRouter model ({CHECKS} checks passed)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
