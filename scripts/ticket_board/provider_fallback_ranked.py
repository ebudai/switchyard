"""Ranked provider fallbacks from SYRD-1036 levels and review-independence demotion (SYRD-1039).

Extracted from `provider_fallback.py` to keep each module focused and under the 1250-line soft limit:
* Project-level `provider_ranking` and role-level `fallbacks` (`"ranked"` / `{mode: "ranked", exclude?, entries?}`)
  and `fallback_level` (1-3) parsing and validation helpers.
* Level resolution (`ticket_complexity` for ephemeral implementers, `role_level` for other ephemeral roles).
* Bidirectional review-independence demotion (never exclusion) against what the other side runs at the switch.
* Candidate list resolution reading SYRD-1036's single-source level table (`ticket_complexity.resolve_for_role`).
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Mapping

from . import role_kinds, ticket_complexity, ticket_size

DEFAULT_PROVIDER_RANKING: tuple[str, ...] = ("claude", "agy-gemini", "codex", "agy-claude")
RANKED_PROVIDERS: frozenset[str] = frozenset(DEFAULT_PROVIDER_RANKING)
RANKED_PROVIDER_SPEC: dict[str, dict[str, str]] = {
    "claude": {"runtime": "claude", "family": "claude", "allowance": "", "probe_model": "claude"},
    "agy-gemini": {"runtime": "agy", "family": "gemini", "allowance": "gemini", "probe_model": "gemini"},
    "codex": {"runtime": "codex", "family": "openai", "allowance": "", "probe_model": ""},
    "agy-claude": {"runtime": "agy", "family": "claude", "allowance": "claude", "probe_model": "claude"},
}
DEFAULT_AGY_MODELS_FRESH_SECONDS = 300.0
DEFAULT_AGY_MODELS_TIMEOUT_SECONDS = 8.0
DEFAULT_AGY_MODELS_BACKOFF_SECONDS = 60.0


def _parse_agy_models_output(text: str) -> list[str]:
    found: list[str] = []
    for line in (text or "").splitlines():
        m = ticket_complexity._AGY_MODEL_LINE_RE.match(line)
        if not m:
            continue
        token = m.group(1)
        if any(prefix in token.lower() for prefix in ("gemini", "claude", "orchestrator", "gpt")):
            found.append(token)
    return found


class AgyModelsCache:
    """Non-blocking background cache for `agy models` so the listener loop never stalls (SYRD-1039)."""

    def __init__(
        self,
        *,
        fresh_seconds: float = DEFAULT_AGY_MODELS_FRESH_SECONDS,
        timeout_seconds: float = DEFAULT_AGY_MODELS_TIMEOUT_SECONDS,
        backoff_seconds: float = DEFAULT_AGY_MODELS_BACKOFF_SECONDS,
        spawn: Callable[..., Any] = subprocess.Popen,
    ) -> None:
        self.fresh_seconds = fresh_seconds
        self.timeout_seconds = timeout_seconds
        self.backoff_seconds = backoff_seconds
        self.spawn = spawn
        self.models: list[str] | None = None
        self.fetched_at: float = float("-inf")
        self.failed_at: float = float("-inf")
        self._child: Any = None
        self._out: Any = None
        self._started_at: float = 0.0

    def _close_out(self) -> str:
        text = ""
        if self._out is not None:
            try:
                self._out.seek(0)
                text = self._out.read()
            except OSError:
                pass
            try:
                self._out.close()
            except OSError:
                pass
            self._out = None
        return text

    def _kill_child(self) -> None:
        if self._child is None:
            return
        try:
            pid = getattr(self._child, "pid", None)
            if pid:
                try:
                    os.killpg(pid, signal.SIGKILL)
                except OSError:
                    self._child.kill()
            else:
                self._child.kill()
        except Exception:
            pass
        try:
            self._child.wait(timeout=1.0)
        except Exception:
            pass
        self._child = None
        self._close_out()

    def reap(self, now: float) -> None:
        if self._child is None:
            return
        rc = self._child.poll()
        if rc is None:
            if now - self._started_at >= self.timeout_seconds:
                self._kill_child()
                self.failed_at = now
            return
        text = self._close_out()
        self._child = None
        if rc == 0:
            self.models = _parse_agy_models_output(text)
            self.fetched_at = now
        else:
            self.failed_at = now

    def trigger(self, now: float, *, logger: Any = None) -> None:
        self.reap(now)
        if self._child is not None:
            return
        if self.models is not None and (now - self.fetched_at) < self.fresh_seconds:
            return
        if (now - self.failed_at) < self.backoff_seconds:
            return
        out = tempfile.TemporaryFile("w+")
        try:
            proc = self.spawn(
                ["agy", "models"],
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.DEVNULL,
                text=True,
                start_new_session=True,
            )
        except Exception as exc:
            out.close()
            self.failed_at = now
            if logger is not None:
                logger.warning("Non-blocking `agy models` refresh failed to start: %s", exc)
            return
        self._child = proc
        self._out = out
        self._started_at = now

    def get_models(self, now: float, *, logger: Any = None) -> list[str]:
        """Return cached models immediately without blocking; kick off background refresh if stale."""
        self.trigger(now, logger=logger)
        return list(self.models) if self.models is not None else []


def agy_models_cache_for(listener: Any) -> AgyModelsCache:
    cache = getattr(listener, "_agy_models_cache", None)
    if not isinstance(cache, AgyModelsCache):
        cache = AgyModelsCache()
        listener._agy_models_cache = cache
    return cache


def _text(value: Any) -> str:
    return value.decode("utf-8", errors="replace") if isinstance(value, (bytes, bytearray, memoryview)) else str(value)


def _json(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray, memoryview)):
        value = value.decode("utf-8", errors="replace")
    return json.loads(value) if isinstance(value, str) else value


def provider_id_for(
    runtime: str,
    model: str = "",
    *,
    limit: str = "",
    model_family_fn: Callable[[str, str], str] | None = None,
) -> str:
    """Map `(runtime, model)` to a ranked provider ID (`claude`, `agy-gemini`, `codex`, `agy-claude`)."""
    rt = (runtime or "").strip().lower()
    if rt == "claude":
        return "claude"
    if rt == "codex":
        return "codex"
    if rt == "agy":
        if model_family_fn is None:
            from .provider_fallback import model_family as model_family_fn
        fam = model_family_fn("agy", model) if (model or "").strip() else ""
        if fam == "claude" or (not fam and (limit or "").strip().lower() == "claude"):
            return "agy-claude"
        return "agy-gemini"
    return ""


def parse_role_fallbacks(role_def: Mapping[str, Any] | None) -> tuple[bool, frozenset[str], list[Mapping[str, Any]]]:
    """Parse a role's `fallbacks` into `(is_ranked, exclude_providers, model_entries)`."""
    if not isinstance(role_def, Mapping):
        return False, frozenset(), []
    raw = role_def.get("fallbacks")
    if raw == "ranked":
        return True, frozenset(), []
    if isinstance(raw, Mapping) and raw.get("mode") == "ranked":
        excl = frozenset(str(p) for p in (raw.get("exclude") or []) if isinstance(p, str))
        entries = [e for e in (raw.get("entries") or []) if isinstance(e, Mapping)]
        return True, excl, entries
    if isinstance(raw, list):
        return False, frozenset(), [e for e in raw if isinstance(e, Mapping)]
    return False, frozenset(), []


def validate_provider_ranking(cfg: Mapping[str, Any], need: Callable[[bool, str], None]) -> None:
    if "provider_ranking" not in cfg:
        return
    ranking = cfg["provider_ranking"]
    need(
        isinstance(ranking, list) and len(ranking) > 0,
        "invalid provider_ranking: must be a non-empty array of known providers",
    )
    seen_prov: set[str] = set()
    for prov in ranking:
        need(
            isinstance(prov, str) and prov in RANKED_PROVIDERS,
            f"invalid provider_ranking: unknown provider: {prov}",
        )
        need(
            prov not in seen_prov,
            f"invalid provider_ranking: duplicate provider: {prov}",
        )
        seen_prov.add(prov)


def validate_ranked_object(fallbacks: Mapping[str, Any], name: str, need: Callable[[bool, str], None]) -> list[Any] | None:
    fb_keys = set(fallbacks)
    need(
        fb_keys <= {"mode", "exclude", "entries", "max_size"} and fallbacks.get("mode") == "ranked",
        f'invalid fallbacks: ranked object must have mode="ranked" and optional exclude/entries/max_size: {name}',
    )
    if "exclude" in fallbacks:
        excl = fallbacks["exclude"]
        need(
            isinstance(excl, list),
            f"invalid fallbacks: exclude must be an array of known providers: {name}",
        )
        seen_excl: set[str] = set()
        for prov in excl:
            need(
                isinstance(prov, str) and prov in RANKED_PROVIDERS,
                f"invalid fallbacks: unknown excluded provider {prov}: {name}",
            )
            need(
                prov not in seen_excl,
                f"invalid fallbacks: duplicate excluded provider {prov}: {name}",
            )
            seen_excl.add(prov)
    ticket_size.validate_ranked(fallbacks, RANKED_PROVIDERS, name, need)
    if "entries" in fallbacks:
        need(
            isinstance(fallbacks["entries"], list),
            f"invalid fallbacks: entries must be an array of {{runtime, model}} entries: {name}",
        )
        return fallbacks["entries"]
    return None


def validate_fallback_level(role: Mapping[str, Any], name: str, *, is_ranked: bool, need: Callable[[bool, str], None]) -> None:
    if "fallback_level" not in role:
        return
    lvl = role["fallback_level"]
    need(
        type(lvl) is int and lvl in (1, 2, 3),
        f"invalid fallback_level: must be an integer 1, 2, or 3: {name}",
    )
    need(
        role.get("runtime") is not None and role.get("ephemeral") is True and is_ranked,
        f"invalid fallback_level: only ephemeral roles with ranked fallbacks may set fallback_level: {name}",
    )


def is_implementer_role(role_def: Mapping[str, Any] | None) -> bool:
    if not isinstance(role_def, Mapping):
        return False
    if role_def.get("kind") in {"router", "reviewer", "director", "user", "research"}:
        return False
    return role_kinds.has_kind(role_def, role_kinds.IMPLEMENTER)


def is_reviewer_role(role_def: Mapping[str, Any] | None) -> bool:
    return isinstance(role_def, Mapping) and role_kinds.has_kind(role_def, role_kinds.REVIEWER)


def ticket_complexity_row(conn: Any, ticket_id: str) -> tuple[int | None, bool]:
    try:
        row = conn.execute(
            "SELECT complexity, allow_fable FROM ticket_board.ticket_complexity WHERE ticket_id = %s",
            (ticket_id,),
        ).fetchone()
    except Exception:
        return None, False
    if row is None:
        return None, False
    if isinstance(row, dict):
        return row.get("complexity"), bool(row.get("allow_fable"))
    return row[0], bool(row[1])


def project_complexity_config(conn: Any) -> tuple[dict[str, Any], bool]:
    try:
        row = conn.execute(
            "SELECT mappings, fable_enabled FROM ticket_board.project_complexity_config WHERE singleton"
        ).fetchone()
    except Exception:
        return {}, False
    if row is None:
        return {}, False
    raw_map = row["mappings"] if isinstance(row, dict) else row[0]
    fable = bool(row["fable_enabled"] if isinstance(row, dict) else row[1])
    parsed = _json(raw_map)
    return (parsed if isinstance(parsed, dict) else {}), fable


def resolve_fallback_level(
    conn: Any,
    role_def: Mapping[str, Any],
    role: str,
    in_flight: list[str],
    *,
    reserved_ticket_fn: Callable[[Any, str], str],
) -> tuple[int | None, str, bool]:
    """Determine `(level, source, allow_fable)` for a ranked fallback role."""
    if is_implementer_role(role_def):
        # The role's active ticket, which is the one the new pane is handed; the lowest-numbered one is another as
        # soon as it is in review, and gave a level 3 ticket the model of a level 2 one (SYRD-1155).
        ticket_id = reserved_ticket_fn(conn, role) or (in_flight[0] if in_flight else "")
        if ticket_id:
            level, allow_fable = ticket_complexity_row(conn, ticket_id)
            if type(level) is int and level in (1, 2, 3):
                return level, "ticket_complexity", allow_fable
        return None, "", False
    lvl = role_def.get("fallback_level")
    if type(lvl) is int and lvl in (1, 2, 3):
        return lvl, "role_level", False
    return None, "", False


def _role_live_family(
    role: str,
    role_def: Mapping[str, Any] | None,
    registrations: Mapping[str, dict[str, Any]],
    active_fbs: Mapping[str, dict[str, Any]],
    health_models: Mapping[str, str],
    *,
    model_family_fn: Callable[[str, str], str],
    live_model_fn: Callable[..., str],
) -> str:
    """Model family a role is running at the switch (never assuming its configured primary)."""
    fb = active_fbs.get(role)
    if fb is not None:
        return model_family_fn(str(fb.get("fallback_runtime") or ""), str(fb.get("fallback_model") or ""))
    reg = registrations.get(role)
    if reg is not None:
        rt = str(reg.get("runtime") or "")
        md = live_model_fn(reg, None, role=role, health_models=health_models)
        return model_family_fn(rt, md)
    rt = str((role_def or {}).get("runtime") or "")
    md = str(health_models.get(role) or "")
    return model_family_fn(rt, md)


def review_independence_demoted_families(
    conn: Any,
    workflow: Mapping[str, Any],
    role_def: Mapping[str, Any],
    role: str,
    registrations: Mapping[str, dict[str, Any]],
    active_fbs: Mapping[str, dict[str, Any]],
    health_models: Mapping[str, str],
    in_flight: list[str],
    *,
    model_family_fn: Callable[[str, str], str],
    live_model_fn: Callable[..., str],
    logger: Any = None,
) -> set[str]:
    """Families to demote (never exclude) for cross-model review independence at the switch (SYRD-1039)."""
    demoted: set[str] = set()
    roles_by_name = {
        str(r.get("name") or ""): r
        for r in (workflow.get("roles") or [])
        if isinstance(r, Mapping) and r.get("name")
    }
    try:
        row = conn.execute(
            "SELECT ticket_board.review_independence_context(%s, %s::text[]) AS ctx",
            (role, list(in_flight)),
        ).fetchone()
        raw_ctx = row["ctx"] if isinstance(row, dict) else (row[0] if row else None)
        ctx = _json(raw_ctx) if raw_ctx is not None else {}
    except Exception as exc:
        if logger is not None:
            logger.warning("Review-independence context lookup failed for %s: %s", role, exc)
        ctx = {}

    kind = str((ctx or {}).get("kind") or "")
    if kind == "implementer":
        for rev in (ctx.get("reviewers") or []):
            rev_name = str(rev or "")
            rev_def = roles_by_name.get(rev_name)
            if not rev_name or not rev_def:
                continue
            fam = _role_live_family(
                rev_name, rev_def, registrations, active_fbs, health_models,
                model_family_fn=model_family_fn, live_model_fn=live_model_fn,
            )
            if fam:
                demoted.add(fam)
        return demoted

    if kind == "reviewer":
        families = [str(f) for f in (ctx.get("families") or []) if isinstance(f, str) and f]
        if families:
            demoted.update(families)
            return demoted
        for name, rdef in roles_by_name.items():
            if name != role and rdef.get("active") and is_implementer_role(rdef):
                fam = _role_live_family(
                    name, rdef, registrations, active_fbs, health_models,
                    model_family_fn=model_family_fn, live_model_fn=live_model_fn,
                )
                if fam:
                    demoted.add(fam)
        return demoted

    return demoted


def order_ranked_providers(
    ranking: list[str] | tuple[str, ...],
    *,
    cur_provider: str = "",
    exclude: frozenset[str] = frozenset(),
    demoted_families: set[str] | frozenset[str] = frozenset(),
) -> list[str]:
    """Order ranked providers: skip excluded and current provider, demote matching families without excluding."""
    filtered = [
        p for p in ranking
        if isinstance(p, str) and p in RANKED_PROVIDERS and p not in exclude and p != cur_provider
    ]
    non_demoted = [p for p in filtered if RANKED_PROVIDER_SPEC[p]["family"] not in demoted_families]
    demoted = [p for p in filtered if RANKED_PROVIDER_SPEC[p]["family"] in demoted_families]
    return non_demoted + demoted


def resolve_provider_candidate(
    prov: str,
    *,
    level: int,
    demoted_families: set[str] | frozenset[str] = frozenset(),
    project_mappings: Mapping[str, Any] | None = None,
    allow_fable: bool = False,
    project_fable_enabled: bool = False,
    available_models_by_provider: Mapping[str, list[str] | tuple[str, ...]] | None = None,
    agy_models_reader: Callable[[], list[str]] | None = None,
    codex_cache_path: Path | None = None,
    claude_cache_dir: Path | None = None,
    model_family_fn: Callable[[str, str], str] | None = None,
) -> dict[str, Any] | None:
    """Resolve one provider at `level` from SYRD-1036's single-source level table; None if no model at this level."""
    if model_family_fn is None:
        from .provider_fallback import model_family as model_family_fn
    spec = RANKED_PROVIDER_SPEC[prov]
    avail = None
    if isinstance(available_models_by_provider, Mapping) and prov in available_models_by_provider:
        avail = available_models_by_provider[prov]
    res = ticket_complexity.resolve_for_role(
        spec["runtime"],
        spec["probe_model"],
        level,
        project_mappings=project_mappings,
        allow_fable=allow_fable,
        project_fable_enabled=project_fable_enabled,
        available_models=avail,
        agy_models_reader=agy_models_reader,
        codex_cache_path=codex_cache_path,
        claude_cache_dir=claude_cache_dir,
    )
    if not res.applied or not res.model:
        return None
    fam = model_family_fn(res.runtime, res.model) or spec["family"]
    return {
        "runtime": res.runtime,
        "model": res.model,
        "effort": res.effort,
        "billing": "",
        "provider": prov,
        "family": fam,
        "demoted": fam in demoted_families,
    }


def resolve_ranked_candidates(
    *,
    ranking: list[str] | tuple[str, ...],
    level: int,
    cur_provider: str = "",
    exclude: frozenset[str] = frozenset(),
    demoted_families: set[str] | frozenset[str] = frozenset(),
    project_mappings: Mapping[str, Any] | None = None,
    allow_fable: bool = False,
    project_fable_enabled: bool = False,
    available_models_by_provider: Mapping[str, list[str] | tuple[str, ...]] | None = None,
    agy_models_reader: Callable[[], list[str]] | None = None,
    codex_cache_path: Path | None = None,
    claude_cache_dir: Path | None = None,
    model_family_fn: Callable[[str, str], str] | None = None,
) -> list[dict[str, Any]]:
    """Build the ordered ranked fallback candidates for `level` from SYRD-1036's single-source level table."""
    ordered = order_ranked_providers(
        ranking, cur_provider=cur_provider, exclude=exclude, demoted_families=demoted_families,
    )
    candidates: list[dict[str, Any]] = []
    for prov in ordered:
        entry = resolve_provider_candidate(
            prov,
            level=level,
            demoted_families=demoted_families,
            project_mappings=project_mappings,
            allow_fable=allow_fable,
            project_fable_enabled=project_fable_enabled,
            available_models_by_provider=available_models_by_provider,
            agy_models_reader=agy_models_reader,
            codex_cache_path=codex_cache_path,
            claude_cache_dir=claude_cache_dir,
            model_family_fn=model_family_fn,
        )
        if entry is not None:
            candidates.append(entry)
    return candidates
