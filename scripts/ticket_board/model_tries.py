"""The listener's side of the tries (SYRD-1102): what each rated ticket starts with, and what the finished ones settled.

`choose` runs inside the hand-over of a ticket to an ephemeral implementer (complexity_session), after the level table has
said what the ticket would normally get. It answers with the same resolution, or one with another CLI, model or effort,
and the same words: whatever is said of it on the ticket is what is said of any other. What was chosen, and whether it is
a try, is in a table that no role can read.

`run_pass` reads agy's allowance while the tries are on, and decides again once tickets have finished.

What may be tried is what the role may run anyway, its own CLI and its declared fallbacks, as far as each is signed in,
not on hold, allowed by the project's model policy, and measurable (model_cost.way_of).
"""

from __future__ import annotations

import dataclasses
import json
import random
import re
import time
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from . import (agy_usage, api_credits, model_choice, model_cost, model_outcomes, model_policy, openrouter_free, provider_fallback,
               provider_fallback_ranked as ranked, session_context, shared_allowance, ticket_complexity as tc, ticket_size, training_policy)
from .model_choice import Level, Offer, Setting

PASS_SECONDS = 60.0
#: Work where a cheaper model's mistake costs most: nothing below the normal setting is tried on it.
GUARDED = re.compile(r"\b(secur|auth(?!or)|credential|permission|secret|privileg|sandbox|migrat|release|upgrade|deploy|install"
                     r"|rollback|roll back|pgu\d)", re.IGNORECASE)
_KINDS = {model_cost.CLAUDE_PLAN: "claude", model_cost.CREDITS: "claude", model_cost.AGY_GEMINI: "agy:gemini",
          model_cost.AGY_CLAUDE: "agy:claude"}
_RUNTIMES = {model_cost.CLAUDE_PLAN: "claude", model_cost.CREDITS: "claude-sdk", model_cost.AGY_GEMINI: "agy",
             model_cost.AGY_CLAUDE: "agy", model_cost.FREE: openrouter_free.RUNTIME}
#: The ranked fallback provider each way is, which a role's fallbacks may leave out or limit by size.
_PROVIDERS = {model_cost.CLAUDE_PLAN: "claude", model_cost.AGY_GEMINI: "agy-gemini", model_cost.AGY_CLAUDE: "agy-claude"}
_START = "ticket_board.model_try_start(text,text)"


def _json(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray, memoryview)):
        value = bytes(value).decode("utf-8", errors="replace")
    return json.loads(value) if isinstance(value, str) else value


def _ask(conn: Any, call: str, parameters: Sequence[Any] = ()) -> Any:
    row = conn.execute(f"SELECT ticket_board.{call}::text AS answer", tuple(parameters)).fetchone()
    return _json(row["answer"] if isinstance(row, dict) else row[0]) if row else None


def start_info(conn: Any, ticket_id: str, role: str) -> dict[str, Any]:
    """What the board knows before a hand-over; {} on a board without the tries."""
    if not provider_fallback._has_fn(conn, _START):
        return {}
    return _ask(conn, "model_try_start(%s, %s)", (ticket_id, role)) or {}


def listener_of(session_clear: Any) -> Any:
    return getattr(getattr(session_clear, "refresh_workflow", None), "__self__", None)


# What a role may start a level with.

class Offers:
    """The settings of every way of paying that one role has."""

    def __init__(self, role_def: Mapping[str, Any], *, claude_models: Sequence[str] | None, agy_models: Sequence[str],
                 mappings: Mapping[str, Any], policy: model_policy.Policy) -> None:
        self.role_def, self.claude_models, self.agy_models = role_def, claude_models, list(agy_models)
        self.mappings, self.policy = mappings or {}, policy
        self._ranked, self._left_out, self._entries = provider_fallback.parse_role_fallbacks(role_def)
        self._refused: dict[tuple[str, str], bool] = {}

    def declared(self) -> list[str]:
        """The ways its workflow entry lets the role pay, in the order of its fallbacks."""
        entries = [model_cost.way_of(str(entry.get("runtime") or ""), str(entry.get("model") or "")) for entry in self._entries]
        by_rank = [way for way, provider in _PROVIDERS.items() if provider not in self._left_out] if self._ranked else []
        return [way for way in dict.fromkeys([*entries, *by_rank]) if way]

    def _normal(self, way: str, level: int) -> Setting | None:
        """The level table's setting."""
        kind, runtime = _KINDS[way], _RUNTIMES[way]
        res = tc.resolve_for_role(runtime, kind.rpartition(":")[2], level,
                                  available_models=self.agy_models if runtime == "agy" else self.claude_models)
        return Setting(res.runtime, res.model, res.effort) if res.applied and res.model else None

    def _all(self, way: str) -> list[Setting]:
        """Every model of the kind in its newest version, with every effort."""
        kind, runtime = _KINDS[way], _RUNTIMES[way]
        if kind == "claude":
            table = [self._normal(way, level) for level in tc.LEVELS]
            return [Setting(runtime, one.model, effort) for one in table if one for effort in model_choice.EFFORTS]
        newest: dict[tuple[int, int], str] = {}
        for model in self.agy_models:
            place = model_choice.rank(kind, model, "") if model_cost.way_of("agy", model) == way else None
            if place and tc._version_tuple(model) > tc._version_tuple(newest.get(place, "")):
                newest[place] = model
        return [Setting(runtime, model) for model in newest.values()]

    def mapped(self, way: str, model: str, level: int) -> bool:
        """An entry in the project's own mapping is a pin."""
        runtime = _RUNTIMES[way]
        return any(isinstance(self.mappings.get(key), Mapping) and str(level) in self.mappings[key]
                   for key in {runtime, tc.mapping_key_for(runtime, model)})

    def allowed(self, setting: Setting, own_runtime: str) -> bool:
        key = setting.runtime, setting.model
        if key not in self._refused:
            endpoint = str(self.role_def.get("endpoint") or "") if setting.runtime == "claude-glm" else ""
            env = {"SWITCHYARD_GLM_ENDPOINT": endpoint} if endpoint else None
            self._refused[key] = bool(model_policy.refusal(
                self.policy, *key, accounts=training_policy.own_accounts(setting.runtime, env=env),
                held=setting.runtime == own_runtime, endpoint=endpoint))
        return not self._refused[key]

    def of(self, way: str, level: int, *, from_normal: bool, own: Setting | None = None,
           levels: Mapping[str, Any] | None = None, over: str = "") -> Offer | None:
        """`own` is what the role itself normally starts this level with, where this is its own way of paying. `levels` is
        what was settled for every level: complexity 3 has below its normal setting only what is earned there (SYRD-1262).
        `over` is the role's own way where this is another one; without it, that of any role."""
        own_runtime = own.runtime if own else str(self.role_def.get("runtime") or "")
        if way == model_cost.FREE:  # no level table has a free model, so nothing says that one is as good as the normal one
            entries = [Setting(str(e["runtime"]), str(e["model"]), str(e.get("effort") or "")) for e in self._entries
                       if model_cost.way_of(str(e.get("runtime") or ""), str(e.get("model") or "")) == way]
            found = [one for one in dict.fromkeys([*([own] if own else []), *entries]) if self.allowed(one, own_runtime)]
            if level == 3:
                found = [one for one in found if one == own or free_earned_on_three(one, levels or {}, way if own else over)]
            if own and from_normal:
                found = [own]
            return Offer(found[0], tuple(found)) if found and (own or not from_normal) else None
        if _RUNTIMES[way] == "agy" and not self.agy_models:
            return None
        normal, ceiling = own or self._normal(way, level), self._normal(way, min(level + 1, 3))
        if normal is None or ceiling is None or self.mapped(way, normal.model, level) or not self.allowed(normal, own_runtime):
            return None
        settings = [one for one in self._all(way) if self.allowed(one, own_runtime)]
        if level == 3:
            settings = [one for one in settings if earned_on_three(one, levels or {})]
        # On complexity 3 the level's own normal setting is the ceiling too.
        return model_choice.within(_KINDS[way], settings, normal=normal, ceiling=normal if level == 3 else ceiling, from_normal=from_normal)

    def too_small(self, way: str, size: str | None) -> bool:
        """Whether the role's fallback of this way does not take a ticket this large."""
        fallbacks = self.role_def.get("fallbacks")
        limits = fallbacks.get("max_size") or {} if isinstance(fallbacks, Mapping) else {}
        entries = [e for e in self._entries if model_cost.way_of(str(e.get("runtime") or ""), str(e.get("model") or "")) == way]
        said = [e.get("max_size") for e in entries] if entries else [limits.get(_PROVIDERS.get(way, ""))]
        return any(limit and ticket_size.exceeds(size, limit) for limit in said)


def earned_on_three(setting: Setting, levels: Mapping[str, Any]) -> bool:
    """Whether a setting below complexity 3's normal one may be tried there: its model took complexity 2 from that level's
    normal setting, in this way of paying and with no more effort than this, or it has complexity 3 already."""
    state = lambda level: levels.get(str(level)) or {}  # noqa: E731
    way = setting.way
    if (state(3).get("best") or {}).get(way) == setting.key:
        return True
    won = model_choice.setting_of((state(2).get("best") or {}).get(way, ""))
    offer = (state(2).get("offers") or {}).get(way) or {}
    if won is None or won.key == offer.get("normal") or won.key not in (offer.get("settings") or []):
        return False
    here, there = (model_choice.rank(_KINDS[way], one.model, one.effort) for one in (setting, won)) if way in _KINDS else (None, None)
    return here is not None and there is not None and setting.named == won.named and here >= there


def free_earned_on_three(setting: Setting, levels: Mapping[str, Any], over: str) -> bool:
    """The same for a free model, which has no rank among the others: it is what complexity 2, or 3 already, starts with
    in place of the role's own way of paying (`over`), or of the free model that the role has itself."""
    for level in ("2", "3"):
        state = levels.get(level) or {}
        normal = ((state.get("offers") or {}).get(model_cost.FREE) or {}).get("normal")
        if (state.get("best") or {}).get(over) == setting.key != normal:
            return True
        reached, won = [over], state.get("cheaper") or []
        for way in reached:
            reached += [one for one, two, _key in won if two == way and one not in reached]
        if any(one == model_cost.FREE and key == setting.key and (not over or two in reached) for one, two, key in won):
            return True
    return False


def ready(listener: Any, gate: Any, conn: Any, way: str, model: str, *, home: Path | None = None) -> bool:
    """Whether a CLI is signed in and has something left. What cannot be told counts as no."""
    billing = api_credits.API_CREDITS_BILLING if way == model_cost.CREDITS else ""
    if provider_fallback._target_hold(conn, _RUNTIMES[way], model, billing=billing).get("held"):
        return False
    if way == model_cost.CLAUDE_PLAN:
        return bool(model_cost.claude_plan(home))
    if way == model_cost.CREDITS:
        try:
            return bool(api_credits.read_api_credits_key())
        except api_credits.CredentialError:
            return False
    if way == model_cost.FREE:
        return openrouter_free.key_ready(home)
    tracker = agy_usage.tracker_for(gate) if gate is not None else None
    reading = tracker.reading if tracker is not None else None
    now = time.time() if gate is None else _wall(gate)
    if reading is None or not reading.ok or now - reading.read_at > 3 * agy_usage.fresh_seconds():
        return False
    left = reading.allowance("claude" if way == model_cost.AGY_CLAUDE else "gemini")
    return left is not None and left.out is False


def _wall(gate: Any) -> float:
    clock = getattr(gate, "wall_clock", None)
    return float(clock()) if callable(clock) else time.time()


def _agy_models(listener: Any, session_clear: Any = None) -> list[str]:
    reader = getattr(listener, "agy_models_reader", None)
    if callable(reader):
        return list(reader())
    if listener is None:
        return list(getattr(session_clear, "complexity_available_models", None) or [])
    return ranked.agy_models_cache_for(listener).get_models(time.monotonic(), logger=getattr(listener, "logger", None))


def _reviewer_families(listener: Any, conn: Any, role_def: Mapping[str, Any], role: str, ticket_id: str) -> set[str] | None:
    """The model families of the roles that will review the ticket; None when that cannot be told."""
    workflow = getattr(listener, "workflow", None)
    if not isinstance(workflow, Mapping):
        return None
    rows = conn.execute("SELECT role, runtime, process_pid FROM ticket_board.role_runtime_assignments WHERE process_pid IS NOT NULL").fetchall()
    values = [tuple(row.values()) if isinstance(row, dict) else tuple(row) for row in rows]
    registrations = {provider_fallback._text(name): {"runtime": provider_fallback._text(runtime), "pid": int(pid)}
                     for name, runtime, pid in values}
    return ranked.review_independence_demoted_families(
        conn, workflow, role_def, role, registrations, provider_fallback._active_fallback_map(conn), provider_fallback._health_models(conn),
        [ticket_id], model_family_fn=provider_fallback.model_family, live_model_fn=provider_fallback._live_model,
        logger=getattr(listener, "logger", None))


# One ticket.

def choose(
    session_clear: Any, conn: Any, info: Mapping[str, Any], res: tc.ComplexityResolution, *, ticket_id: str, role: str,
    role_def: Mapping[str, Any], allow_fable: bool, on_fallback: bool, pulled: bool, mappings: Mapping[str, Any],
    available_models: Sequence[str] | None = None, home: Path | None = None,
) -> tc.ComplexityResolution:
    """What the ticket starts, or goes on, with: `res`, or the same with another setting."""
    level = res.complexity
    if not info.get("enabled") or level is None or allow_fable or not res.applied:
        return res
    own = Setting(res.runtime, res.model, res.effort)
    way = own.way
    listener, gate = listener_of(session_clear), session_clear.gate()
    policy = model_policy.read_policy(str(getattr(listener, "project", "") or getattr(session_clear, "project", "") or ""))
    offers = Offers(role_def, claude_models=available_models if own.runtime in ("claude", "claude-sdk") else None,
                    agy_models=_agy_models(listener, session_clear), mappings=mappings, policy=policy)
    guarded, levels = bool(GUARDED.search(str(info.get("words") or ""))), info.get("levels") or {}
    # A pulled ticket keeps its conversation. Where the CLI cannot take one along to another model, a ticket that is sent
    # back would stay below the normal setting.
    lowest = guarded or pulled and own.runtime not in session_context.RESUME_COMMANDS
    mine = offers.of(way, level, from_normal=lowest, own=own, levels=levels) if way else None
    if mine is None:
        return res
    state = levels.get(str(level))
    pinned = level in (info.get("pinned") or [])

    def as_(setting: Setting) -> tc.ComplexityResolution:
        return res if setting == own else dataclasses.replace(res, runtime=setting.runtime, model=setting.model, effort=setting.effort)

    if on_fallback:  # the hold chose the provider; only what is known of it plays a part
        if pinned or info.get("sent_back"):
            return res
        found = model_choice.start(Level([], {way: mine}, state, 0.0), [way])
        return as_(found[0]) if found else res

    decision = info.get("decision")
    if decision and (decision["ended_why"] or decision["role"] != role or decision["level"] != level) and info.get("begun"):
        return res
    if info.get("begun") and not decision:
        return res  # it was started before the tries were on

    def usable(other: str, model: str) -> bool:
        return other == way or ready(listener, gate, conn, other, model, home=home) and shared_allowance.granted(
            conn, role, ticket_id, _RUNTIMES[other], model)  # SYRD-1104

    if decision and info.get("begun"):
        setting = Setting(decision["runtime"], decision["model"], decision["effort"])
        if setting.way != way and not usable(setting.way, setting.model):
            return res
        if not info.get("sent_back"):
            return as_(setting)
        there = mine if setting.way == way else offers.of(setting.way, level, from_normal=lowest, levels=levels)
        if there is None or setting.way == model_cost.FREE:
            return res
        return as_(model_choice.rework(setting, there.normal, _KINDS[setting.way]))
    if pinned or decision and decision["ended_why"]:
        return res

    full, among = {way: offers.of(way, level, from_normal=False, own=own, levels=levels) or mine}, {way: mine}
    others = [other for other in offers.declared() if other != way] if not pulled else []
    if others:
        own_family = provider_fallback.model_family(own.runtime, own.model)
        reviewers = _reviewer_families(listener, conn, role_def, role, ticket_id)
        for other in others:
            offer, here = (offers.of(other, level, from_normal=floor, levels=levels, over=way) for floor in (False, lowest))
            if offer is None or here is None or offers.too_small(other, info.get("size")) or not usable(other, here.normal.model):
                continue
            family = provider_fallback.model_family(here.normal.runtime, here.normal.model)
            # Where the work is reviewed by another model family than did it, it stays so.
            if family != own_family and (reviewers is None or family in reviewers):
                continue
            full[other], among[other] = offer, here
    ways = list(among)
    if decision and (decision["role"], decision["level"], decision["guarded"]) == (role, level, guarded):
        kept = Setting(decision["runtime"], decision["model"], decision["effort"])
        if kept.way in among and kept in among[kept.way].settings:
            return as_(kept)
    # Chance decides once for a ticket, even if its role or its rating still changes before it starts.
    draw = (0.0 if decision["tried"] else 1.0) if decision else getattr(session_clear, "model_try_draw", random.SystemRandom().random)()
    one_in = int(info.get("one_in") or model_choice.ONE_IN)
    now = time.time()
    done: Iterable[dict[str, Any]] = ()
    failures: list[tuple[Setting, float]] = []
    if draw < model_choice.most(one_in):
        facts = _ask(conn, "model_try_facts()")
        done = model_outcomes.evidence(model_outcomes.outcomes(facts, plan=model_cost.claude_plan(home)), level)
        failures = model_outcomes.failures(facts, level)
    found = model_choice.start(Level(done, full, state, now, failures), ways, among=among, draw=draw, one_in=one_in)
    setting, tried = found if found else (own, False)
    recorded = _ask(conn, "record_model_try(%s, %s, %s, %s, %s, %s, %s, %s, %s::text[])",
                    (ticket_id, role, level, guarded, tried, *setting, sorted(ways)))
    return as_(setting) if recorded else res


def end(conn: Any, ticket_id: str, why: str) -> bool:
    """The ticket could not start with what was chosen: it goes on with the normal setting. False if that was said before."""
    if not provider_fallback._has_fn(conn, "ticket_board.end_model_try(text,text)"):
        return False
    return bool(_ask(conn, "end_model_try(%s, %s)", (ticket_id, why)))


# The listener's pass.

def _of_board(listener: Any, conn: Any, level: int, mappings: Mapping[str, Any], levels: Mapping[str, Any]) -> dict[str, Offer]:
    """What the project's ephemeral implementers together have for a level, held or not: a hold ends, and what was learned
    of a provider stays."""
    policy = model_policy.read_policy(str(getattr(listener, "project", "") or ""))
    found: dict[str, Offer] = {}
    for role_def in (listener.workflow or {}).get("roles") or []:
        if not (isinstance(role_def, Mapping) and role_def.get("active") and role_def.get("ephemeral") is True
                and ranked.is_implementer_role(role_def)):
            continue
        offers = Offers(role_def, claude_models=None, agy_models=_agy_models(listener), mappings=mappings, policy=policy)
        runtime = str(role_def.get("runtime") or "")
        own = [way for way, its in _RUNTIMES.items() if its == runtime and way in (model_cost.CLAUDE_PLAN, model_cost.CREDITS)]
        over = own[0] if own else model_cost.FREE if runtime == "hermes" else ""
        for way in dict.fromkeys([*own, *offers.declared(), *([model_cost.AGY_GEMINI, model_cost.AGY_CLAUDE] if runtime == "agy" else [])]):
            offer = offers.of(way, level, from_normal=False, levels=levels, over=over)
            if offer is not None:
                before = found.get(way)
                found[way] = offer if before is None else Offer(before.normal, tuple(dict.fromkeys([*before.settings, *offer.settings])))
    return found


def _read_allowance(listener: Any, gate: Any, conn: Any, state: dict[str, Any]) -> None:
    """Keep agy's reading fresh, since a ticket's use is the difference of the ones around it. It asks no model."""
    if not agy_usage.is_enabled(listener, gate):
        return
    tracker, now = agy_usage.tracker_for(gate), _wall(gate)
    tracker.reap(now, logger=listener.logger)
    if not tracker.is_fresh(now) and not tracker.in_failure_backoff(now):
        tracker.trigger(listener, gate, now, logger=listener.logger)
    reading = tracker.reading
    if reading is None or not reading.ok or state.get("read_at") == reading.read_at:
        return
    for name, left in reading.allowances.items():
        if left.week_left is not None:
            conn.execute("SELECT ticket_board.note_allowance_reading(%s, %s::numeric, to_timestamp(%s), to_timestamp(%s))",
                         (f"agy:{name}", left.week_left, left.week_reset_at, reading.read_at))
    state["read_at"] = reading.read_at


def run_pass(listener: Any, conn: Any, *, now: float | None = None, home: Path | None = None) -> int:
    """Read the allowance, and decide the levels with newly finished tickets again. How many levels it looked at."""
    gate = getattr(getattr(listener, "activity_gate", None), "__self__", None)
    if gate is None or not hasattr(gate, "state_store"):  # no panes, as for the token pass
        return 0
    state = listener.__dict__.setdefault("_model_tries", {"last": float("-inf")})
    now = time.monotonic() if now is None else now
    if now - state["last"] < PASS_SECONDS:
        return 0
    state["last"] = now
    try:
        if not provider_fallback._has_fn(conn, "ticket_board.model_tries_to_count()"):
            return 0
        waiting = _ask(conn, "model_tries_to_count()")
        if waiting is None:  # off
            return 0
        _agy_models(listener)  # asked for now, so that the next hand-over has the list
        _read_allowance(listener, gate, conn, state)
        conn.execute("SELECT ticket_board.settle_allowance_points()")
        if not waiting:
            return 0
        facts, plan = _ask(conn, "model_try_facts()"), model_cost.claude_plan(home)
        found = model_outcomes.outcomes(facts, plan=plan)
        for number, tickets in waiting.items():
            _settle(listener, conn, facts, found, int(number), tickets, plan)
        return len(waiting)
    except Exception as exc:
        listener.logger.warning("the choice of models by trying failed: %s", exc)
        return 0


def _settle(listener: Any, conn: Any, facts: Mapping[str, Any], found: list[dict[str, Any]], number: int,
            tickets: list[str], plan: str) -> None:
    good = model_outcomes.evidence(found, number)
    levels = {key: one.get("state") or {} for key, one in facts["levels"].items()}
    level = Level(good, _of_board(listener, conn, number, facts["mappings"], levels), levels.get(str(number)) or {}, time.time(),
                  model_outcomes.failures(facts, number))
    changes = [] if number in (facts["settings"].get("pinned") or []) else level.settle()
    not_free = level.best_not_free()
    state = {**level.state(), "plan": plan, "not_free": not_free.key if not_free else "", "offers": {
        way: {"normal": offer.normal.key, "settings": [one.key for one in offer.settings]} for way, offer in level.offers.items()}}
    conn.execute("SELECT ticket_board.save_model_try_level(%s, %s::jsonb, %s::jsonb, %s::text[], %s)",
                 (number, json.dumps(state), json.dumps([{**change, "at": level.now} for change in changes]), tickets,
                  model_outcomes.notice(number, changes, good) if changes else ""))
