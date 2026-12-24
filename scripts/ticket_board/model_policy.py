"""Which models a project may use, and the one check every choice of a model goes through (SYRD-1092).

A project says whether it is `commercial` -- could it make money -- in root's record of it
(/etc/switchyard/projects/<slug>.json), which no role can write. A project that does not say counts as commercial.
`RULES` holds what follows from the setting; the first is that a commercial project uses no model made by a Chinese
company. It goes by who made a model, never by who hosts it, so GLM on an American host is still GLM, and a model
whose maker is not known is refused. The second is that it uses no provider, plan or model that trains on the project's
data (`training_policy`, SYRD-1097).

Callers: `refusal` for one choice, `violations` for several, `read_policy` for a project's setting. The launcher, the
board service and the listener all import this module, so it imports nothing of theirs.
"""

from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from . import training_policy

#: Where root's records are. Fixed: `SWITCHYARD_PROJECT_REGISTRY_DIR` is a caller's to set, and is not believed here.
REGISTRY_DIR = Path("/etc/switchyard/projects")
#: Root's own additions to the maker table, for a model the built-in table does not know.
CLASSIFICATION_PATH = Path("/etc/switchyard/model-makers.json")
#: The host's local model service's record (SYRD-691), which names the one model it serves.
LOCAL_SERVICE_RECORD = Path("/var/lib/switchyard/local-models/service.json")
#: Who may own any of these files. Only a test, standing in its own records for root's, sets this.
TRUSTED_OWNER_UIDS = frozenset({0})
SETTING_KEY = "commercial"


@dataclass(frozen=True)
class Maker:
    name: str
    chinese: bool = False


@dataclass(frozen=True)
class Policy:
    """A project's setting. `commercial` is what applies; `declared` whether root's record says so."""

    commercial: bool = True
    declared: bool = False
    project: str = ""
    problem: str = ""  # why the record could not be read, or ''
    #: Whether the setting was recorded since accounts are asked about (SYRD-1097). One recorded before keeps running
    #: on the accounts it has, until the User is asked.
    accounts_asked: bool = False

    @property
    def setting(self) -> str:
        value = "yes" if self.commercial else "no"
        return f"commercial: {value}" if self.declared else f"commercial: {value}, not set"


@dataclass(frozen=True)
class Choice:
    """One place a model is chosen: `where` names it for a person."""

    runtime: str
    model: str = ""
    where: str = ""
    local: bool = False  # served on this host by the local model service: no code leaves it
    #: Whose accounts it would use, looked at only when a rule asks; None where nobody can look, as in the board service.
    accounts: Callable[[], Sequence[training_policy.Account]] | None = None
    held: bool = False  # the role runs on those accounts already, so using them is no new choice


ALIBABA = Maker("Alibaba", True)
ZAI = Maker("Z.ai", True)
MOONSHOT = Maker("Moonshot AI", True)
DEEPSEEK = Maker("DeepSeek", True)
MINIMAX = Maker("MiniMax", True)
BYTEDANCE = Maker("ByteDance", True)
XIAOMI = Maker("Xiaomi", True)
STEPFUN = Maker("StepFun", True)
BAIDU = Maker("Baidu", True)
TENCENT = Maker("Tencent", True)
ANT = Maker("Ant Group", True)
ANTHROPIC = Maker("Anthropic")
OPENAI = Maker("OpenAI")
GOOGLE = Maker("Google")
META = Maker("Meta")
MISTRAL = Maker("Mistral AI")

#: A model name's family and its maker, matched at the start of the name, up to a letter.
FAMILIES: dict[str, Maker] = {
    "qwen": ALIBABA, "qwq": ALIBABA, "qvq": ALIBABA,
    "glm": ZAI, "chatglm": ZAI, "codegeex": ZAI,
    "kimi": MOONSHOT, "moonshot": MOONSHOT,
    "deepseek": DEEPSEEK,
    "minimax": MINIMAX, "abab": MINIMAX,
    "doubao": BYTEDANCE, "seed": BYTEDANCE,
    "mimo": XIAOMI,
    "step": STEPFUN,
    "ernie": BAIDU,
    "hunyuan": TENCENT,
    "ling": ANT, "ring": ANT,
    "yi": Maker("01.AI", True),
    "baichuan": Maker("Baichuan", True),
    "internlm": Maker("Shanghai AI Lab", True),
    "longcat": Maker("Meituan", True),
    "kat": Maker("Kuaishou", True),
    "pangu": Maker("Huawei", True),
    "claude": ANTHROPIC, "opus": ANTHROPIC, "sonnet": ANTHROPIC, "haiku": ANTHROPIC, "fable": ANTHROPIC,
    "opusplan": ANTHROPIC,
    "gpt": OPENAI, "chatgpt": OPENAI, "codex": OPENAI, "o1": OPENAI, "o3": OPENAI, "o4": OPENAI,
    "gemini": GOOGLE, "gemma": GOOGLE,
    "llama": META, "codellama": META, "muse": META,
    "mistral": MISTRAL, "mixtral": MISTRAL, "codestral": MISTRAL, "devstral": MISTRAL, "magistral": MISTRAL,
    "ministral": MISTRAL, "pixtral": MISTRAL,
    "grok": Maker("xAI"),
    "command": Maker("Cohere"),
    "nemotron": Maker("NVIDIA"),
    "phi": Maker("Microsoft"),
    "granite": Maker("IBM"),
    "nova": Maker("Amazon"),
    "jamba": Maker("AI21 Labs"),
}
#: Chinese families that are recognised anywhere in a name, so a derivative keeps its maker
#: (`llama-3-deepseek-distill`). The short names above are matched at the start only.
ANYWHERE = frozenset({"qwen", "qwq", "qvq", "deepseek", "glm", "chatglm", "codegeex", "kimi", "moonshot", "doubao",
                      "hunyuan", "baichuan", "internlm", "minimax", "ernie"})
#: A Chinese company's own namespace in a `vendor/model` id. A Western one says nothing: hosts and gateways use it too.
NAMESPACES: dict[str, Maker] = {
    "qwen": ALIBABA, "alibaba": ALIBABA, "tongyi": ALIBABA,
    "z-ai": ZAI, "zai": ZAI, "zai-org": ZAI, "thudm": ZAI, "zhipu": ZAI, "zhipuai": ZAI,
    "moonshot": MOONSHOT, "moonshotai": MOONSHOT,
    "deepseek": DEEPSEEK, "deepseek-ai": DEEPSEEK,
    "minimax": MINIMAX, "minimaxai": MINIMAX,
    "bytedance": BYTEDANCE, "bytedance-seed": BYTEDANCE,
    "xiaomi": XIAOMI, "xiaomimimo": XIAOMI,
    "stepfun": STEPFUN, "stepfun-ai": STEPFUN,
    "baidu": BAIDU, "tencent": TENCENT, "inclusionai": ANT,
    "01-ai": FAMILIES["yi"], "baichuan-inc": FAMILIES["baichuan"], "internlm": FAMILIES["internlm"],
    "meituan": FAMILIES["longcat"], "meituan-longcat": FAMILIES["longcat"], "kwaipilot": FAMILIES["kat"],
    "openbmb": Maker("ModelBest", True), "opengvlab": Maker("Shanghai AI Lab", True),
}
#: A runtime with no model named runs its own default. Hermes runs whatever its owner's configuration names, so it
#: is absent: its maker is not known.
RUNTIME_DEFAULTS: dict[str, Maker] = {
    "claude": ANTHROPIC, "claude-sdk": ANTHROPIC, "codex": OPENAI, "agy": GOOGLE,
    "copilot": Maker("GitHub's default"), "claude-glm": ZAI,
}
#: Bedrock and similar ids spell region and vendor with dots: `us.anthropic.claude-...`.
_DOTTED_PREFIX = re.compile(r"^(?:(?:us|eu|apac|global)\.)?(?:(?:anthropic|meta|amazon|mistral|cohere)\.)?")


def _family(token: str) -> str:
    """The family a name starts with: `qwen3` is `qwen`, `o3` is `o3`, `commander` is nothing."""
    if token[:2] in {"o1", "o3", "o4"} and not token[2:3].isalnum():
        return token[:2]
    letters = re.match(r"[a-z]*", token).group(0)
    return letters if letters in FAMILIES else ""


def _trusted_json(path: Path) -> tuple[Any, str]:
    """(document, ''), (None, '') when there is no file, or (None, why) for one that is not root's alone."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None, ""
    except OSError as exc:
        return None, f"{path} cannot be read ({exc.strerror})"
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid not in TRUSTED_OWNER_UIDS or info.st_mode & 0o022:
            return None, f"{path} is not root's alone to write, so it is not believed"
        with os.fdopen(fd, "r", encoding="utf-8", closefd=False) as handle:
            return json.load(handle), ""
    except (OSError, ValueError) as exc:
        return None, f"{path} cannot be read ({exc})"
    finally:
        os.close(fd)


def classified(model: str) -> Maker | None:
    """The maker root's classification file gives `model`, by its exact id or a prefix ending in `*`."""
    document, _problem = _trusted_json(CLASSIFICATION_PATH)
    models = document.get("models") if isinstance(document, Mapping) else None
    if not isinstance(models, Mapping):
        return None
    wanted = model.strip().lower()
    for key, value in models.items():
        key = str(key).strip().lower()
        matches = wanted.startswith(key[:-1]) if key.endswith("*") and len(key) > 1 else wanted == key
        if matches and isinstance(value, Mapping) and isinstance(value.get("chinese"), bool) and value.get("maker"):
            return Maker(str(value["maker"]), value["chinese"])
    return None


def maker_of(runtime: str, model: str = "") -> Maker | None:
    """Who made `model` on `runtime`, or None when that is not known."""
    wanted = (model or "").strip().lower()
    if not wanted:
        return RUNTIME_DEFAULTS.get((runtime or "").strip().lower())
    *namespaces, name = wanted.split("/")
    name = _DOTTED_PREFIX.sub("", name.split("[")[0].split(":")[0])
    tokens = [token for token in re.split(r"[-_.]", name) if token]
    # In order: a Chinese family anywhere in the name (a derivative keeps its maker), the family the name starts
    # with, then a Chinese company's namespace.
    for token in tokens:
        if _family(token) in ANYWHERE:
            return FAMILIES[_family(token)]
    if tokens and _family(tokens[0]):
        return FAMILIES[_family(tokens[0])]
    for space in namespaces:
        if space in NAMESPACES:
            return NAMESPACES[space]
    return classified(wanted)


def _no_chinese_maker(_policy: Policy, choice: Choice, maker: Maker | None) -> str:
    named = choice.model or f"{choice.runtime}'s own default model"
    if maker is None:
        if not choice.model:
            return (f"{choice.runtime} with no model named runs whatever its own configuration names, so its maker is "
                    "not known; name the model")
        return (f"who made {named} is not known, and a commercial project uses only a model whose maker is known. The "
                f"User classifies it in {CLASSIFICATION_PATH}, root's file: "
                f'{{"models": {{"{choice.model}": {{"maker": "<company>", "chinese": false}}}}}}')
    if maker.chinese:
        return f"{named} is made by {maker.name}, a Chinese company"
    return ""


def _no_training(policy: Policy, choice: Choice, _maker: Maker | None) -> str:
    """An offer known to allow training is refused everywhere. An account is held to its answer only where root's
    record says yes: a project that records nothing keeps the accounts it runs on, as does a role of one whose record is
    older than the question, and `switchyard status` lists them."""
    why = training_policy.offer(choice.model)
    if why or not policy.declared or choice.accounts is None or (choice.held and not policy.accounts_asked):
        return why
    confirmed = confirmed_accounts()
    return next(filter(None, (training_policy.unsettled(account, confirmed, policy.project)
                              for account in choice.accounts())), "")


@dataclass(frozen=True)
class Rule:
    """One thing that follows from a commercial project: `why(policy, choice, maker)` is '' when the choice keeps it."""

    text: str
    why: Callable[[Policy, Choice, Maker | None], str]


#: What a commercial project may not do. A further rule is one more entry here; every caller then applies it.
RULES: tuple[Rule, ...] = (Rule("a commercial project uses no model made by a Chinese company", _no_chinese_maker),
                           Rule(training_policy.RULE, _no_training))


def change_command(project: str, value: str = "no") -> str:
    return f'pkexec switchyard set-commercial {project or "<project>"} {value} --reason-file PATH'


def refusal(policy: Policy, runtime: str, model: str = "", *, local: bool = False, where: str = "",
            accounts: Callable[[], Sequence[training_policy.Account]] | None = None, held: bool = False) -> str:
    """Why this choice is refused on this project, naming the setting and the rule, or "" when it is allowed."""
    if not policy.commercial or local:  # a local model is outside the rules until the User decides otherwise
        return ""
    choice = Choice(runtime=(runtime or "").strip().lower(), model=(model or "").strip(), where=where, local=local,
                    accounts=accounts, held=held)
    maker = maker_of(choice.runtime, choice.model)
    for rule in RULES:
        why = rule.why(policy, choice, maker)
        if why:
            setting = policy.setting + ("" if policy.declared else ", which counts as yes")
            return (f"{where + ': ' if where else ''}{why}. {policy.project or 'This project'} is {setting}, and "
                    f"{rule.text}. Only the User changes the setting: {change_command(policy.project)}")
    return ""


def violations(policy: Policy, choices: Iterable[Choice]) -> list[str]:
    """A refusal for each choice this project's rules do not allow."""
    found = (refusal(policy, c.runtime, c.model, local=c.local, where=c.where, accounts=c.accounts) for c in choices)
    return [why for why in found if why]


def read_policy(project: str, *, registry_dir: Path | None = None) -> Policy:
    """The setting in root's record of `project`. Anything short of a clear `false` there counts as commercial."""
    slug = (project or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", slug):
        return Policy(project=slug)
    document, problem = _trusted_json(Path(registry_dir or REGISTRY_DIR) / f"{slug}.json")
    block = document.get(SETTING_KEY) if isinstance(document, Mapping) else None
    if isinstance(block, Mapping) and isinstance(block.get("value"), bool):
        return Policy(commercial=block["value"], declared=True, project=slug,
                      accounts_asked=isinstance(block.get("accounts"), list))
    return Policy(project=slug, problem=problem)


def confirmed_accounts(*, registry_dir: Path | None = None) -> set[tuple[str, str]]:
    """Every account the User said is not trained on, from root's records of all the projects here (SYRD-1097)."""
    try:
        names = sorted(entry.name for entry in os.scandir(registry_dir or REGISTRY_DIR) if entry.name.endswith(".json"))
    except OSError:
        return set()
    return training_policy.confirmations(_trusted_json(Path(registry_dir or REGISTRY_DIR) / name)[0] for name in names)


def project_refusal(project: str, runtime: str, model: str = "", *, local: bool = False, where: str = "",
                    accounts: Callable[[], Sequence[training_policy.Account]] | None = None, held: bool = False) -> str:
    """`refusal` for a new choice on a project, by the setting root's record holds now."""
    return refusal(read_policy(project), runtime, model, local=local, where=where, accounts=accounts, held=held)


def refuse_introduced(project: str, new: Iterable[Choice], existing: Iterable[Choice]) -> None:
    """Raise ValueError naming each model a change would newly choose and may not."""
    chosen = introduced(new, existing)
    if chosen:
        refused = violations(read_policy(project), chosen)
        if refused:
            raise ValueError("; ".join(refused))


def setting_block(value: bool, *, reason: str, by: str, at: str) -> dict[str, Any]:
    return {"value": bool(value), "reason": reason, "by": by, "at": at}


def workflow_choices(document: Mapping[str, Any] | None) -> list[Choice]:
    """The models a workflow document chooses: each role's declared fallbacks, and a role put on a runtime that is
    one maker's by itself (`claude-glm`). A role's own model is in the launcher's configuration, not here."""
    out: list[Choice] = []
    for role in (document or {}).get("roles") or []:
        if not isinstance(role, Mapping):
            continue
        name = str(role.get("name") or "")
        if role.get("runtime") == "claude-glm":
            out.append(Choice("claude-glm", where=f"{name}'s runtime"))
        fallbacks = role.get("fallbacks")
        entries = fallbacks.get("entries") if isinstance(fallbacks, Mapping) else fallbacks
        for entry in entries if isinstance(entries, list) else []:
            if isinstance(entry, Mapping):
                out.append(Choice(str(entry.get("runtime") or ""), str(entry.get("model") or ""),
                                  where=f"{name}'s fallback"))
    return out


def served_local_model() -> str:
    """The model this host's local model service serves, by root's record; '' when there is none."""
    document, _problem = _trusted_json(LOCAL_SERVICE_RECORD)
    model = document.get("model") if isinstance(document, Mapping) else None
    return str(model.get("id") or "") if isinstance(model, Mapping) else ""


def mapping_choices(mappings: Mapping[str, Any] | None) -> list[Choice]:
    """The models a project's complexity levels choose. A Hermes level naming the model this host serves is local:
    it is what a role on the local model service takes, and any other role is checked again when a level is applied."""
    served = served_local_model()
    out: list[Choice] = []
    for key, levels in (mappings or {}).items():
        for level, spec in (levels or {}).items() if isinstance(levels, Mapping) else []:
            model = str(spec.get("model") or "").strip() if isinstance(spec, Mapping) else ""
            if model:
                runtime = str(key).split(":")[0]
                out.append(Choice(runtime, model, where=f"complexity level {level} for {key}",
                                  local=runtime == "hermes" and model == served))
    return out


def introduced(new: Iterable[Choice], existing: Iterable[Choice]) -> list[Choice]:
    """The choices `new` makes that `existing` had not: what a change chooses, as against what it carries along."""
    held = {(c.where, c.runtime, c.model) for c in existing}
    return [c for c in new if (c.where, c.runtime, c.model) not in held]
