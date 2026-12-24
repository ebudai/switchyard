"""Per-ticket complexity (1 to 3): model/effort resolution, validation, CLI helpers, and report formatting (SYRD-1036).

Complexity measures how much reasoning a ticket needs (not how many files it touches):
  1 = straightforward / mechanical
  2 = moderate design or cross-module reasoning
  3 = hard / subtle concurrency, security, architecture, or protocol work
Unset (None) = undefined ticket -> no model change, runs on the implementer's configured model/effort.

Only ephemeral implementers are driven by complexity. Non-ephemeral implementers record why
complexity was ignored, and reviewers (audit, inspector, librarian, router, director, research)
are never driven by complexity. Fable is never mapped by default and is strictly User-only.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

# Kept self-contained so `python3 scripts/ticket_board/write_client.py` works without a parent package
# and without importing `runtime_catalog` into server/listener release layouts.
_EFFORT_RUNTIMES = frozenset({"claude", "claude-sdk", "claude-glm", "codex", "hermes", "copilot"})
_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,79}$")
_EFFORT_RE = re.compile(r"^[A-Za-z0-9._-]{1,32}$")
_CLAUDE_FALLBACK_MODELS = ("claude-haiku-5-5", "claude-sonnet-5-6", "claude-opus-5-6")
_CLAUDE_DEFAULT_CATALOG_DIR = Path.home() / ".claude" / "cache" / "model-catalog"
_CODEX_DEFAULT_CACHE = Path.home() / ".codex" / "models_cache.json"


def runtime_takes_effort(runtime: str) -> bool:
    return (runtime or "").strip().lower() in _EFFORT_RUNTIMES


def _model_family(runtime: str, model: str = "") -> str:
    try:
        from . import provider_fallback

        return provider_fallback.model_family(runtime, model)
    except ImportError:
        low_m = (model or "").strip().lower()
        if any(tok in low_m for tok in ("claude", "opus", "sonnet", "haiku", "fable")):
            return "claude"
        if any(tok in low_m for tok in ("gemini", "orchestrator")):
            return "gemini"
        if "glm" in low_m:
            return "glm"
        low_r = (runtime or "").strip().lower()
        return {"claude": "claude", "claude-sdk": "claude", "claude-glm": "glm", "codex": "openai", "agy": "gemini"}.get(low_r, "")


LEVELS = (1, 2, 3)
MAX_REASON = 300
PATH = "/api/complexity-report"
CATALOG_PATH = "/api/complexity-catalog"
CLI_COMMANDS = frozenset({"set_complexity", "set_complexity_config"})
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_VERSION_RE = re.compile(r"(\d+(?:\.\d+)*)")
_AGY_MODEL_LINE_RE = re.compile(r"^\s*(?:[*-]\s+)?([A-Za-z0-9][A-Za-z0-9._:@/-]{1,79})\b")

#: Default per-runtime & per-family tier specs (resolved to latest available version at session start).
#: Each entry is `(pattern_prefix_or_tier, fallback_model, effort)` or `None` when that level makes no change.
DEFAULT_SPECS: dict[str, dict[int, tuple[str, str, str] | None]] = {
    "claude": {
        1: ("haiku", "claude-haiku-5-5", "high"),
        2: ("sonnet", "claude-sonnet-5-6", "high"),
        3: ("opus", "claude-opus-5-6", "high"),
    },
    "agy:gemini": {
        1: ("gemini-helium-high", "gemini-helium-high", ""),
        2: ("gemini-neon-low", "gemini-4-neon-low", ""),
        3: ("gemini-neon-medium", "gemini-4-neon-medium", ""),
    },
    "agy:claude": {
        # agy has no Haiku; level 1 leaves the configured model unchanged.
        1: None,
        2: ("claude-sonnet-high", "claude-sonnet-5-5-high", ""),
        3: ("claude-opus-high", "claude-opus-5-5-high", ""),
    },
    "codex": {
        1: ("luna", "gpt-6-luna", "xhigh"),
        2: ("terra", "gpt-6.1-terra", "high"),
        3: ("sol", "gpt-6.1-sol", "high"),
    },
    # The role's declared model at every level: its id is its seller's (SYRD-1081).
    "claude-glm": {level: None for level in LEVELS},
}


@dataclass(frozen=True)
class ComplexityResolution:
    """Resolved model and effort for one ephemeral implementer session."""

    applied: bool
    keep_configured: bool
    runtime: str
    model: str
    effort: str
    complexity: int | None
    mapping_key: str
    reason: str = ""
    ignored_reason: str = ""


def is_fable_model(model: str) -> bool:
    return "fable" in (model or "").strip().lower()


def _version_tuple(model_id: str) -> tuple[int, ...]:
    nums: list[int] = []
    for match in _VERSION_RE.finditer(model_id):
        nums.extend(int(part) for part in match.group(1).split("."))
    return tuple(nums) if nums else (0,)


def _matches_spec(mapping_key: str, tier: str, candidate: str) -> bool:
    low = candidate.strip().lower()
    if not low:
        return False
    if mapping_key == "claude":
        return low.startswith(f"claude-{tier}") and not low.endswith(("-low", "-medium", "-high", "-xhigh"))
    if mapping_key == "agy:gemini":
        if tier == "gemini-helium-high":
            return "gemini" in low and "helium" in low and low.endswith("-high")
        if tier == "gemini-neon-low":
            return "gemini" in low and "neon" in low and low.endswith("-low")
        if tier == "gemini-neon-medium":
            return "gemini" in low and "neon" in low and low.endswith("-medium")
    if mapping_key == "agy:claude":
        if tier == "claude-sonnet-high":
            return "claude" in low and "sonnet" in low and low.endswith("-high")
        if tier == "claude-opus-high":
            return "claude" in low and "opus" in low and low.endswith("-high")
    if mapping_key == "codex":
        return bool(re.search(rf"(?:^|[-_]){re.escape(tier)}(?:$|[-_])", low))
    return low == tier.lower()


def _pick_latest(mapping_key: str, tier: str, fallback: str, available: Sequence[str], *, allow_fable: bool) -> str:
    filtered = [m.strip() for m in available if isinstance(m, str) and m.strip()
                and (allow_fable or not is_fable_model(m))]
    matches = [m for m in filtered if _matches_spec(mapping_key, tier, m)]
    if not matches:
        return fallback
    matches.sort(key=lambda m: (_version_tuple(m), m), reverse=True)
    return matches[0]


def read_claude_available_models(cache_dir: Path | None = None) -> tuple[list[str], dict[str, str]]:
    """Read Claude Code's locally cached model catalog (`~/.claude/cache/model-catalog/*.json`).

    Returns `(available_model_ids, alias_targets)` with zero network calls or probes.
    Excludes disabled or deprecated models; falls back to `_CLAUDE_FALLBACK_MODELS` if no cache exists.
    """
    directory = cache_dir if cache_dir is not None else _CLAUDE_DEFAULT_CATALOG_DIR
    candidates: list[Path] = []
    try:
        if directory.is_dir():
            all_json = [p for p in directory.glob("*.json") if p.is_file()]
            non_badges = [p for p in all_json if not p.name.endswith(".badges.json")]
            candidates = sorted(non_badges or all_json, key=lambda p: p.stat().st_mtime_ns, reverse=True)
    except OSError:
        candidates = []

    models: list[str] = []
    aliases: dict[str, str] = {}
    for path in candidates:
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        cfg = ((doc.get("catalog") or {}).get("config") or {}) if isinstance(doc, dict) else {}
        if not isinstance(cfg, dict):
            continue
        raw_models = cfg.get("models")
        if isinstance(raw_models, list):
            for entry in raw_models:
                if not isinstance(entry, dict):
                    continue
                if entry.get("disabled") is True or str(entry.get("section") or "").strip().lower() == "deprecated":
                    continue
                mid = str(entry.get("id") or "").strip()
                if mid and mid not in models:
                    models.append(mid)
        raw_aliases = cfg.get("provider_alias_targets")
        if isinstance(raw_aliases, dict):
            for tier, spec in raw_aliases.items():
                if isinstance(spec, dict) and isinstance(spec.get("default"), str) and spec["default"].strip():
                    target = spec["default"].strip()
                    aliases.setdefault(str(tier).strip().lower(), target)
                    if target not in models:
                        models.append(target)
        if models or aliases:
            break
    if not models:
        models = list(_CLAUDE_FALLBACK_MODELS)
    return models, aliases


def read_codex_available_models(cache_path: Path | None = None) -> list[str]:
    path = cache_path or _CODEX_DEFAULT_CACHE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    models = data.get("models") if isinstance(data, dict) else None
    if not isinstance(models, list):
        return []
    out: list[str] = []
    for entry in models:
        if isinstance(entry, dict) and isinstance(entry.get("slug"), str) and entry["slug"].strip():
            out.append(entry["slug"].strip())
        elif isinstance(entry, str) and entry.strip():
            out.append(entry.strip())
    return out


def read_agy_available_models(runner: Callable[..., Any] = subprocess.run) -> list[str]:
    try:
        proc = runner(["agy", "models"], capture_output=True, text=True, timeout=8, check=False)
    except (OSError, subprocess.SubprocessError):
        return []
    if getattr(proc, "returncode", 1) != 0:
        return []
    text = getattr(proc, "stdout", "") or ""
    found: list[str] = []
    for line in text.splitlines():
        m = _AGY_MODEL_LINE_RE.match(line)
        if not m:
            continue
        token = m.group(1)
        if any(prefix in token.lower() for prefix in ("gemini", "claude", "orchestrator", "gpt")):
            found.append(token)
    return found


def mapping_key_for(runtime: str, configured_model: str = "") -> str:
    rt = (runtime or "").strip().lower()
    if rt == "agy":
        fam = _model_family("agy", configured_model)
        return "agy:claude" if fam == "claude" else "agy:gemini"
    if rt == "claude-sdk":
        return "claude"
    return rt


def resolve_for_role(
    runtime: str,
    configured_model: str,
    complexity: int | None,
    *,
    configured_effort: str = "",
    project_mappings: Mapping[str, Any] | None = None,
    allow_fable: bool = False,
    project_fable_enabled: bool = False,
    available_models: Sequence[str] | None = None,
    agy_models_reader: Callable[[], Sequence[str]] | None = None,
    codex_cache_path: Path | None = None,
    claude_cache_dir: Path | None = None,
) -> ComplexityResolution:
    """Resolve the exact `(model, effort)` for an ephemeral implementer given ticket complexity.

    `project_fable_enabled` permits Fable entries inside `project_mappings` (without changing defaults).
    `allow_fable` is the per-ticket User opt-in: it permits Fable mappings AND, when no explicit
    project mapping applies on `claude`, resolves the ticket to the latest available `claude-fable-*`
    model at `high` effort.
    """
    rt = (runtime or "").strip().lower()
    cfg_model = (configured_model or "").strip()
    cfg_effort = (configured_effort or "").strip() if runtime_takes_effort(rt) else ""
    key = mapping_key_for(rt, cfg_model)
    fable_permitted = bool(allow_fable or project_fable_enabled)

    if complexity is not None and complexity not in LEVELS:
        raise ValueError(f"complexity must be 1, 2, or 3, not {complexity!r}")

    # 1. Check project-level override first (most specific key first, then family/runtime).
    override = None
    if complexity is not None and isinstance(project_mappings, Mapping):
        lookup_keys = (rt, key) if rt == "claude-sdk" else (key, rt)
        for candidate_key in lookup_keys:
            group = project_mappings.get(candidate_key)
            if isinstance(group, Mapping) and str(complexity) in group:
                override = group[str(complexity)]
                break
    if override is not None:
        if override is False or override == {} or (isinstance(override, Mapping) and override.get("model") in (None, "")):
            if not allow_fable:
                return ComplexityResolution(
                    applied=False, keep_configured=True, runtime=rt, model=cfg_model, effort=cfg_effort,
                    complexity=complexity, mapping_key=key,
                    reason=f"project mapping keeps configured model for {key} level {complexity}",
                )
        else:
            if not isinstance(override, Mapping) or not isinstance(override.get("model"), str):
                raise ValueError(f"invalid project complexity mapping for {key} level {complexity}")
            ov_model = override["model"].strip()
            if is_fable_model(ov_model) and not fable_permitted:
                raise PermissionError("Fable is disabled unless explicitly enabled by the User")
            ov_effort = str(override.get("effort") or "").strip() if runtime_takes_effort(rt) else ""
            if not allow_fable or is_fable_model(ov_model):
                return ComplexityResolution(
                    applied=True, keep_configured=False, runtime=rt, model=ov_model, effort=ov_effort,
                    complexity=complexity, mapping_key=key, reason=f"project mapping for {key} level {complexity}",
                )

    # 2. Per-ticket User Fable opt-in (`allow_fable=True`): selects latest available Fable on Claude.
    claude_aliases: dict[str, str] = {}
    claude_pool: list[str] | None = None
    if allow_fable and rt in ("claude", "claude-sdk"):
        if available_models is not None:
            pool_f = list(available_models)
        else:
            claude_pool, claude_aliases = read_claude_available_models(claude_cache_dir)
            pool_f = claude_pool
        fable_target = claude_aliases.get("fable", "") if available_models is None else ""
        if fable_target and is_fable_model(fable_target):
            chosen_fable = fable_target
        else:
            chosen_fable = _pick_latest("claude", "fable", "", pool_f, allow_fable=True)
        if chosen_fable:
            return ComplexityResolution(
                applied=True, keep_configured=False, runtime=rt, model=chosen_fable, effort="high",
                complexity=complexity, mapping_key=key, reason="User enabled Fable for this ticket",
            )

    if complexity is None:
        note = ("unrated ticket: User enabled Fable, but runtime has no Fable model; keeping configured model"
                if allow_fable else "unrated ticket: keeping configured model")
        return ComplexityResolution(
            applied=False, keep_configured=True, runtime=rt, model=cfg_model, effort=cfg_effort,
            complexity=None, mapping_key=key, reason=note,
        )

    # 3. Default per-runtime & per-family table.
    specs = DEFAULT_SPECS.get(key)
    if specs is None:
        return ComplexityResolution(
            applied=False, keep_configured=True, runtime=rt, model=cfg_model, effort=cfg_effort,
            complexity=complexity, mapping_key=key,
            ignored_reason=f"runtime {rt} has no default complexity mapping; keeping configured model",
        )
    spec = specs.get(complexity)
    if spec is None:
        return ComplexityResolution(
            applied=False, keep_configured=True, runtime=rt, model=cfg_model, effort=cfg_effort,
            complexity=complexity, mapping_key=key,
            reason=f"{key} has no level-{complexity} model; keeping configured model",
        )
    tier, fallback_model, default_effort = spec
    if available_models is not None:
        pool = list(available_models)
    elif rt == "agy":
        pool = list((agy_models_reader or read_agy_available_models)())
    elif rt == "codex":
        pool = read_codex_available_models(codex_cache_path)
    elif rt in ("claude", "claude-sdk"):
        if claude_pool is None:
            claude_pool, claude_aliases = read_claude_available_models(claude_cache_dir)
        pool = claude_pool
    else:
        pool = []

    alias_pick = claude_aliases.get(tier, "") if (rt in ("claude", "claude-sdk") and available_models is None) else ""
    if alias_pick and not is_fable_model(alias_pick):
        chosen_model = alias_pick
    else:
        chosen_model = _pick_latest(key, tier, fallback_model, pool, allow_fable=False)
    if is_fable_model(chosen_model):
        chosen_model = fallback_model
    chosen_effort = default_effort if runtime_takes_effort(rt) else ""
    return ComplexityResolution(
        applied=True, keep_configured=False, runtime=rt, model=chosen_model, effort=chosen_effort,
        complexity=complexity, mapping_key=key, reason=f"default {key} level {complexity}",
    )


def validate_reason(reason: str, *, required: bool, label: str = "complexity reason") -> str:
    cleaned = str(reason or "").strip()
    if required and not cleaned:
        raise ValueError(f"setting complexity requires a non-empty one-line {label} about the ticket")
    if len(cleaned) > MAX_REASON or _CONTROL.search(cleaned):
        raise ValueError(f"{label} must be one line of at most {MAX_REASON} characters")
    return cleaned


def validate_level(level: Any, *, allow_none: bool = False) -> int | None:
    if level is None:
        if allow_none:
            return None
        raise ValueError("complexity must be 1, 2, or 3")
    if isinstance(level, bool) or not isinstance(level, int) or level not in LEVELS:
        raise ValueError(f"complexity must be 1, 2, or 3, not {level!r}")
    return level


def validate_mappings(mappings: Any, *, allow_fable: bool = False) -> dict[str, Any]:
    if not isinstance(mappings, dict):
        raise ValueError("complexity mappings must be a JSON object")
    valid_keys = frozenset({"claude", "claude-sdk", "claude-glm", "codex", "agy", "agy:gemini", "agy:claude", "hermes", "copilot"})
    for key, entries in mappings.items():
        if key not in valid_keys or not isinstance(entries, dict):
            raise ValueError(f"invalid complexity mapping key {key!r}")
        rt = "agy" if key.startswith("agy:") else key
        for lvl_str, spec in entries.items():
            if lvl_str not in {"1", "2", "3"}:
                raise ValueError(f"invalid complexity level {lvl_str!r} under {key}")
            if spec is None or spec is False:
                continue
            if not isinstance(spec, dict) or not isinstance(spec.get("model"), str):
                raise ValueError(f"complexity mapping {key}.{lvl_str} must be null or {{model, effort?}}")
            model = spec["model"].strip()
            if model and not _MODEL_RE.fullmatch(model):
                raise ValueError(f"invalid model identifier {model!r} under {key}.{lvl_str}")
            if is_fable_model(model) and not allow_fable:
                raise PermissionError("only the User may map Fable models, and fable_enabled must be true")
            effort = spec.get("effort")
            if effort not in (None, ""):
                if not isinstance(effort, str) or not _EFFORT_RE.fullmatch(effort):
                    raise ValueError(f"invalid effort {effort!r} under {key}.{lvl_str}")
                if not runtime_takes_effort(rt):
                    raise ValueError(f"runtime {rt} does not take an effort flag ({key}.{lvl_str})")
    return mappings


def _refused(exc: Exception) -> Exception:
    try:
        from . import write_client
    except ImportError:  # pragma: no cover
        import write_client  # type: ignore[no-redef]
    return write_client.TicketBoardWriteError(str(exc))


def add_parsers(subparsers: Any, free_text: Callable[..., Any]) -> None:
    """Register `set-complexity` and `set-complexity-config` subcommands on `ticket-board-write`."""
    p = subparsers.add_parser(
        "set-complexity",
        help="Director or User: set (1-3 with reason) or clear a ticket's complexity; User alone may enable Fable (SYRD-1036)",
    )
    p.add_argument("ticket_id")
    grp = p.add_mutually_exclusive_group(required=False)
    grp.add_argument("--complexity", type=int, choices=LEVELS, default=None, help="complexity level: 1, 2, or 3")
    grp.add_argument("--clear", action="store_true", help="clear the ticket's complexity (runs on configured model)")
    free_text(p, "--reason", default="", help="one-line reason about the ticket's reasoning demand (required with --complexity)")
    p.add_argument("--allow-fable", action=argparse.BooleanOptionalAction, default=None,
                   help="User only: allow or disallow Fable for this ticket")

    cfg = subparsers.add_parser(
        "set-complexity-config",
        help="Director or User: set project complexity mappings or past-cases toggle; User alone may enable Fable (SYRD-1036, SYRD-1037)",
    )
    free_text(cfg, "--mappings-json", default="", help="JSON object of per-runtime/family overrides")
    cfg.add_argument("--enable-fable", action=argparse.BooleanOptionalAction, default=None,
                     help="User only: allow or disallow Fable in project complexity mappings")
    cfg.add_argument("--past-cases", action=argparse.BooleanOptionalAction, default=None,
                     help="Director or User: attach similar past complexity cases to Router hand-offs (SYRD-1037)")
    free_text(cfg, "--reason", default="", help="one-line reason for the mapping/config change")


def add_create_arguments(create: argparse.ArgumentParser, free_text: Callable[..., Any]) -> None:
    create.add_argument("--complexity", type=int, choices=LEVELS, default=None,
                        help="optional complexity level (1, 2, or 3); requires --complexity-reason")
    free_text(create, "--complexity-reason", default="",
              help="one-line reason about the ticket's reasoning demand (required with --complexity)")


def add_router_arguments(router_assign: argparse.ArgumentParser, free_text: Callable[..., Any]) -> None:
    router_assign.add_argument("--complexity", type=int, choices=LEVELS, default=None,
                               help="optional complexity level (1, 2, or 3); omit for undefined tickets")
    free_text(router_assign, "--complexity-reason", default="",
              help="one-line reason for complexity (required with --complexity; optional note when leaving unrated)")


def add_audit_arguments(parser: argparse.ArgumentParser, free_text: Callable[..., Any], *, allow_raise: bool) -> None:
    parser.add_argument("--needed-complexity", type=int, choices=LEVELS, default=None,
                        help="Audit calibration: complexity level (1, 2, or 3) the ticket actually needed")
    free_text(parser, "--needed-complexity-reason", default="",
              help="optional one-line reason for the needed complexity (recorded in the complexity catalog)")
    if allow_raise:
        parser.add_argument("--raise-complexity", action="store_true",
                            help="Audit kick-back: raise ticket complexity by +1 (max 3) with --raise-complexity-reason")
        free_text(parser, "--raise-complexity-reason", default="",
                  help="one-line reason for raising complexity on kick-back")


def create_fields(args: argparse.Namespace) -> dict[str, Any]:
    level = getattr(args, "complexity", None)
    reason = str(getattr(args, "complexity_reason", "") or "").strip()
    if level is None:
        if reason:
            raise _refused(ValueError("--complexity-reason requires --complexity"))
        return {}
    try:
        validate_level(level)
        reason = validate_reason(reason, required=True)
    except ValueError as exc:
        raise _refused(exc) from None
    return {"complexity": level, "complexity_reason": reason}


def run_cli_command(client: Any, args: argparse.Namespace, command: str) -> dict[str, Any]:
    if command == "set_complexity":
        reason = str(args.reason or "").strip()
        if not args.clear and args.complexity is not None:
            try:
                validate_level(args.complexity)
                validate_reason(reason, required=True)
            except ValueError as exc:
                raise _refused(exc) from None
        if not args.clear and args.complexity is None and args.allow_fable is None:
            raise _refused(ValueError("set-complexity requires --complexity 1|2|3 --reason ..., --clear, or --allow-fable"))
        return client.set_complexity(
            args.ticket_id,
            complexity=None if args.clear else args.complexity,
            reason=reason,
            clear=bool(args.clear),
            allow_fable=args.allow_fable,
        )
    if command == "set_complexity_config":
        reason = str(args.reason or "").strip()
        mappings: dict[str, Any] | None = None
        raw = str(getattr(args, "mappings_json", "") or "").strip()
        if raw:
            try:
                mappings = json.loads(raw)
            except ValueError as exc:
                raise _refused(ValueError(f"invalid --mappings-json: {exc}")) from None
        past_cases = getattr(args, "past_cases", None)
        if mappings is None and args.enable_fable is None and past_cases is None:
            raise _refused(ValueError("set-complexity-config requires --mappings-json, --enable-fable, and/or --past-cases"))
        return client.set_complexity_config(
            mappings=mappings,
            fable_enabled=args.enable_fable,
            past_cases_enabled=past_cases,
            reason=reason,
        )
    raise _refused(ValueError(f"unknown complexity command: {command}"))


def format_ticket_complexity(cx: Mapping[str, Any] | None) -> list[str]:
    if not isinstance(cx, Mapping):
        return []
    lines: list[str] = []
    lvl = cx.get("level")
    if lvl is not None:
        who = f" (set by {cx['set_by']})" if cx.get("set_by") else ""
        fable = " [Fable enabled]" if cx.get("allow_fable") else ""
        reason = f": {cx['reason']}" if cx.get("reason") else ""
        lines.append(f"Complexity: {lvl}{who}{fable}{reason}")
    elif cx.get("unrated_reason"):
        lines.append(f"Complexity: unrated ({cx['unrated_reason']})")
    applied = cx.get("applied")
    if isinstance(applied, Mapping):
        if applied.get("applied"):
            eff = f" effort={applied['effort']}" if applied.get("effort") else ""
            lines.append(f"Complexity applied: {applied.get('role')} -> {applied.get('runtime')} / "
                         f"{applied.get('model')}{eff}")
        elif applied.get("ignored_reason"):
            lines.append(f"Complexity ignored ({applied.get('role')}): {applied['ignored_reason']}")
    verdicts = cx.get("verdicts") or []
    if verdicts:
        latest = verdicts[-1]
        raised = f", raised to {latest['raised_to']}" if latest.get("raised_to") else ""
        lines.append(f"Audit complexity verdict: {latest.get('verdict')} (needed {latest.get('needed_complexity')}{raised})")
    usage = cx.get("usage_summary") or {}
    if usage.get("cost_usd") is not None:
        lines.append(f"Cost: ${float(usage['cost_usd']):.2f}")
    if usage.get("implementer_tokens_unknown"):
        lines.append("Implementer tokens: unknown (not in the average)")
    if usage.get("sessions"):
        tot = usage.get("total_tokens") or 0
        buckets = usage.get("allowance_buckets") or {}
        if tot:
            lines.append(
                f"Token usage: {tot:,} total (in {usage.get('input_tokens', 0):,}, "
                f"cached {usage.get('cached_input_tokens', 0):,}, out {usage.get('output_tokens', 0):,}, "
                f"reasoning {usage.get('reasoning_tokens', 0):,}; {usage['sessions']} session(s))"
            )
        elif buckets:
            b_str = ", ".join(f"{k}={v}" for k, v in sorted(buckets.items()))
            lines.append(f"Allowance usage: {b_str} ({usage['sessions']} session(s))")
    return lines


def format_anchoring_lines(report: Mapping[str, Any] | None) -> list[str]:
    if not isinstance(report, Mapping):
        return []
    pat = report.get("recent_pattern") or {}
    recent = pat.get("recent") or []
    if not recent:
        return []
    seq = ", ".join(f"{r.get('ticket_id')}={r.get('level')}" for r in recent[:8])
    lines = [f"Recent complexity ratings: {seq}"]
    warn = str(pat.get("anchoring_warning") or "").strip()
    if warn:
        lines.append(f"WARNING (anti-anchoring): {warn}")
    return lines


def format_token_coverage_lines(report: Mapping[str, Any]) -> list[str]:
    """How many tickets each token average covers, and the finished ones whose implementer's tokens are unknown."""
    lines: list[str] = []
    for bucket in ("1", "2", "3", "unrated"):
        tokens = ((report.get("by_level") or {}).get(bucket) or {}).get("tokens") or {}
        unknown = tokens.get("unknown_ticket_ids") or []
        if tokens.get("avg_total_tokens_per_ticket") is None and not unknown:
            continue
        line = f"Level {bucket}: token average covers {tokens.get('tickets_with_tokens', 0)} ticket(s)"
        if unknown:
            line += f"; implementer tokens unknown for {', '.join(unknown)}"
        lines.append(line)
    return lines


def format_complexity_report(report: Mapping[str, Any]) -> str:
    lines: list[str] = ["Complexity & token usage report:"]
    lines.extend(format_anchoring_lines(report))
    by_level = report.get("by_level") or {}
    lines.append("Level    Tickets  Done  1st-Pass  Raises  Fit/High/Low/Unr  Avg Tokens/Ticket  Allowances")
    for bucket in ("1", "2", "3", "unrated"):
        row = by_level.get(bucket) or {}
        v = row.get("verdicts") or {}
        t = row.get("tokens") or {}
        fpr = "-" if row.get("first_pass_rate") is None else f"{float(row['first_pass_rate']) * 100:.0f}%"
        avg = "-" if t.get("avg_total_tokens_per_ticket") is None else f"{float(t['avg_total_tokens_per_ticket']):,.0f}"
        buckets = t.get("allowance_buckets") or {}
        b_str = ", ".join(f"{k}:{v}" for k, v in sorted(buckets.items())) if buckets else "-"
        verdict_str = f"{v.get('fit', 0)}/{v.get('too_high', 0)}/{v.get('too_low', 0)}/{v.get('unrated', 0)}"
        lines.append(
            f"{bucket:<8} {row.get('tickets', 0):<8} {row.get('completed', 0):<5} {fpr:<9} "
            f"{row.get('audit_raises', 0):<7} {verdict_str:<17} {avg:<18} {b_str}"
        )
    lines.extend(format_token_coverage_lines(report))
    totals = report.get("totals") or {}
    lines.append(
        f"Totals: {totals.get('tickets', 0)} tickets ({totals.get('rated_tickets', 0)} rated, "
        f"{totals.get('unrated_tickets', 0)} unrated), {totals.get('total_tokens', 0):,} total tokens, "
        f"{totals.get('audit_verdicts', 0)} audit verdicts, {totals.get('audit_raises', 0)} raises, "
        f"{totals.get('director_corrections', 0)} director corrections."
    )
    cfg = report.get("config") or {}
    lines.append(
        f"Fable enabled: {'yes (User)' if cfg.get('fable_enabled') else 'no'}; "
        f"Past cases for Router: {'enabled' if cfg.get('past_cases_enabled', True) else 'disabled'}"
    )
    cat = report.get("catalog") or {}
    if cat.get("total"):
        lines.append(
            f"Catalog: {cat.get('total', 0)} cases ({cat.get('surprises', 0)} surprises: "
            f"{cat.get('too_low', 0)} too low, {cat.get('too_high', 0)} too high; "
            f"{cat.get('fit', 0)} fit, {cat.get('unrated', 0)} unrated)"
        )
    past = report.get("past_cases") or {}
    wc = past.get("with_cases") or {}
    woc = past.get("without_cases") or {}
    if wc.get("tickets") or woc.get("tickets"):
        def _fmt_cohort(label: str, c: Mapping[str, Any]) -> str:
            fpr = "-" if c.get("first_pass_rate") is None else f"{float(c['first_pass_rate']) * 100:.0f}%"
            avg = "-" if c.get("avg_total_tokens_per_ticket") is None else f"{float(c['avg_total_tokens_per_ticket']):,.0f}"
            return f"{label}: tickets={c.get('tickets', 0)} done={c.get('completed', 0)} 1st-pass={fpr} avg_tok={avg}"
        lines.append(f"Past-cases impact: {_fmt_cohort('with', wc)} | {_fmt_cohort('without', woc)}")
    return "\n".join(lines)


def format_router_handoff_cases(cases: Sequence[Mapping[str, Any]] | None) -> str:
    """Format at most 5 similar past cases as one-liners for Router's hand-off (SYRD-1037)."""
    if not cases:
        return ""
    lines = ["Similar past complexity cases (outcome labels only):"]
    for item in list(cases)[:5]:
        line = str(item.get("line") or "").strip()
        if line:
            lines.append(f"- {line}")
    return "\n".join(lines) if len(lines) > 1 else ""


def format_complexity_catalog(payload: Mapping[str, Any]) -> str:
    """Human-readable rendering of `ticket-board-read complexity-catalog` (SYRD-1037)."""
    q = str(payload.get("query") or "").strip()
    kind = str(payload.get("kind") or "all")
    header = (
        f"Complexity catalog ({payload.get('total', 0)} total: {payload.get('surprises', 0)} surprises "
        f"[{payload.get('too_low', 0)} too low, {payload.get('too_high', 0)} too high], "
        f"{payload.get('fit', 0)} fit, {payload.get('unrated', 0)} unrated)"
    )
    if q:
        header += f" | query={q!r}"
    if kind != "all":
        header += f" | kind={kind}"
    lines = [header]
    cases = payload.get("cases") or []
    if not cases:
        lines.append("  (no matching cases)")
        return "\n".join(lines)
    for item in cases:
        tid = item.get("ticket_id", "")
        line = item.get("line", "")
        shown = int(item.get("shown_count") or 0)
        extra = f" [shown {shown}x]" if shown else ""
        lines.append(f"  {tid}: {line}{extra}")
    return "\n".join(lines)
