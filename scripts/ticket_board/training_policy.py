"""Whether a provider may train on what a commercial project sends it: the second rule of `model_policy` (SYRD-1097).

What each provider says is in docs/syrd-1097-training-check.md, with sources. In short: a key, or a plan sold to a
company, is not trained on by its terms; a personal plan has a switch on a web page, and no CLI or documented call
reports which way it is set. So for a personal plan only the User can say, once per account, and the answer is kept
in root's project record (`commercial.accounts`), by a fingerprint of the account, never its name.

`accounts` says whose account a runtime would use, from what its own CLI keeps or answers, without a model call.
`unsettled` is the rule. The listener, the switch helper and the launcher import this module, so it imports none of
theirs.

Everything read or run to tell an account is the project account's own: its files, its configuration, its Codex. So
only that account does it. Any other caller, root first of all, starts this file as that account and takes its answer:
nothing the account can write, and no variable of a role's, reaches a process of the caller's (`_as_owner`).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import pwd
import re
import select
import signal
import stat
import subprocess
import sys
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

RULE = "a commercial project uses no provider, plan or model that uses the project's data for training"
#: How long Codex may take to say whose account it is signed in to (0.9 s, measured on 0.180.0).
CODEX_TIMEOUT_SECONDS = 10.0
#: The most of a CLI's own file that is read.
READ_LIMIT = 32 << 20
#: How another account is become: by its full name, since a bare one is looked for in directories somebody chose.
SUDO = "/usr/bin/sudo"
SYSTEM_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
#: How long the lookup as another account may take, and how much of its answer is read.
OWNER_SECONDS, ANSWER_LIMIT = 20, 1 << 16


@dataclass(frozen=True)
class Service:
    name: str
    page: str  # where its switch is


CLAUDE = Service("Claude Code on a Claude plan", "https://claude.ai/settings/data-privacy-controls")
CLAUDE_API = Service("the Claude API", "https://www.anthropic.com/legal/commercial-terms")
CODEX = Service("Codex on a ChatGPT plan", 'https://chatgpt.com/#settings/DataControls ("Improve the model for everyone")')
CODEX_API = Service("Codex on an API key", "https://developers.openai.com/api/docs/guides/your-data")
AGY = Service("agy (Google Antigravity)", 'agy\'s own /config, "Enable Telemetry" (it is kept with the account)')
COPILOT = Service("GitHub Copilot", 'https://github.com/settings/copilot/features '
                                    '("Allow GitHub to use my data for AI model training")')
GLM = Service("z.ai's GLM Coding Plan", "https://docs.z.ai/legal-agreement/privacy-policy")
OPENROUTER = Service("OpenRouter", 'https://openrouter.ai/workspaces/default/settings '
                                   '("OpenRouter Use of Inputs/Outputs")')
NOUS = Service("Nous Portal", "https://portal.nousresearch.com (Account Settings, Privacy Mode)")
#: Plans whose own terms say they are not trained on, as each CLI names them.
CLAUDE_COMPANY_PLANS = frozenset({"claude_team", "claude_enterprise"})
CODEX_COMPANY_PLANS = frozenset({
    "team", "business", "self_serve_business_prolite", "self_serve_business_usage_based", "ent26", "enterprise",
    "enterprise_cbp_automation", "enterprise_cbp_usage_based", "edu", "edu_plus", "edu_pro",
})


@dataclass(frozen=True)
class Account:
    """One account a runtime would use. `training` is None when only the User can say."""

    service: Service
    training: bool | None = None
    fingerprint: str = ""  # which account, without naming it
    problem: str = ""  # why the account could not be told
    unseen: bool = False  # this process may not look at it, which says nothing about the account (SYRD-1142)


def _account(service: Service, identity: str, problem: str) -> Account:
    if not identity.strip(":"):
        return Account(service, problem=problem)
    return Account(service, fingerprint=hashlib.sha256(f"{service.name}\0{identity}".encode()).hexdigest()[:32])


class Unreadable(Exception):
    """The account belongs to somebody whose files this process may not read."""


def _text(path: Path) -> str:
    """A CLI's own file, or '' for anything but a regular file: root reads these too, and must not wait on a pipe."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return ""
            return handle.read(READ_LIMIT).decode("utf-8", errors="replace")
    except PermissionError as exc:
        raise Unreadable(str(path)) from exc
    except OSError:
        return ""


def _mapping(text: str) -> Mapping[str, Any]:
    try:
        found = json.loads(text)
    except (ValueError, RecursionError):  # not JSON, or nested too deep to read
        return {}
    return found if isinstance(found, Mapping) else {}


def _claude(home: Path, env: Mapping[str, str]) -> Account:
    owner = _mapping(_text(Path(env.get("CLAUDE_CONFIG_DIR") or home) / ".claude.json")).get("oauthAccount")
    owner = owner if isinstance(owner, Mapping) else {}
    if owner.get("organizationType") in CLAUDE_COMPANY_PLANS:
        return Account(CLAUDE, training=False)
    identity = f"{owner.get('accountUuid') or ''}:{owner.get('organizationUuid') or ''}"
    return _account(CLAUDE, identity, "it does not say which account it is signed in to; sign in and start it once")


def _agy(home: Path) -> Account:
    """agy names its account only in its log, at each start (1.6.1); the sign-in file itself is not read."""
    root = home / ".gemini" / "antigravity-cli" / "log"
    try:
        logs = sorted((entry.name for entry in os.scandir(root) if entry.name.startswith("cli-")), reverse=True)
    except PermissionError as exc:
        raise Unreadable(str(root)) from exc
    except OSError:
        logs = []
    for name in logs[:20]:
        signed_in = re.findall(r"applyAuthResult: email=([^\s,]+)", _text(root / name))
        if signed_in:
            return _account(AGY, signed_in[-1], "")
    return Account(AGY, problem="it does not say which account it is signed in to; run `agy usage` once")


def _copilot(home: Path, env: Mapping[str, str]) -> Account:
    """The login Copilot's settings name. That file can hold its token too; only the login is taken from it."""
    text = _text(Path(env.get("COPILOT_HOME") or home / ".copilot") / "config.json")
    lines = (line for line in text.splitlines() if not line.lstrip().startswith("//"))
    login = _mapping("\n".join(lines)).get("lastLoggedInUser")
    login = login if isinstance(login, Mapping) else {}
    return _account(COPILOT, f"{login.get('host') or ''}:{login.get('login') or ''}" if login.get("login") else "",
                    "it does not say which account it is signed in to; sign in once")


#: What Codex last answered and when, by its home and the state of its sign-in file, which is not opened.
_CODEX_ANSWERS: dict[tuple[Any, ...], tuple[float, Mapping[str, Any]]] = {}
#: No answer is asked for again only after this long: the listener asks on every pass that looks for a fallback.
CODEX_RETRY_SECONDS = 300.0


def ask_codex(env: Mapping[str, str]) -> Mapping[str, Any]:
    """Codex's own answer to `account/read`, over its app server: its plan and account, and no model call.
    It is looked up in `env`'s PATH, which the project's account can write to: only that account runs this."""
    try:
        server = subprocess.Popen(["codex", "app-server"], env=dict(env), stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    except OSError:
        return {}
    stop = threading.Timer(CODEX_TIMEOUT_SECONDS, server.kill)
    stop.start()

    def send(*messages: Mapping[str, Any]) -> None:
        for message in messages:
            server.stdin.write(json.dumps(message) + "\n")
        server.stdin.flush()

    try:
        send({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "switchyard", "version": "1"}}})
        for line in server.stdout:
            answer = _mapping(line)
            if answer.get("id") == 1:
                send({"method": "initialized"},
                     {"id": 2, "method": "account/read", "params": {"refreshToken": False}})
            elif answer.get("id") == 2:
                result = answer.get("result")
                return result if isinstance(result, Mapping) else {}
    except (OSError, ValueError):
        pass
    finally:
        stop.cancel()
        server.kill()
        server.wait()
        with contextlib.suppress(OSError):  # what it never read, when it died first
            server.stdin.close()
        server.stdout.close()
    return {}


def owner_path(home: Path, environ: Mapping[str, str]) -> str:
    """Where a role's start finds its CLI: the owner's own directories first (`team_launcher.default_user_bin_dirs`).
    The listener's PATH has only the system's."""
    named = environ.get("TEAM_LAUNCHER_BIN_DIR") or environ.get("PGU_TEAM_LAUNCHER_BIN_DIR")
    dirs = [str(Path(named).expanduser())] if named else [str(home / "bin"), str(home / ".local" / "bin")]
    return os.pathsep.join([*dirs, *filter(None, [environ.get("PATH", "")])])


def _codex(home: Path, env: Mapping[str, str], path: str) -> Account:
    codex_home = Path(env.get("CODEX_HOME") or home / ".codex")
    try:
        info = (codex_home / "auth.json").stat()
    except PermissionError as exc:
        raise Unreadable(str(codex_home)) from exc
    except OSError:
        return Account(CODEX, problem="it is not signed in")
    key = (str(codex_home), path, info.st_ino, info.st_mtime_ns, info.st_size)
    asked, answer = _CODEX_ANSWERS.get(key, (0.0, {}))
    if not answer and (not asked or time.monotonic() - asked > CODEX_RETRY_SECONDS):
        environ = {**os.environ, **env, "HOME": str(home), "CODEX_HOME": str(codex_home)}
        environ["PATH"] = path or owner_path(home, environ)
        answer = ask_codex(environ)
        _CODEX_ANSWERS[key] = (time.monotonic(), answer)
    account = answer.get("account") if isinstance(answer.get("account"), Mapping) else {}
    if account.get("type") == "apiKey":
        return Account(CODEX_API, training=False)
    if account.get("planType") in CODEX_COMPANY_PLANS:
        return Account(CODEX, training=False)
    routing = answer.get("workspaceRouting") if isinstance(answer.get("workspaceRouting"), Mapping) else {}
    return _account(CODEX, f"{account.get('email') or ''}:{routing.get('chatgptAccountId') or ''}",
                    "it did not answer which account it is signed in to")


def _hermes_provider_account(provider: str, home: Path, hermes_home: Path, env: Mapping[str, str]) -> Account:
    """The account one of Hermes's providers bills. Where a key is the account, its fingerprint is; never the key."""
    if not re.fullmatch(r"[a-z0-9][a-z0-9._:/-]{0,60}", provider):
        return Account(Service("Hermes", "its config.yaml"), problem="its configuration names a provider that is no name")
    known = {"openrouter": OPENROUTER, "nous": NOUS}
    service = known.get(provider) or Service(f"Hermes's provider {provider}", "that provider's own data settings")
    names = {f"{re.sub('[^A-Z0-9]', '_', provider.upper())}_API_KEY"}
    if provider in {"gemini", "google"}:
        names = {"GEMINI_API_KEY", "GOOGLE_API_KEY"}
    held = {name: value for name, value in env.items() if name in names and value.strip()}
    for path in (hermes_home / ".env", home / ".hermes" / ".env"):
        for line in _text(path).splitlines() if not held else ():
            name, _, value = line.strip().removeprefix("export ").partition("=")
            value = value.strip().strip("'\"")
            if name.strip() in names and value:
                held[name.strip()] = value
    return _account(service, ":".join(held[name] for name in sorted(held)),
                    "Switchyard cannot tell which account it uses: it has no API key of its own in Hermes's .env")


def _hermes_config(text: str) -> Mapping[str, Any]:
    try:
        import yaml

        document = yaml.safe_load(text)
    except Exception:  # noqa: BLE001 - no YAML reader, or not YAML: nothing is known
        return {}
    return document if isinstance(document, Mapping) else {}


def _hermes(home: Path, hermes_home: Path, env: Mapping[str, str], args: Sequence[str], free: bool) -> tuple[Account, ...]:
    """Every provider the role's Hermes configuration names: its model's, its fallbacks', its subagents' and helpers'."""
    def named(block: Any, key: str = "provider") -> str:
        value = block.get(key) if isinstance(block, Mapping) else ""
        return value.strip().lower() if isinstance(value, str) else ""

    shared = _hermes_config(_text(home / ".hermes" / "config.yaml"))
    if free and (named(shared.get("model")) in {"", "auto", "openrouter", "or"}
                 or "openrouter.ai" in named(shared.get("model"), "base_url")):
        # On a free model its own configuration names the proxy beside it (SYRD-1091, `hermes_openrouter.is_free_role`),
        # which uses the project's OpenRouter key.
        args, hermes_home = [*args, "--provider", "openrouter"], home / ".hermes"
    own = _text(hermes_home / "config.yaml")
    document = _hermes_config(own) if own else shared
    main = named(document.get("model"))
    for index, word in enumerate(args):
        if word == "--provider" and index + 1 < len(args):
            main = args[index + 1].strip().lower()
        elif word.startswith("--provider="):
            main = word.partition("=")[2].strip().lower()
    if main in {"", "auto"}:
        return (Account(Service("Hermes", "its config.yaml"), problem="its configuration names no provider, so it "
                        "takes whichever it finds; name one as model.provider (`hermes model`)"),)
    others: list[Any] = [document.get("delegation"), document.get("fallback_model")]
    fallbacks = document.get("fallback_providers")
    others += fallbacks if isinstance(fallbacks, list) else []
    auxiliary = document.get("auxiliary")
    others += list(auxiliary.values()) if isinstance(auxiliary, Mapping) else []
    providers = dict.fromkeys([main, *(named(block) for block in others)])
    return tuple(_hermes_provider_account(provider, home, hermes_home, env)
                 for provider in providers if provider not in {"", "auto", "main"})


def accounts(runtime: str, *, home: Path, env: Mapping[str, str] | None = None, args: Sequence[str] = (),
             hermes_home: Path | None = None, path: str = "", free: bool = False, owner: str = "") -> tuple[Account, ...]:
    """Whose accounts `runtime` would use for `owner`, whose home is `home`; `owner` '' is the caller. `path` is where
    their CLIs are looked for ('' is the usual), and `free` says the role is on one of OpenRouter's free models."""
    look = {"runtime": runtime, "home": str(home), "env": {str(k): str(v) for k, v in dict(env or {}).items()},
            "args": [str(arg) for arg in args], "hermes_home": str(hermes_home or ""), "path": path, "free": bool(free)}
    if runtime in ("claude-sdk", "claude-glm"):
        return _here(look)  # nothing to read
    try:
        uid = pwd.getpwnam(owner).pw_uid if owner else os.geteuid()
    except KeyError:
        uid = -1
    if uid <= 0:  # no project is root's, so root is never the owner below and looks at no account itself
        return (_untold(runtime, "Switchyard cannot tell whose account it is"),)
    return _here(look) if uid == os.geteuid() else _as_owner(owner, look)


def _untold(runtime: str, why: str, *, unseen: bool = False) -> Account:
    service = {"claude": CLAUDE, "codex": CODEX, "agy": AGY, "copilot": COPILOT}.get(
        runtime, Service(runtime.capitalize(), "its provider's own data settings"))
    return Account(service, problem=why, unseen=unseen)


def _here(look: Mapping[str, Any]) -> tuple[Account, ...]:
    home = Path(look["home"])
    try:
        return _accounts(look["runtime"], home, look["env"], look["args"], Path(look["hermes_home"] or home / ".hermes"),
                         look["path"], look["free"])
    except Unreadable:
        return (_untold(look["runtime"], "its files belong to another account and cannot be read from this one",
                        unseen=_anothers(home)),)


def _anothers(home: Path) -> bool:
    try:
        return home.stat().st_uid != os.geteuid()
    except PermissionError:  # behind a directory that is closed to this account
        return True
    except OSError:
        return False


#: What was answered for another account and when: `switchyard status` asks for each role, and again for the rule.
_OWNER_ANSWERS: dict[tuple[str, str], tuple[float, tuple[Account, ...]]] = {}


def _as_owner(owner: str, look: Mapping[str, Any]) -> tuple[Account, ...]:
    """`_here`, by a process of `owner`'s own. That process is started by programs and with an environment nobody but
    root chooses, and away from the caller's terminal. What the role or its owner chose goes to it as data, on its input,
    and what it answers is checked, since its owner could have written the answer."""
    question = json.dumps(look, sort_keys=True)
    asked, found = _OWNER_ANSWERS.get((owner, question), (0.0, ()))
    if found and time.monotonic() - asked < 60:
        return found
    answer = b""
    process = None
    try:
        process = None if len(question) > ANSWER_LIMIT // 2 else subprocess.Popen(  # more would not fit in the pipe
            [SUDO, "-n", "-H", "-u", owner, "--", sys.executable, "-I", os.path.realpath(__file__)], cwd="/",
            env={"PATH": SYSTEM_PATH, "LANG": "C.UTF-8"}, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        pass
    if process is not None:
        try:
            process.stdin.write(question.encode())
            process.stdin.close()
            # Its owner can stop it and keep the pipe open, so the wait is this side's to end.
            until = time.monotonic() + OWNER_SECONDS + 2
            while len(answer) < ANSWER_LIMIT and select.select([process.stdout], [], [], max(0.0, until - time.monotonic()))[0]:
                part = os.read(process.stdout.fileno(), ANSWER_LIMIT)
                if not part:
                    break
                answer += part
        except OSError:
            pass
        finally:
            for pipe in (process.stdin, process.stdout):
                with contextlib.suppress(OSError):
                    pipe.close()
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(1 if answer else 0)
            if process.returncode is None:
                with contextlib.suppress(OSError):  # sudo is root's, and another caller may not end it
                    process.kill()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    process.wait(1)
    found = _answered(answer) or (_untold(
        str(look["runtime"]), "its files belong to another account, and could not be looked at as that account",
        unseen=os.geteuid() != 0),)  # root may look as anyone, so what root is not told is the owner's doing
    _OWNER_ANSWERS[(owner, question)] = (time.monotonic(), found)
    return found


def _answered(answer: bytes) -> tuple[Account, ...]:
    """The accounts in another process's answer, or () for anything that is not one. `unseen` is not taken from it."""
    def text(value: Any) -> bool:
        return isinstance(value, str) and len(value) <= 400 and (value.isprintable() or not value)

    known = {service.name: service for service in (CLAUDE, CLAUDE_API, CODEX, CODEX_API, AGY, COPILOT, GLM, OPENROUTER, NOUS)}
    found = []
    try:
        for row in json.loads(answer):
            service, training = row["service"], row["training"]
            if not (text(service["name"]) and text(service["page"]) and text(row["problem"]) and training in (None, True, False)
                    and re.fullmatch(r"([0-9a-f]{32})?", row["fingerprint"])):
                return ()
            found.append(Account(known.get(service["name"]) or Service(service["name"], service["page"]), training,
                                 row["fingerprint"], row["problem"]))
    except (ValueError, KeyError, TypeError, RecursionError):
        return ()
    return tuple(found)


def _accounts(runtime: str, home: Path, env: Mapping[str, str], args: Sequence[str], hermes_home: Path, path: str,
              free: bool) -> tuple[Account, ...]:
    if runtime == "claude":
        return (_claude(home, env),)
    if runtime == "claude-sdk":
        return (Account(CLAUDE_API, training=False),)
    if runtime == "codex":
        return (_codex(home, env, path),)
    if runtime == "agy":
        return (_agy(home),)
    if runtime == "copilot":
        return (_copilot(home, env),)
    if runtime == "hermes":
        return _hermes(home, hermes_home, env, args, free)
    if runtime == "claude-glm":
        return (Account(GLM, problem="its terms do not say whether the plan is trained on"),)
    return (Account(Service(runtime, "its provider's own data settings"), problem="nothing is known of its terms"),)


def own_accounts(runtime: str) -> Callable[[], tuple[Account, ...]]:
    """`accounts` for this process's own account, looked at only when asked: what the listener's fallbacks use."""
    return lambda: accounts(runtime, home=Path.home())


# -- the User's answers ---------------------------------------------------------------------------------------------
def confirmations(documents: Iterable[Any]) -> set[tuple[str, str]]:
    """The accounts a person said are not trained on, over every project's record: once per account, not per project."""
    found: set[tuple[str, str]] = set()
    for document in documents:
        block = document.get("commercial") if isinstance(document, Mapping) else None
        answers = block.get("accounts") if isinstance(block, Mapping) else None
        for answer in answers if isinstance(answers, list) else []:
            if isinstance(answer, Mapping) and all(answer.get(key) for key in ("service", "account", "by", "at")):
                found.add((str(answer["service"]), str(answer["account"])))
    return found


def confirm_command(project: str) -> str:
    return f"pkexec switchyard set-commercial {project or '<project>'} --confirm-accounts"


def offer(model: str) -> str:
    """Why a model's own name says it is an offer whose terms allow training, or ''."""
    name = model.strip().lower()
    if name.endswith(":free") or name == "openrouter/free":
        return (f"{model} is a free offer: OpenRouter has a data setting of its own for free models, whose providers may "
                "keep what they are sent and train on it. Use the paid model"
                + (f", {model[:-len(':free')]}" if name.endswith(":free") else ""))
    return ""


def unsettled(account: Account, confirmed: set[tuple[str, str]], project: str) -> str:
    """Why this account may not be used by a commercial project, and what to do about it; '' when it may."""
    name, page = account.service.name, account.service.page
    if account.training is True:
        return f"{name} uses this account's data for training. Turn it off: {page}"
    if account.training is False or (account.fingerprint and (name, account.fingerprint) in confirmed):
        return ""
    if account.problem:
        return f"{name}: {account.problem}. Until then nobody can say that training is off for it"
    return (f"{name}: no program can read whether this account's data is used for training, and nobody has said it is "
            f"off for the account signed in now. The User looks at {page} and answers {confirm_command(project)}")


def main() -> int:
    """The other half of `_as_owner`, already the account it is about: a question on the input, its answer on the output."""
    if os.geteuid() == 0:
        return 1
    signal.alarm(OWNER_SECONDS)
    look = json.load(sys.stdin)
    print(json.dumps([asdict(account) for account in _here(look)]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
