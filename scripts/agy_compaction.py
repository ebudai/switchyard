"""The context size at which an agy role compacts its conversation (SYRD-1067).

Left to itself agy 1.6.1 compacts only at about 510K tokens, so a role re-sends a very long history on
every call and drains the Gemini quota. agy reads `AGY_CLI_AUTO_COMPACT_OVERRIDE` when it starts, and
`/context` shows the threshold in force. Its changelog gives the forms: a token count (`700000`), a `K` or
`M` shorthand (`800K`, `0.5M`), or a percentage of the model's context window (`80%`).

A percentage is of the whole window, about 1M for Gemini Neon, so a large one compacts later than agy
itself would: agy 1.6.1 shows 838.9k for `80%`.

A role's `compact_at` (`switchyard set-role-runtime --compact-at`) is that value for the role. A role with
none starts at `DEFAULT`, never at agy's own 510K. The pane command sets the variable itself, so it wins
over one the tmux server or the account's shell files still carry.

A role need not run agy now to have a limit: one that reaches agy only as a fallback the board declares
takes it when it gets there. Recording it for such a role restarts nothing.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib import request as urllib_request

ENV = "AGY_CLI_AUTO_COMPACT_OVERRIDE"
DEFAULT = "200K"
#: A smaller count is a missing K (`200` for `200K`), and would compact on every turn.
MINIMUM_TOKENS = 10_000
BOARD_TIMEOUT_SECONDS = 3.0

_TOKENS = re.compile(r"(\d+)|(\d+(?:\.\d+)?)([KkMm])")
_PERCENT = re.compile(r"([1-9]\d?|100)%")


def parse(value: str) -> str:
    """`value` as a compaction limit agy takes, or "" for none; ValueError when agy would not take it."""
    text = str(value or "").strip()
    if not text or _PERCENT.fullmatch(text):
        return text
    match = _TOKENS.fullmatch(text)
    if match:
        count, number, unit = match.groups()
        tokens = int(count) if count else float(number) * (1_000 if unit in "Kk" else 1_000_000)
        if tokens >= MINIMUM_TOKENS:
            return text
    raise ValueError(
        f"{value!r} is not a compaction limit: give a token count of {MINIMUM_TOKENS} or more (200000), "
        "a K or M figure (200K, 0.5M), or a percentage of the model's context window (15% of 1M is about 157K)"
    )


def launch_value(role: Any) -> str:
    """What the role's agy is started with: its `compact_at`, else the variable its `env` names, else `DEFAULT`."""
    return str(getattr(role, "compact_at", "") or "").strip() or str(role.env.get(ENV) or "").strip() or DEFAULT


def record(entry: dict[str, Any], compact_at: str | None) -> list[str]:
    """Put the chosen limit on a role's launcher entry and say what changed; `None` leaves it as it is.

    It stays on the entry whatever the runtime (only agy reads it), so a role moved away and back still has
    it. The change is listed with the switch's argument changes, which is what restarts the role.
    """
    before = str(entry.get("compact_at") or "")
    if compact_at is None or compact_at == before:
        return []
    entry.pop("compact_at", None)
    if compact_at:
        entry["compact_at"] = compact_at
    said = [value or f"the agy default, {DEFAULT}" for value in (before, compact_at)]
    return [f"compaction limit changes from {said[0]} to {said[1]}"]


def declared_workflow(config: Any, *, opener: Callable[..., Any] = urllib_request.urlopen) -> Mapping[str, Any] | None:
    """The workflow the project's board declares, or None when it cannot be read."""
    from scripts import role_runtime

    base = str(getattr(config, "board_url", "") or "")
    if not base:
        return None
    try:
        return role_runtime.workflow_document(
            board_url=base, opener=lambda url: opener(url, timeout=BOARD_TIMEOUT_SECONDS))[0]
    except (Exception, SystemExit):  # a board that cannot say, or declares nothing, is an answer too
        return None


def can_run_agy(document: Mapping[str, Any] | None, role_name: str, runtime: str) -> bool:
    """Whether the role, on `runtime`, can still start agy: as it, or as a fallback the board declares."""
    if runtime == "agy":
        return True
    from scripts.ticket_board import provider_fallback, provider_fallback_ranked as ranked

    role = next((dict(item) for item in (document or {}).get("roles") or [] if item.get("name") == role_name), None)
    if role is None:
        return False
    role["runtime"] = runtime
    is_ranked, exclude, entries = ranked.parse_role_fallbacks(role)
    if is_ranked:  # a ranked walk only reaches the providers the project ranks
        ranking = document.get("provider_ranking") or ranked.DEFAULT_PROVIDER_RANKING
        role["fallbacks"] = {"mode": "ranked", "entries": entries,
                             "exclude": sorted(exclude | (ranked.RANKED_PROVIDERS - set(ranking)))}
    return provider_fallback.role_allows_runtime(role, "agy")


def require_director(config: Any, environ: Mapping[str, str] = os.environ) -> None:
    """Recording a limit on its own is the Director's alone: root's one repair is a stopped role's model."""
    from scripts import role_runtime, stopped_project_model_repair

    stopped_project_model_repair.refuse_root_director(stopped_project_model_repair.operator_repair(environ))
    role_runtime._require_director(config, environ)


def record_only(
    config: Any,
    *,
    config_path: Path,
    role_name: str,
    compact_at: str,
    dry_run: bool,
    runner: Callable[..., Any],
    print_func: Callable[[str], None],
    environ: Mapping[str, str] = os.environ,
    after_switch: bool = False,
) -> int:
    """Record the limit of a role that is not on agy: its launcher entry is written, and nothing is restarted here.

    Its running pane, which may be on an agy fallback, is left alone; the next start on agy reads the entry.
    """
    from scripts import team_launcher as launcher
    from scripts.workflow_launcher import _tenant_json
    from scripts.workflow_manage import apply_files

    require_director(config, environ)
    owner = config.run_as_user or launcher.current_user_name()
    raw = _tenant_json(config_path, owner) or {}
    entry = next((item for item in raw.get("roles") or [] if item.get("role") == role_name), None)
    if entry is None:
        raise SystemExit(f"switchyard: {config_path} has no role {role_name!r}. Nothing was changed.")
    changes = record(entry, compact_at)
    if not changes:
        print_func(f"switchyard: {role_name}'s compaction limit is already that; nothing to change")
        return 0
    if not dry_run:
        apply_files({config_path: json.dumps(raw, indent=2, sort_keys=True) + "\n"}, owner_user=owner)
        launcher.ensure_owner_file(config, config_path, runner=runner)
    kept = "" if after_switch else ", and nothing was restarted"  # a switch says for itself what it restarted
    print_func(f"switchyard: {'dry run: ' if dry_run else ''}{role_name}'s {changes[0]}; it is read when the role "
               f"next starts on agy{kept}")
    return 0
