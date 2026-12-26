"""Which hosts and accounts a project may use, and the one check every choice of a model goes through (SYRD-1092, SYRD-1180).

A project says whether it is `commercial` -- could it make money -- in root's record of it
(/etc/switchyard/projects/<slug>.json), which no role can write. A project that does not say counts as commercial.
`RULES` holds what follows from the setting:

1. A commercial project uses no host run by a Chinese company, no host that passes requests on to other operators
   without enforceable host restriction, and no host that is not known (SYRD-1180). It goes by where the requests are
   sent (a `claude-glm` role's endpoint, Hermes's provider), never by who made the model. OpenRouter passes requests on
   to many hosts, Chinese ones too, so it is accepted only when the request itself is limited to allowed hosts
   (`provider_routing.only`).
2. A commercial project uses no provider, plan or model that trains on the project's data (`training_policy`, SYRD-1097).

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
from urllib import parse as urllib_parse

from . import training_policy

#: Where root's records are. Fixed: `SWITCHYARD_PROJECT_REGISTRY_DIR` is a caller's to set, and is not believed here.
REGISTRY_DIR = Path("/etc/switchyard/projects")
#: The host's local model service's record (SYRD-691), which names the one model it serves.
LOCAL_SERVICE_RECORD = Path("/var/lib/switchyard/local-models/service.json")
#: Who may own any of these files. Only a test, standing in its own records for root's, sets this.
TRUSTED_OWNER_UIDS = frozenset({0})
SETTING_KEY = "commercial"


@dataclass(frozen=True)
class Host:
    name: str
    chinese: bool = False
    forwards: bool = False  # passes requests on to other/decentralized operators without enforceable restriction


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
    endpoint: str = ""  # declared endpoint URL (e.g. a `claude-glm` role's endpoint)


# -- host table (SYRD-1180) ----------------------------------------------------------------------------------------

# Chinese companies (including Singapore-incorporated subsidiaries).
ZAI_HOST = Host("Z.ai", True)
BYTEPLUS_HOST = Host("BytePlus", True)
ALIBABA_HOST = Host("Alibaba Cloud", True)
DEEPSEEK_HOST = Host("DeepSeek", True)
MOONSHOT_HOST = Host("Moonshot AI", True)
MINIMAX_HOST = Host("MiniMax", True)
STEPFUN_HOST = Host("StepFun", True)
XIAOMI_HOST = Host("Xiaomi", True)
TENCENT_HOST = Host("Tencent Cloud", True)
BAIDU_HOST = Host("Baidu", True)
SILICONFLOW_HOST = Host("SiliconFlow", True)
ZERO_ONE_HOST = Host("01.AI", True)
BAICHUAN_HOST = Host("Baichuan", True)

# Forwarding / proxy / decentralized hosts (pass requests on to other operators; refused on commercial projects).
NOUS_HOST = Host("Nous Research", forwards=True)
HUGGINGFACE_HOST = Host("Hugging Face", forwards=True)
CHUTES_HOST = Host("Chutes", forwards=True)
VENICE_HOST = Host("Venice", forwards=True)
PERPLEXITY_HOST = Host("Perplexity", forwards=True)
ARCEE_HOST = Host("Arcee AI", forwards=True)
HYPERBOLIC_HOST = Host("Hyperbolic", forwards=True)
PARASAIL_HOST = Host("Parasail", forwards=True)
TOGETHER_HOST = Host("Together AI", forwards=True)
DEEPINFRA_HOST = Host("DeepInfra", forwards=True)
FIREWORKS_HOST = Host("Fireworks AI", forwards=True)
AI21_HOST = Host("AI21 Labs", forwards=True)

# Allowed (non-Chinese, direct-operator) hosts.
ANTHROPIC_HOST = Host("Anthropic")
OPENAI_HOST = Host("OpenAI")
GOOGLE_HOST = Host("Google")
GITHUB_HOST = Host("GitHub")
OLLAMA_HOST = Host("Ollama")
FIREWORKS_US_HOST = Host("Fireworks AI (US)")
GROQ_HOST = Host("Groq")
CEREBRAS_HOST = Host("Cerebras")
SAMBANOVA_HOST = Host("SambaNova")
MISTRAL_HOST = Host("Mistral AI")
XAI_HOST = Host("xAI")
COHERE_HOST = Host("Cohere")
AMAZON_HOST = Host("Amazon Bedrock")
AZURE_HOST = Host("Microsoft Azure")
NEBIUS_HOST = Host("Nebius")
SCALEWAY_HOST = Host("Scaleway")
OVH_HOST = Host("OVHcloud")
FRIENDLI_HOST = Host("FriendliAI")
CRUSOE_HOST = Host("Crusoe")

#: Runtimes that always send requests to one known host. `claude-glm` and `hermes` depend on endpoint/provider config.
RUNTIME_HOSTS: dict[str, Host] = {
    "claude": ANTHROPIC_HOST,
    "claude-sdk": ANTHROPIC_HOST,
    "codex": OPENAI_HOST,
    "agy": GOOGLE_HOST,
    "copilot": GITHUB_HOST,
}

#: Host domains (matched by exact host or `.domain` suffix).
HOST_DOMAINS: dict[str, Host] = {
    # Chinese providers
    "z.ai": ZAI_HOST, "bigmodel.cn": ZAI_HOST, "zhipuai.cn": ZAI_HOST,
    "byteplus.com": BYTEPLUS_HOST, "bytepluses.com": BYTEPLUS_HOST,
    "volces.com": BYTEPLUS_HOST, "volcengine.com": BYTEPLUS_HOST, "bytedance.com": BYTEPLUS_HOST,
    "alibabacloud.com": ALIBABA_HOST, "aliyuncs.com": ALIBABA_HOST, "modelscope.cn": ALIBABA_HOST,
    "deepseek.com": DEEPSEEK_HOST,
    "moonshot.ai": MOONSHOT_HOST, "moonshot.cn": MOONSHOT_HOST,
    "minimax.io": MINIMAX_HOST, "minimaxi.com": MINIMAX_HOST, "minimax.chat": MINIMAX_HOST,
    "stepfun.com": STEPFUN_HOST, "stepfun.ai": STEPFUN_HOST,
    "xiaomimimo.com": XIAOMI_HOST, "xiaomi.com": XIAOMI_HOST,
    "tencent.com": TENCENT_HOST, "tencentcloudapi.com": TENCENT_HOST,
    "baidu.com": BAIDU_HOST, "baidubce.com": BAIDU_HOST,
    "siliconflow.cn": SILICONFLOW_HOST, "siliconflow.com": SILICONFLOW_HOST,
    "01.ai": ZERO_ONE_HOST, "lingyiwanwu.com": ZERO_ONE_HOST,
    "baichuan-ai.com": BAICHUAN_HOST,
    # Forwarding / proxy / decentralized hosts (refused on commercial projects)
    "nousresearch.com": NOUS_HOST,
    "huggingface.co": HUGGINGFACE_HOST,
    "chutes.ai": CHUTES_HOST,
    "venice.ai": VENICE_HOST,
    "perplexity.ai": PERPLEXITY_HOST,
    "arcee.ai": ARCEE_HOST,
    "hyperbolic.xyz": HYPERBOLIC_HOST,
    "parasail.io": PARASAIL_HOST,
    "together.xyz": TOGETHER_HOST, "together.ai": TOGETHER_HOST,
    "deepinfra.com": DEEPINFRA_HOST,
    "fireworks.ai": FIREWORKS_HOST,
    "ai21.com": AI21_HOST,
    # Allowed hosts (exact service domains only for multi-tenant clouds so customer VMs/functions are refused)
    "us.api.fireworks.ai": FIREWORKS_US_HOST,
    "ollama.com": OLLAMA_HOST,
    "anthropic.com": ANTHROPIC_HOST,
    "openai.com": OPENAI_HOST,
    "googleapis.com": GOOGLE_HOST, "google.com": GOOGLE_HOST,
    "github.com": GITHUB_HOST, "githubcopilot.com": GITHUB_HOST,
    "groq.com": GROQ_HOST,
    "cerebras.ai": CEREBRAS_HOST,
    "sambanova.ai": SAMBANOVA_HOST,
    "mistral.ai": MISTRAL_HOST,
    "x.ai": XAI_HOST,
    "cohere.com": COHERE_HOST, "cohere.ai": COHERE_HOST,
    "nebius.com": NEBIUS_HOST, "nebius.ai": NEBIUS_HOST,
    "api.scaleway.ai": SCALEWAY_HOST,
    "endpoints.kepler.ai.cloud.ovh.net": OVH_HOST,
    "friendli.ai": FRIENDLI_HOST,
    "crusoe.ai": CRUSOE_HOST, "crusoecloud.com": CRUSOE_HOST,
}

#: Exact managed model-service hostname patterns for multi-tenant clouds (never matches customer VMs/functions).
_SERVICE_DOMAIN_PATTERNS: tuple[tuple[re.Pattern[str], Host], ...] = (
    (re.compile(r"^bedrock(?:-runtime)?(?:-fips)?\.[a-z0-9-]+\.amazonaws\.com$"), AMAZON_HOST),
    (re.compile(r"^[a-z0-9-]+\.(?:openai|cognitiveservices|(?:services|models)\.ai)\.azure\.com$"), AZURE_HOST),
)

#: Hermes provider names and OpenRouter `provider.only` slugs (normalized lowercase, hyphens).
PROVIDER_HOSTS: dict[str, Host] = {
    # Chinese providers
    "glm": ZAI_HOST, "z-ai": ZAI_HOST, "z.ai": ZAI_HOST, "zai": ZAI_HOST, "zhipu": ZAI_HOST, "zhipuai": ZAI_HOST,
    "byteplus": BYTEPLUS_HOST, "bytedance": BYTEPLUS_HOST, "volcengine": BYTEPLUS_HOST,
    "alibaba": ALIBABA_HOST, "alibaba-cloud": ALIBABA_HOST, "dashscope": ALIBABA_HOST,
    "qwen-dashscope": ALIBABA_HOST, "alibaba-coding": ALIBABA_HOST, "alibaba-coding-plan": ALIBABA_HOST,
    "dashscope-coding": ALIBABA_HOST, "qwen": ALIBABA_HOST, "qwen-cli": ALIBABA_HOST,
    "qwen-oauth": ALIBABA_HOST, "qwen-portal": ALIBABA_HOST,
    "deepseek": DEEPSEEK_HOST, "deepseek-chat": DEEPSEEK_HOST,
    "kimi": MOONSHOT_HOST, "kimi-coding": MOONSHOT_HOST, "kimi-for-coding": MOONSHOT_HOST,
    "moonshot": MOONSHOT_HOST, "moonshotai": MOONSHOT_HOST, "kimi-cn": MOONSHOT_HOST,
    "kimi-coding-cn": MOONSHOT_HOST, "moonshot-cn": MOONSHOT_HOST,
    "minimax": MINIMAX_HOST, "mini-max": MINIMAX_HOST, "minimax-china": MINIMAX_HOST, "minimax-cn": MINIMAX_HOST,
    "minimax-global": MINIMAX_HOST, "minimax-oauth": MINIMAX_HOST, "minimax-oauth-io": MINIMAX_HOST,
    "minimax-portal": MINIMAX_HOST,
    "step": STEPFUN_HOST, "stepfun": STEPFUN_HOST, "stepfun-coding-plan": STEPFUN_HOST,
    "mimo": XIAOMI_HOST, "xiaomi": XIAOMI_HOST, "xiaomi-mimo": XIAOMI_HOST,
    "tencent": TENCENT_HOST, "tencent-cloud": TENCENT_HOST, "tencent-tokenhub": TENCENT_HOST,
    "tencentmaas": TENCENT_HOST, "tokenhub": TENCENT_HOST,
    "baidu": BAIDU_HOST, "qianfan": BAIDU_HOST,
    "siliconflow": SILICONFLOW_HOST,
    # Forwarding / proxy / decentralized hosts (refused on commercial projects)
    "nous": NOUS_HOST, "nous-portal": NOUS_HOST, "nousresearch": NOUS_HOST,
    "hf": HUGGINGFACE_HOST, "hugging-face": HUGGINGFACE_HOST, "huggingface": HUGGINGFACE_HOST,
    "huggingface-hub": HUGGINGFACE_HOST,
    "chutes": CHUTES_HOST,
    "venice": VENICE_HOST,
    "perplexity": PERPLEXITY_HOST,
    "arcee": ARCEE_HOST, "arcee-ai": ARCEE_HOST, "arceeai": ARCEE_HOST,
    "hyperbolic": HYPERBOLIC_HOST,
    "parasail": PARASAIL_HOST,
    "together": TOGETHER_HOST, "together-ai": TOGETHER_HOST,
    "deepinfra": DEEPINFRA_HOST,
    "fireworks": FIREWORKS_HOST, "fireworks-ai": FIREWORKS_HOST,
    "ai21": AI21_HOST,
    # Allowed hosts
    "anthropic": ANTHROPIC_HOST, "claude": ANTHROPIC_HOST, "claude-code": ANTHROPIC_HOST, "claude-oauth": ANTHROPIC_HOST,
    "openai": OPENAI_HOST, "openai-api": OPENAI_HOST, "codex": OPENAI_HOST, "openai-codex": OPENAI_HOST,
    "google": GOOGLE_HOST, "gemini": GOOGLE_HOST, "google-ai-studio": GOOGLE_HOST, "google-gemini": GOOGLE_HOST,
    "gemini-cli": GOOGLE_HOST, "gemini-oauth": GOOGLE_HOST, "google-gemini-cli": GOOGLE_HOST,
    "google-vertex": GOOGLE_HOST, "vertex": GOOGLE_HOST,
    "copilot": GITHUB_HOST, "github": GITHUB_HOST, "github-copilot": GITHUB_HOST,
    "copilot-acp": GITHUB_HOST, "copilot-acp-agent": GITHUB_HOST, "github-copilot-acp": GITHUB_HOST,
    "ollama-cloud": OLLAMA_HOST,
    "groq": GROQ_HOST,
    "cerebras": CEREBRAS_HOST,
    "sambanova": SAMBANOVA_HOST,
    "mistral": MISTRAL_HOST, "mistral-ai": MISTRAL_HOST,
    "grok": XAI_HOST, "x-ai": XAI_HOST, "x.ai": XAI_HOST, "xai": XAI_HOST,
    "grok-oauth": XAI_HOST, "x-ai-oauth": XAI_HOST, "xai-grok-oauth": XAI_HOST, "xai-oauth": XAI_HOST,
    "cohere": COHERE_HOST,
    "amazon": AMAZON_HOST, "amazon-bedrock": AMAZON_HOST, "aws": AMAZON_HOST, "aws-bedrock": AMAZON_HOST,
    "bedrock": AMAZON_HOST,
    "azure": AZURE_HOST, "azure-ai": AZURE_HOST, "azure-ai-foundry": AZURE_HOST, "azure-foundry": AZURE_HOST,
    "nebius": NEBIUS_HOST, "nebius-ai": NEBIUS_HOST,
    "scaleway": SCALEWAY_HOST,
    "ovhcloud": OVH_HOST, "ovh": OVH_HOST,
    "friendli": FRIENDLI_HOST,
    "crusoe": CRUSOE_HOST,
}

#: Known training_policy.Service names mapped to their host (for accounts that do not set `account.host`).
_SERVICE_HOSTS: dict[str, Host | str] = {
    training_policy.CLAUDE.name: ANTHROPIC_HOST,
    training_policy.CLAUDE_API.name: ANTHROPIC_HOST,
    training_policy.CODEX.name: OPENAI_HOST,
    training_policy.CODEX_API.name: OPENAI_HOST,
    training_policy.AGY.name: GOOGLE_HOST,
    training_policy.COPILOT.name: GITHUB_HOST,
    training_policy.OLLAMA.name: OLLAMA_HOST,
    training_policy.GLM.name: ZAI_HOST,
    training_policy.NOUS.name: NOUS_HOST,
    training_policy.OPENROUTER.name: "openrouter",
}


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


def host_of_domain(hostname: str) -> Host | None:
    """Who runs `hostname`, by exact service pattern, exact domain, or parent domain, or None when not known."""
    host = (hostname or "").strip().lower().rstrip(".")
    if not host:
        return None
    for pattern, owner in _SERVICE_DOMAIN_PATTERNS:
        if pattern.fullmatch(host):
            return owner
    parts = host.split(".")
    for index in range(len(parts)):
        candidate = ".".join(parts[index:])
        if candidate in HOST_DOMAINS:
            return HOST_DOMAINS[candidate]
    return None


def host_of_url(url: str) -> tuple[str, Host | None]:
    """`(hostname, Host | None)` for an endpoint URL."""
    text = (url or "").strip()
    if not text:
        return "", None
    try:
        hostname = (urllib_parse.urlparse(text if "://" in text else f"https://{text}").hostname or "").lower()
    except ValueError:
        return "", None
    return hostname, host_of_domain(hostname)


#: Valid OpenRouter `provider_routing.only` entry: provider slug with optional `/variant` suffix.
_OPENROUTER_ONLY_SLUG = re.compile(r"^[a-z0-9][a-z0-9._-]*(?:/[a-z0-9][a-z0-9._-]*)?$", re.I)


def host_of_provider(name: str) -> Host | None:
    """Who runs a Hermes provider name, OpenRouter provider slug, or hostname; None when not known."""
    raw = (name or "").strip().lower()
    if not raw:
        return None
    if "://" in raw:
        return host_of_url(raw)[1]
    if not _OPENROUTER_ONLY_SLUG.fullmatch(raw):
        return None
    # OpenRouter provider slugs may carry a quantization/variant suffix (`deepinfra/fp8`, `together/bf16`).
    slug = raw.split("/", 1)[0]
    normalized = slug.replace("_", "-")
    if normalized in PROVIDER_HOSTS:
        return PROVIDER_HOSTS[normalized]
    if "." in slug:
        return host_of_domain(slug)
    return None


def is_openrouter_host(value: str) -> bool:
    raw = (value or "").strip().lower()
    if raw in {"openrouter", "or"}:
        return True
    hostname, _ = host_of_url(raw)
    return hostname == "openrouter.ai" or hostname.endswith(".openrouter.ai")


def openrouter_only_refusal(only_hosts: Sequence[str]) -> str:
    """Why OpenRouter's onward routing (`provider_routing.only`) is refused on a commercial project, or ''."""
    cleaned = [str(item).strip() for item in only_hosts if str(item).strip()]
    if not cleaned:
        return ("OpenRouter passes requests on to many hosts, Chinese ones too; limit provider_routing.only in "
                "Hermes's config.yaml to allowed hosts")
    for slug in cleaned:
        if not _OPENROUTER_ONLY_SLUG.fullmatch(slug):
            return f"OpenRouter's provider_routing.only names {slug!r}, which is not a valid provider slug"
        if is_openrouter_host(slug):
            return ("OpenRouter's provider_routing.only names OpenRouter itself rather than an allowed host")
        host = host_of_provider(slug)
        if host is None:
            return (f"OpenRouter's provider_routing.only names {slug}, whose operator is not known, and a commercial "
                    "project uses only a host whose operator is known")
        if host.chinese:
            return f"OpenRouter's provider_routing.only names {slug}, which is run by {host.name}, a Chinese company"
        if host.forwards:
            return (f"OpenRouter's provider_routing.only names {slug} ({host.name}), which passes requests on to other "
                    "hosts, and Switchyard cannot limit to whom")
    return ""


def _host_refusal(label: str, host: Host | None) -> str:
    if host is None:
        return (f"who runs {label} is not known, and a commercial project uses only a host whose operator is known")
    if host.chinese:
        return f"{label} is run by {host.name}, a Chinese company"
    if host.forwards:
        return f"{label} ({host.name}) passes requests on to other hosts, and Switchyard cannot limit to whom"
    return ""


def _no_chinese_host(_policy: Policy, choice: Choice) -> str:
    """Rule 1 (SYRD-1180): no host run by a Chinese company, and no host that is not known."""
    if choice.runtime in RUNTIME_HOSTS:
        return ""
    if choice.runtime == "claude-glm":
        endpoint = choice.endpoint.strip()
        if not endpoint and choice.accounts is not None:
            for account in choice.accounts():
                if account.host:
                    endpoint = account.host
                    break
        if not endpoint:
            return "claude-glm declares no endpoint, so its host is not known"
        hostname, host = host_of_url(endpoint)
        if not hostname:
            return f"claude-glm endpoint {endpoint!r} has no valid host"
        if is_openrouter_host(hostname):
            return ("OpenRouter passes requests on to many hosts, Chinese ones too, and claude-glm cannot restrict "
                    "OpenRouter's onward routing")
        return _host_refusal(hostname, host)
    if choice.runtime == "hermes":
        if not choice.model:
            return "hermes with no model named cannot be checked on a commercial project; name the model"
        if choice.endpoint:
            hostname, host = host_of_url(choice.endpoint)
            if is_openrouter_host(hostname or choice.endpoint):
                return openrouter_only_refusal(())
            return _host_refusal(hostname or choice.endpoint, host)
        if choice.accounts is None:
            return ""  # board service / pre-account plan: cannot read Hermes's config.yaml here
        found = choice.accounts()
        if not found:
            return ""
        for account in found:
            if account.unseen:
                continue
            target = account.host.strip()
            if not target:
                fallback = _SERVICE_HOSTS.get(account.service.name)
                if fallback == "openrouter":
                    why = openrouter_only_refusal(account.only_hosts)
                    if why:
                        return why
                    continue
                if isinstance(fallback, Host):
                    why = _host_refusal(account.service.name, fallback)
                    if why:
                        return why
                    continue
                detail = f": {account.problem}" if account.problem else ""
                return f"Hermes's host is not known{detail}"
            if is_openrouter_host(target):
                why = openrouter_only_refusal(account.only_hosts)
                if why:
                    return why
                continue
            label = host_of_url(target)[0] if "://" in target else target
            why = _host_refusal(label, host_of_provider(target))
            if why:
                return why
        return ""
    return _host_refusal(choice.runtime or "this runtime", None)


def _no_training(policy: Policy, choice: Choice) -> str:
    """Rule 2 (SYRD-1097): no provider, plan or model that trains on the project's data.

    An offer known to allow training (or Hermes with no model named, which may take a free offer) is refused everywhere.
    An account is held to its answer only where root's record says yes: a project that records nothing keeps the
    accounts it runs on, as does a role of one whose record is older than the question, and `switchyard status` lists
    them.
    """
    if choice.runtime == "hermes" and not choice.model:
        return ("hermes with no model named runs whatever its own configuration names, which may be a free offer "
                "or another model that trains on the project's data; name the model")
    why = training_policy.offer(choice.model)
    if why or not policy.declared or choice.accounts is None or (choice.held and not policy.accounts_asked):
        return why
    confirmed = confirmed_accounts()
    return next(filter(None, (training_policy.unsettled(account, confirmed, policy.project)
                              for account in choice.accounts())), "")


@dataclass(frozen=True)
class Rule:
    """One thing that follows from a commercial project: `why(policy, choice)` is '' when the choice keeps it."""

    text: str
    why: Callable[[Policy, Choice], str]


#: What a commercial project may not do. A further rule is one more entry here; every caller then applies it.
RULES: tuple[Rule, ...] = (
    Rule("a commercial project uses no host run by a Chinese company, and no host that is not known", _no_chinese_host),
    Rule(training_policy.RULE, _no_training),
)


def change_command(project: str, value: str = "no") -> str:
    return f'pkexec switchyard set-commercial {project or "<project>"} {value} --reason-file PATH'


def refusal(policy: Policy, runtime: str, model: str = "", *, local: bool = False, where: str = "",
            accounts: Callable[[], Sequence[training_policy.Account]] | None = None, held: bool = False,
            endpoint: str = "") -> str:
    """Why this choice is refused on this project, naming the setting and the rule, or "" when it is allowed."""
    if not policy.commercial or local:  # a local model is outside the rules until the User decides otherwise
        return ""
    choice = Choice(runtime=(runtime or "").strip().lower(), model=(model or "").strip(), where=where, local=local,
                    accounts=accounts, held=held, endpoint=(endpoint or "").strip())
    for rule in RULES:
        why = rule.why(policy, choice)
        if why:
            setting = policy.setting + ("" if policy.declared else ", which counts as yes")
            return (f"{where + ': ' if where else ''}{why}. {policy.project or 'This project'} is {setting}, and "
                    f"{rule.text}. Only the User changes the setting: {change_command(policy.project)}")
    return ""


def violations(policy: Policy, choices: Iterable[Choice]) -> list[str]:
    """A refusal for each choice this project's rules do not allow."""
    found = (refusal(policy, c.runtime, c.model, local=c.local, where=c.where, accounts=c.accounts,
                     endpoint=c.endpoint) for c in choices)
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
                    accounts: Callable[[], Sequence[training_policy.Account]] | None = None, held: bool = False,
                    endpoint: str = "") -> str:
    """`refusal` for a new choice on a project, by the setting root's record holds now."""
    return refusal(read_policy(project), runtime, model, local=local, where=where, accounts=accounts, held=held,
                   endpoint=endpoint)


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
    """The models and endpoints a workflow document chooses: each `claude-glm` role's endpoint, and each role's
    declared fallbacks. A role's own model is in the launcher's configuration, not here."""
    out: list[Choice] = []
    for role in (document or {}).get("roles") or []:
        if not isinstance(role, Mapping):
            continue
        name = str(role.get("name") or "")
        endpoint = str(role.get("endpoint") or "").strip()
        if role.get("runtime") == "claude-glm":
            out.append(Choice("claude-glm", where=f"{name}'s runtime", endpoint=endpoint))
        fallbacks = role.get("fallbacks")
        entries = fallbacks.get("entries") if isinstance(fallbacks, Mapping) else fallbacks
        for entry in entries if isinstance(entries, list) else []:
            if isinstance(entry, Mapping):
                rt = str(entry.get("runtime") or "")
                out.append(Choice(rt, str(entry.get("model") or ""), where=f"{name}'s fallback",
                                  endpoint=endpoint if rt == "claude-glm" else ""))
    return out


def served_local_model() -> str:
    """The model this host's local model service serves, by root's record; '' when there is none."""
    document, _problem = _trusted_json(LOCAL_SERVICE_RECORD)
    model = document.get("model") if isinstance(document, Mapping) else None
    return str(model.get("id") or "") if isinstance(model, Mapping) else ""


def mapping_choices(mappings: Mapping[str, Any] | None, *, endpoints: Mapping[str, str] | None = None) -> list[Choice]:
    """The models a project's complexity levels choose. A Hermes level naming the model this host serves is local:
    it is what a role on the local model service takes, and any other role is checked again when a level is applied."""
    served = served_local_model()
    out: list[Choice] = []
    for key, levels in (mappings or {}).items():
        for level, spec in (levels or {}).items() if isinstance(levels, Mapping) else []:
            model = str(spec.get("model") or "").strip() if isinstance(spec, Mapping) else ""
            if model:
                runtime = str(key).split(":")[0]
                endpoint = str((endpoints or {}).get(runtime) or "")
                out.append(Choice(runtime, model, where=f"complexity level {level} for {key}",
                                  local=runtime == "hermes" and model == served, endpoint=endpoint))
    return out


def introduced(new: Iterable[Choice], existing: Iterable[Choice]) -> list[Choice]:
    """The choices `new` makes that `existing` had not: what a change chooses, as against what it carries along."""
    held = {(c.where, c.runtime, c.model, c.endpoint) for c in existing}
    return [c for c in new if (c.where, c.runtime, c.model, c.endpoint) not in held]
