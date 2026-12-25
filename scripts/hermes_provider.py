"""Where a Hermes setup sends its requests: OpenRouter, somewhere else, or not to be told from it (SYRD-1141).

It follows Hermes 0.15.2 (`resolve_runtime_provider` in `hermes_cli/runtime_provider.py`), and
`tests/hermes_default_model_test.py` holds it against the installed Hermes. What is easily read wrong:

- **An address alone does not count.** With no `provider`, Hermes takes the OpenRouter key and ignores `base_url`. It
  uses the address with `provider: auto`, and with `custom` and the names for local servers. Those without an address
  go to OpenRouter as well.
- **A name of the setup's own** (`custom_providers`, `providers`) goes where its entry says, which may be OpenRouter.
- **`${NAME}`** is filled in from Hermes's environment, which is not read here.

Only a setup seen to go elsewhere is `ELSEWHERE`; a provider this module has never heard of is `UNSETTLED`.
"""

from __future__ import annotations

from typing import Any, Iterator, Mapping
from urllib.parse import urlsplit

OPENROUTER, ELSEWHERE, UNSETTLED = "openrouter", "elsewhere", "unsettled"
#: Hermes's names for an address of one's own.
OWN_ADDRESS = frozenset("custom local ollama vllm llamacpp llama.cpp llama-cpp".split())
#: Hermes's names for every other provider it knows, each with an address of its own.
OTHERS = frozenset("""
    alibaba alibaba-cloud dashscope qwen-dashscope alibaba-coding alibaba-coding-plan alibaba_coding alibaba_coding_plan
    dashscope-coding amazon amazon-bedrock aws aws-bedrock bedrock anthropic claude claude-code claude-oauth arcee
    arcee-ai arceeai azure azure-ai azure-ai-foundry azure-foundry codex openai-codex openai_codex copilot github
    github-copilot github-model github-models copilot-acp copilot-acp-agent github-copilot-acp deepseek deepseek-chat
    gemini google google-ai-studio google-gemini gemini-cli gemini-oauth google-gemini-cli glm z-ai z.ai zai zhipu gmi
    gmi-cloud gmicloud go opencode-go opencode-go-sub opencode_go grok x-ai x.ai xai grok-oauth x-ai-oauth
    xai-grok-oauth xai-oauth hf hugging-face huggingface huggingface-hub kilo kilo-code kilo-gateway kilocode kimi
    kimi-coding kimi-for-coding moonshot kimi-cn kimi-coding-cn moonshot-cn lm-studio lm_studio lmstudio mimo xiaomi
    xiaomi-mimo mini-max minimax minimax-china minimax-cn minimax_cn minimax-global minimax-oauth minimax-oauth-io
    minimax-portal minimax_oauth nous nous-portal nousresearch novita novita-ai novitaai nvidia nvidia-nim ollama-cloud
    ollama_cloud openai-api opencode opencode-zen opencode_zen zen qwen qwen-cli qwen-oauth qwen-portal step stepfun
    stepfun-coding-plan tencent tencent-cloud tencent-tokenhub tencentmaas tokenhub
""".split())
_ADDRESS_KEYS = ("base_url", "baseUrl", "url", "api")


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _is_openrouter(address: str) -> bool:
    return "openrouter.ai" in address.lower()


def _is_this_host(address: str) -> bool:
    try:
        host = urlsplit(address if "//" in address else f"//{address}").hostname
    except ValueError:
        return False
    return (host or "").rstrip(".") in ("localhost", "127.0.0.1", "::1", "0.0.0.0")


def _entries(document: Mapping[str, Any]) -> Iterator[tuple[set[str], list[str]]]:
    """The names and addresses of each provider the setup describes itself; Hermes skips one without an address."""
    keyed, listed = document.get("providers"), document.get("custom_providers")
    found = [(str(key), entry) for key, entry in keyed.items()] if isinstance(keyed, dict) else []
    found += [("", entry) for entry in listed] if isinstance(listed, list) else []
    for key, entry in found:
        if not isinstance(entry, dict):
            continue
        addresses = [address for name in _ADDRESS_KEYS if (address := _text(entry.get(name)))]
        names = {name.strip().lower().replace(" ", "-") for name in (key, _text(entry.get("name")), _text(entry.get("provider_key")))}
        if addresses:
            yield names - {""}, addresses


def destination(document: Mapping[str, Any], *, provider: str = "") -> str:
    """Where Hermes sends the main model's requests with this config.yaml. `provider`: one its arguments name."""
    section = document.get("model")
    section = section if isinstance(section, dict) else {}
    # Hermes takes these from the top level where the `model` section leaves them out.
    configured, address = (_text(section.get(key) or document.get(key)) for key in ("provider", "base_url"))
    configured = configured.lower()
    asked = provider.strip().lower() or configured
    if asked == "openrouter":
        return OPENROUTER
    if "${" in asked or "${" in address:
        return UNSETTLED
    if asked in ("", "auto"):
        # `auto` has to stand in the setup for its address to count.
        return ELSEWHERE if asked == configured == "auto" and address and not _is_openrouter(address) else OPENROUTER
    if asked != "custom":
        name = asked.removeprefix("custom:").strip().replace(" ", "-")
        own = [(names, addresses) for names, addresses in _entries(document)
               if name in names or any("${" in held for held in names)]
        if any(_is_openrouter(address) for names, addresses in own for address in addresses if name in names):
            return OPENROUTER
        if own:
            unread = any("${" in word for names, addresses in own for word in (*names, *addresses))
            return UNSETTLED if unread else ELSEWHERE
    if asked == "or":
        return OPENROUTER
    if asked in OWN_ADDRESS:
        used = address and not _is_openrouter(address) and (configured in OWN_ADDRESS or _is_this_host(address))
        return ELSEWHERE if used else OPENROUTER
    # Several of the others take an address from the setup, so one of OpenRouter's leaves it open.
    return ELSEWHERE if asked in OTHERS and not _is_openrouter(address) else UNSETTLED
