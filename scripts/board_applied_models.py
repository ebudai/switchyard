"""Board-applied model checks for role model drift (SYRD-1118).

The board itself launches ephemeral roles on another model than their saved
configuration in two cases:
- per-ticket complexity (SYRD-1036) and model tries (SYRD-1102), for ephemeral
  implementers;
- a declared or ranked provider fallback (SYRD-1025, SYRD-1039), for any
  ephemeral role.

Neither is operator drift, so `upgrade`, `start`, `restart`, and
`reconcile-role-models` must not refuse over them, must not restart a live pane
the board placed on one, and must not offer `--keep running`. This helper
queries the board's existing bounded read-only endpoints (`/api/workflow`,
`/api/provider-fallbacks`, `/api/complexity-report`) through root's verified
`board_identity.board_opener` when running as root, or direct HTTP otherwise, so
it works both on current boards and during an upgrade of an older running board.
"""

from __future__ import annotations

import http.client
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib import request as urllib_request

BOARD_TIMEOUT_SECONDS = 5.0


@dataclass(frozen=True)
class BoardModelState:
    """Bounded read-only model state fetched from a project's running board."""

    reachable: bool
    workflow: Mapping[str, Any] | None
    fallbacks: Mapping[str, Any]
    complexity: Mapping[str, Any]
    reason: str = ""
    fallbacks_reachable: bool = False
    complexity_reachable: bool = False


def fetch_board_model_state(
    config: Any,
    *,
    opener: Callable[[str], Any] | None = None,
) -> BoardModelState:
    """Query the project's board for workflow, provider-fallback, and complexity state.

    Returns `reachable=False` when no board URL is configured or `/api/workflow`
    cannot be reached. Older boards lacking `/api/provider-fallbacks` or
    `/api/complexity-report` remain `reachable=True` with `fallbacks_reachable`
    or `complexity_reachable` set to `False`.
    """
    from scripts.ticket_board import board_identity

    board_url = str(getattr(config, "board_url", "") or "").strip().rstrip("/")
    if not board_url:
        return BoardModelState(False, None, {}, {}, reason="no board URL is configured")

    resolved_opener = board_identity.board_opener(config, given=opener)
    if resolved_opener is None:
        def resolved_opener(url: str) -> Any:
            return urllib_request.urlopen(url, timeout=BOARD_TIMEOUT_SECONDS)

    def _get(path: str) -> Any:
        try:
            with resolved_opener(f"{board_url}{path}") as response:
                return json.loads(response.read().decode("utf-8"))
        except http.client.HTTPException as exc:  # callers handle OSError/ValueError; raw status lines are not repeated
            raise OSError(f"board answer was invalid or cut short ({type(exc).__name__})") from None

    try:
        wf_raw = _get("/api/workflow")
    except (OSError, ValueError) as exc:
        return BoardModelState(False, None, {}, {}, reason=str(exc))

    workflow_doc = wf_raw.get("document") if isinstance(wf_raw, Mapping) else None
    workflow = workflow_doc if isinstance(workflow_doc, Mapping) else None

    try:
        fb_raw = _get("/api/provider-fallbacks")
        fb_ok = isinstance(fb_raw, Mapping)
    except (OSError, ValueError):
        fb_raw, fb_ok = {}, False
    fallbacks = fb_raw if isinstance(fb_raw, Mapping) else {}

    try:
        cx_raw = _get("/api/complexity-report")
        cx_ok = isinstance(cx_raw, Mapping)
    except (OSError, ValueError):
        cx_raw, cx_ok = {}, False
    complexity = cx_raw if isinstance(cx_raw, Mapping) else {}

    return BoardModelState(
        True,
        workflow,
        fallbacks,
        complexity,
        fallbacks_reachable=fb_ok,
        complexity_reachable=cx_ok,
    )


def _declared_role(role_name: str, board: BoardModelState | None) -> Mapping[str, Any] | None:
    if board is None or not board.reachable or not isinstance(board.workflow, Mapping):
        return None
    for entry in board.workflow.get("roles") or ():
        if isinstance(entry, Mapping) and entry.get("name") == role_name:
            return entry
    return None


def role_is_ephemeral(role: Any, board: BoardModelState | None = None) -> bool:
    """Whether `role` is ephemeral according to its saved config or the live board workflow."""
    if bool(getattr(role, "ephemeral", False)):
        return True
    declared = _declared_role(str(getattr(role, "role", "") or ""), board)
    return bool(declared is not None and declared.get("ephemeral") is True)


def role_is_ephemeral_implementer(role: Any, board: BoardModelState | None = None) -> bool:
    """Whether `role` is an ephemeral implementer according to the live board workflow."""
    from scripts.ticket_board import role_kinds

    if not role_is_ephemeral(role, board):
        return False
    declared = _declared_role(str(getattr(role, "role", "") or ""), board)
    return isinstance(declared, Mapping) and role_kinds.has_kind(declared, role_kinds.IMPLEMENTER)


def _matches_pair(
    cand_model: str,
    cand_effort: str,
    *,
    running_model: str,
    running_effort: str,
    model_differs: bool,
    effort_differs: bool,
    same_model: Callable[[str, str], bool],
    unset_effort_allows_any: bool = False,
) -> bool:
    if model_differs and not (cand_model and same_model(cand_model, running_model)):
        return False
    if not effort_differs:
        return True
    if cand_effort:
        return cand_effort == running_effort
    return unset_effort_allows_any and model_differs


def _matches_claude_complexity_levels(
    *,
    configured_model: str,
    configured_effort: str,
    running_model: str,
    running_effort: str,
    model_differs: bool,
    effort_differs: bool,
    session_dir: Path,
    complexity: Mapping[str, Any],
    same_model: Callable[[str, str], bool],
) -> bool:
    from scripts import provider_resume
    from scripts.ticket_board import ticket_complexity

    cx_cfg = complexity.get("config") if isinstance(complexity.get("config"), Mapping) else {}
    project_mappings = cx_cfg.get("mappings") if isinstance(cx_cfg.get("mappings"), Mapping) else None
    fable_enabled = bool(cx_cfg.get("fable_enabled"))
    claude_cache_dir = provider_resume._home_from_session_dir(session_dir) / ".claude" / "cache" / "model-catalog"

    for level in ticket_complexity.LEVELS:
        try:
            res = ticket_complexity.resolve_for_role(
                "claude",
                configured_model,
                level,
                configured_effort=configured_effort,
                project_mappings=project_mappings,
                project_fable_enabled=fable_enabled,
                claude_cache_dir=claude_cache_dir,
            )
        except (ValueError, PermissionError):
            res = None
        if res is not None and res.applied and _matches_pair(
            res.model,
            res.effort,
            running_model=running_model,
            running_effort=running_effort,
            model_differs=model_differs,
            effort_differs=effort_differs,
            same_model=same_model,
        ):
            return True
        spec = (ticket_complexity.DEFAULT_SPECS.get("claude") or {}).get(level)
        if spec is not None:
            _tier, fallback_model, default_effort = spec
            if _matches_pair(
                fallback_model,
                default_effort,
                running_model=running_model,
                running_effort=running_effort,
                model_differs=model_differs,
                effort_differs=effort_differs,
                same_model=same_model,
            ):
                return True

    if ticket_complexity.is_fable_model(running_model):
        try:
            res = ticket_complexity.resolve_for_role(
                "claude",
                configured_model,
                3,
                configured_effort=configured_effort,
                project_mappings=project_mappings,
                allow_fable=True,
                project_fable_enabled=True,
                claude_cache_dir=claude_cache_dir,
            )
        except (ValueError, PermissionError):
            res = None
        if res is not None and res.applied and _matches_pair(
            res.model,
            res.effort,
            running_model=running_model,
            running_effort=running_effort,
            model_differs=model_differs,
            effort_differs=effort_differs,
            same_model=same_model,
        ):
            return True

    return False


def matches_board_applied_model(
    role: Any,
    *,
    configured_model: str,
    configured_effort: str,
    running_model: str,
    running_effort: str,
    model_differs: bool,
    effort_differs: bool,
    session_dir: Path,
    board: BoardModelState,
    same_model: Callable[[str, str], bool],
    launched_on_running: bool = False,
) -> bool:
    """Whether `(running_model, running_effort)` is a model the board applies to `role`.

    Checks:
    1. Per-ticket complexity levels (SYRD-1036) and model tries (SYRD-1102), when
       `role` is an ephemeral implementer. When `launched_on_running` is True
       (Switchyard's own launch log proves the pane was started on that exact
       model/effort with no hand pick since), any complexity/tries launch for an
       ephemeral implementer matches.
    2. Active or recent provider fallbacks from `/api/provider-fallbacks`, and
       declared or ranked fallbacks from `/api/workflow` (SYRD-1025, SYRD-1039),
       for any ephemeral role.
    """
    from scripts.ticket_board import provider_fallback, role_kinds

    if not board.reachable or not role_is_ephemeral(role, board):
        return False

    role_name = str(getattr(role, "role", "") or "")
    declared = _declared_role(role_name, board)

    # 1. Per-ticket complexity and model tries (ephemeral implementers only).
    if isinstance(declared, Mapping) and role_kinds.has_kind(declared, role_kinds.IMPLEMENTER):
        if launched_on_running:
            return True
        if _matches_claude_complexity_levels(
            configured_model=configured_model,
            configured_effort=configured_effort,
            running_model=running_model,
            running_effort=running_effort,
            model_differs=model_differs,
            effort_differs=effort_differs,
            session_dir=session_dir,
            complexity=board.complexity,
            same_model=same_model,
        ):
            return True

    # 2. Active or recent provider fallbacks recorded by the board.
    for section in ("active", "history"):
        for item in board.fallbacks.get(section) or ():
            if not isinstance(item, Mapping) or item.get("role") != role_name:
                continue
            if str(item.get("fallback_runtime") or "").strip().lower() != "claude":
                continue
            fb_model = str(item.get("fallback_model") or "").strip()
            if fb_model and _matches_pair(
                fb_model,
                "",
                running_model=running_model,
                running_effort=running_effort,
                model_differs=model_differs,
                effort_differs=effort_differs,
                same_model=same_model,
                unset_effort_allows_any=True,
            ):
                return True

    # 3. Declared or ranked fallbacks in the workflow (or `/api/provider-fallbacks` roles list).
    fb_source: Mapping[str, Any] | None = declared
    if fb_source is None:
        for item in board.fallbacks.get("roles") or ():
            if isinstance(item, Mapping) and item.get("role") == role_name:
                fb_source = {"fallbacks": item.get("declared_fallbacks")}
                break

    if isinstance(fb_source, Mapping):
        is_ranked, exclude_providers, model_entries = provider_fallback.parse_role_fallbacks(fb_source)
        for entry in model_entries:
            if not isinstance(entry, Mapping):
                continue
            if str(entry.get("runtime") or "").strip().lower() != "claude":
                continue
            fb_model = str(entry.get("model") or "").strip()
            fb_effort = str(entry.get("effort") or "").strip()
            if fb_model and _matches_pair(
                fb_model,
                fb_effort,
                running_model=running_model,
                running_effort=running_effort,
                model_differs=model_differs,
                effort_differs=effort_differs,
                same_model=same_model,
                unset_effort_allows_any=True,
            ):
                return True
        if is_ranked:
            ranking = (
                (board.workflow.get("provider_ranking") if isinstance(board.workflow, Mapping) else None)
                or board.fallbacks.get("provider_ranking")
                or list(provider_fallback.DEFAULT_PROVIDER_RANKING)
            )
            if "claude" in ranking and "claude" not in exclude_providers:
                if _matches_claude_complexity_levels(
                    configured_model=configured_model,
                    configured_effort=configured_effort,
                    running_model=running_model,
                    running_effort=running_effort,
                    model_differs=model_differs,
                    effort_differs=effort_differs,
                    session_dir=session_dir,
                    complexity=board.complexity,
                    same_model=same_model,
                ):
                    return True

    return False
