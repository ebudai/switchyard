"""The listener's side of an allowance that several projects share: a ticket's share is asked for before it starts (SYRD-1104).

Two allowances belong to an account and not to a project: OpenRouter's free requests of the day, and the monthly API
credits. The host's root service (`scripts/shared_allowances.py`) keeps what every project has reserved. It reads this
board and answers on it (`shared_allowance_ops`); nothing here calls the host. So this module only

* asks, before an ephemeral role is handed a new ticket on such an allowance, and holds the hand-over until the answer
  (`hold_delivery`); before a fallback or a tried model on one is chosen (`candidate`, `granted`);
* moves a role whose ticket was refused to its next choice (`refused_hold`, which the fallback pass treats like a hold);
* says which shares are still needed, and what was used (`run`).

It never keeps a ticket waiting for another project. No answer in `ANSWER_SECONDS`, nothing else to start on, or a
service that is silent or cannot read its record: the ticket starts, as it did before there was a service, and the last is
told to the Director once. A board the service never wrote to makes no ask at all.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from . import api_credits, complexity_evidence, openrouter_free, peer_identity, role_kinds, ticket_size

FREE, CREDITS = openrouter_free.ALLOWANCE, api_credits.API_CREDITS_ALLOWANCE
ALLOWANCES = (FREE, CREDITS)
#: The most model calls of each size (ticket_size.SIZE_MAX_CALLS); the largest ticket measured took 301, and one with no
#: size counts as large. A review is one role's calls: 90% of 81 measured review rounds took 33 or fewer, the most was 65.
CALLS = {**ticket_size.SIZE_MAX_CALLS, "large": 300}
REVIEW_CALLS = 50
#: Room for one more round. The two measured second rounds took 0.09 and 0.45 of the first.
MARGIN = 1.5
#: Until this board's own credit rounds say what a call costs. SYRD-1110's 58 calls cost $12.95, half of it avoidable.
DOLLARS_A_CALL = 0.15

HEARD_SECONDS = 120.0
ANSWER_SECONDS = 30.0
#: A refused ticket whose role still has not moved after this starts where it is.
STUCK_SECONDS = 180.0
#: A refusal is asked again after this: another project may have given something back.
REFUSED_SECONDS = 900.0
#: How long a granted share outlives its reason: a role on its way to that provider, or a pane being restarted.
MOVING_SECONDS, GONE_SECONDS = 180.0, 300.0
READ_SECONDS, TELL_AGAIN_SECONDS = 10.0, 60.0
HOLD_ERROR = "shared_allowance"
REASON = "shared_allowance_reserved"


def _value(row: Any) -> Any:
    value = None if row is None else next(iter(row.values())) if isinstance(row, dict) else row[0]
    return value.decode("utf-8", "replace") if isinstance(value, (bytes, bytearray, memoryview)) else value


def state_of(conn: Any) -> dict[str, Any]:
    """What the board knows, {} on one older than this."""
    if not _value(conn.execute("SELECT to_regprocedure('ticket_board.shared_allowance_state()') IS NOT NULL").fetchone()):
        return {}
    found = _value(conn.execute("SELECT ticket_board.shared_allowance_state()::text").fetchone())
    return json.loads(found) if isinstance(found, str) else {}


def takes_part(state: Mapping[str, Any]) -> bool:
    """Whether the host's service ever wrote to this board, and the User did not leave the project out."""
    return state.get("heard_at") is not None and not (state.get("answer") or {}).get("off")


def answering(state: Mapping[str, Any]) -> bool:
    """Whether the service is there now and can read its record."""
    return takes_part(state) and state["heard_seconds"] <= HEARD_SECONDS and not (state.get("answer") or {}).get("problem")


def need(role_def: Mapping[str, Any], size: str | None, allowance: str, dollars_a_call: float | None) -> float:
    """The ticket's estimated need, with room for one more round: requests, or dollars."""
    calls = CALLS.get(size or "", CALLS["large"]) if role_kinds.has_kind(role_def, role_kinds.IMPLEMENTER) else REVIEW_CALLS
    calls *= MARGIN
    return round(calls * float(dollars_a_call or DOLLARS_A_CALL), 2) if allowance == CREDITS else float(calls)


def _open(state: Mapping[str, Any], role: str, ticket: str, allowance: str) -> dict[str, Any] | None:
    return next((one for one in state.get("asks") or [] if not one["ended"]
                 and (one["role"], one["ticket_id"], one["allowance"]) == (role, ticket, allowance)), None)


def _ask(conn: Any, state: dict[str, Any], role_def: Mapping[str, Any], role: str, ticket: str, allowance: str,
         *, started: bool = False) -> dict[str, Any]:
    """The open ask, made now if there is none."""
    found = _open(state, role, ticket, allowance)
    if found is None or started and not found["started"]:
        size = _value(conn.execute("SELECT size FROM ticket_board.ticket_sizes WHERE ticket_id = %s", (ticket,)).fetchone())
        conn.execute("SELECT ticket_board.ask_shared_allowance(%s, %s, %s, %s::numeric, %s)",
                     (allowance, ticket, role, need(role_def, size, allowance, state.get("dollars_a_call")), started))
        state.update(state_of(conn))
        found = _open(state, role, ticket, allowance)
    assert found is not None
    return found


def _end(conn: Any, ask: Mapping[str, Any], why: str) -> None:
    conn.execute("SELECT ticket_board.end_shared_allowance_ask(%s::uuid, %s)", (ask["id"], why))


# -- which role is on what ---------------------------------------------------------------------------------------


def _role_def(listener: Any, role: str) -> Mapping[str, Any] | None:
    workflow = getattr(listener, "workflow", None)
    roles = workflow.get("roles") if isinstance(workflow, Mapping) else None
    found = next((one for one in roles or [] if isinstance(one, Mapping) and one.get("name") == role and one.get("active")), None)
    return found if found is not None and found.get("ephemeral") is True else None


def _registrations(conn: Any) -> dict[str, dict[str, Any]]:
    from . import provider_fallback

    keys = ("role", "runtime", "pid", "start_time")
    rows = conn.execute("SELECT role, runtime, process_pid, process_start_time FROM ticket_board.role_runtime_assignments "
                        "WHERE process_pid IS NOT NULL AND process_start_time IS NOT NULL").fetchall()
    found = (dict(zip(keys, row.values() if isinstance(row, dict) else row)) for row in rows)
    return {provider_fallback._text(one["role"]): {**one, "runtime": provider_fallback._text(one["runtime"]),
                                                  "pid": int(one["pid"]), "start_time": int(one["start_time"])} for one in found}


def _record(listener: Any, role: str, registration: Mapping[str, Any]) -> dict[str, Any] | None:
    """What the role's own OpenRouter proxy keeps, when it is a Hermes role on a free model."""
    from . import quota_hold

    gate = getattr(listener.activity_gate, "__self__", None)
    target = (getattr(gate, "role_targets", None) or {}).get(role)
    return quota_hold._openrouter_record(gate, target, dict(registration)) if target else None


def _on(listener: Any, role_def: Mapping[str, Any], role: str, registration: Mapping[str, Any],
        active_fb: Mapping[str, Any] | None) -> str:
    """The shared allowance the role's pane uses now, or ''."""
    from . import provider_fallback

    if registration["runtime"] == openrouter_free.RUNTIME and _record(listener, role, registration) is not None:
        return FREE
    model = provider_fallback._live_model(dict(registration), dict(active_fb) if active_fb else None) or (
        str(role_def.get("model") or "") if registration["runtime"] == role_def.get("runtime") else "")
    billing = str(role_def.get("billing") or "") if active_fb is None else ""
    found = provider_fallback.provider_allowance(registration["runtime"], model, billing)
    return found if found in ALLOWANCES else ""


def _declared(role_def: Mapping[str, Any]) -> list[str]:
    """The shared allowances among a role's own fallbacks."""
    from . import provider_fallback

    entries = provider_fallback.parse_role_fallbacks(role_def)[2]
    found = (provider_fallback.provider_allowance(str(e.get("runtime") or ""), str(e.get("model") or ""), str(e.get("billing") or ""))
             for e in entries)
    return [one for one in dict.fromkeys(found) if one in ALLOWANCES]


def _own(role_def: Mapping[str, Any]) -> str:
    """The shared allowance of the role's own provider, or '': it goes back there after a fallback."""
    from . import provider_fallback

    found = provider_fallback.provider_allowance(str(role_def.get("runtime") or ""), str(role_def.get("model") or ""), str(role_def.get("billing") or ""))
    return found if found in ALLOWANCES else ""


def _has_fallbacks(role_def: Mapping[str, Any]) -> bool:
    from . import provider_fallback

    ranked, _left_out, entries = provider_fallback.parse_role_fallbacks(role_def)
    return bool(ranked or entries)


def _transition_queued(conn: Any, ticket: str, role: str) -> bool:
    return bool(_value(conn.execute(
        "SELECT EXISTS (SELECT 1 FROM ticket_board.ticket_notification_queue q "
        "WHERE q.ticket_id = %s AND q.target_role = %s AND q.kind = 'transition' AND q.dead_lettered_at IS NULL)",
        (ticket, role)).fetchone()))


def _handed_over(conn: Any, ticket: str, role: str) -> bool:
    """Whether `role` was already sent a hand-over for `ticket` in this assignment (including post-unblock updates).

    A notice sent while the ticket had an unresolved blocker (e.g. `set_blockers`'s owner update) hands nothing over.
    """
    return bool(_value(conn.execute("SELECT ticket_board.ticket_was_handed_over(%s, %s)", (ticket, role)).fetchone()))


def _not_started(conn: Any, ticket: str, role: str) -> bool:
    return bool(_value(conn.execute("SELECT ticket_board.role_session_clear_pending(%s::text, %s::text)", (ticket, role)).fetchone())) and not _handed_over(conn, ticket, role)


def _starting(conn: Any, state: Mapping[str, Any], role: str, ticket: str) -> str:
    """Another ticket of `role` that has its share, or is asking for it, and has not been handed over yet, or ''.

    One ticket starts at a time, so only one asks: a review queue would otherwise reserve a share for all of it (SYRD-1167).
    Not for longer than STUCK_SECONDS, so a hand-over that never comes keeps nobody waiting."""
    asks = [one for one in state.get("asks") or [] if one["role"] == role and not one["ended"]]
    asked = max((one["age"] for one in asks if one["ticket_id"] == ticket), default=-1.0)  # two never wait for each other
    return next((one["ticket_id"] for one in asks
                 if one["ticket_id"] != ticket and asked < one["age"] < STUCK_SECONDS and not one["over"] and not one["started"]
                 and one["answer"] != "refused" and _not_started(conn, one["ticket_id"], role)), "")


# -- before a ticket starts --------------------------------------------------------------------------------------


def hold_delivery(listener: Any, conn: Any, notification_id: int, attempts: int, kind: str, role: str, ticket: str,
                  phase: str) -> bool:
    """True while a new ticket's hand-over waits for its share, or for its role to move to its next choice.

    Any other notice of that ticket waits with it, since a nudge starts it just as well. Only the hand-over asks: a role
    also hears of tickets it does not work on."""
    if not ticket:
        return False
    role_def = _role_def(listener, role)
    state = state_of(conn) if role_def is not None else {}
    if role_def is None or not answering(state) or not _not_started(conn, ticket, role):
        return False
    from . import model_tries, open_ticket_hold, provider_fallback, role_tickets
    from .notification_session_clear import SESSION_CLEAR_KINDS

    hand_over = kind in SESSION_CLEAR_KINDS or (
        kind == "ticket_update"
        and ticket in role_tickets.queue(conn, role)
        and not _transition_queued(conn, ticket, role)
    )
    workflow = getattr(listener, "workflow", None)
    if isinstance(workflow, dict) and open_ticket_hold.open_ticket(conn, workflow, ticket, role):
        # Another ticket is open in this role's conversation: do not ask or run STUCK_SECONDS yet;
        # end any stale refused ask so this ticket gets a fresh answer when its turn comes.
        for ask in state.get("asks") or []:
            if not ask["ended"] and ask["role"] == role and ask["ticket_id"] == ticket and ask["answer"] == "refused":
                _end(conn, ask, "another ticket is open")
        if kind in SESSION_CLEAR_KINDS:
            return False  # open_ticket_hold.hold_delivery holds it right after this
        if hand_over:
            return _later(listener, conn, notification_id, attempts, role, ticket, phase, open_ticket_hold.SHARED_WAIT,
                          delay=open_ticket_hold.REQUEUE_SECONDS)
        return False
    if hand_over and (first := _starting(conn, state, role, ticket)):
        return _later(listener, conn, notification_id, attempts, role, ticket, phase, f"waits for {first}, which starts first")
    registration = _registrations(conn).get(role)
    active_fb = provider_fallback._active_fallback_map(conn).get(role)
    own = _on(listener, role_def, role, registration, active_fb) if registration else ""
    wanted = [own] if own else []
    others = [one for one in _declared(role_def) if one != own] if active_fb is None else []
    if others and model_tries.start_info(conn, ticket, role).get("enabled"):
        wanted += others  # a try may start it there, and then needs its share as well (SYRD-1102)
    asks = [one for allowance in wanted if (one := _ask(conn, state, role_def, role, ticket, allowance) if hand_over
                                            else _open(state, role, ticket, allowance)) is not None]
    waiting = [one for one in asks if not one["answer"]]
    if any(one["age"] < ANSWER_SECONDS for one in waiting):
        return _later(listener, conn, notification_id, attempts, role, ticket, phase, "waits for the host to reserve its share")
    mine = next((one for one in asks if one["allowance"] == own), None)
    if mine is None or not hand_over and mine["answer"] != "refused":
        return False
    if not mine["answer"]:  # it starts all the same, and is counted
        listener.logger.info("Shared allowance: no answer for %s (%s) in %.0f s; it starts", ticket, role, mine["age"])
        _ask(conn, state, role_def, role, ticket, own, started=True)
        return False
    if mine["answer"] == "granted":
        return False
    if _has_fallbacks(role_def) and mine["id"] not in _nowhere(listener) and mine["answered_age"] < STUCK_SECONDS:
        return _later(listener, conn, notification_id, attempts, role, ticket, phase, f"goes to {role}'s next choice: {mine['why']}")
    if not hand_over:
        return False
    listener.logger.info("Shared allowance: %s (%s) starts although refused (%s): it has nothing else to start on", ticket, role, mine["why"])
    _end(conn, mine, "")
    return False


def _later(listener: Any, conn: Any, notification_id: int, attempts: int, role: str, ticket: str, phase: str, why: str,
           *, delay: float = 2.0) -> bool:
    listener.logger.info("Holding notification %s for %s at %s: %s %s", notification_id, role, phase, ticket, why)
    listener.ledger.requeue(conn, notification_id, attempts, f"{HOLD_ERROR}: {why}", delay_seconds=delay)
    return True


def _nowhere(listener: Any) -> set[str]:
    """The refused asks for whose ticket the fallback pass found no other provider."""
    return listener.__dict__.setdefault("_shared_allowance_nowhere", set())


def no_other_choice(listener: Any, hold: Mapping[str, Any]) -> None:
    if hold.get("ask"):
        _nowhere(listener).add(str(hold["ask"]))


def refused_hold(listener: Any, conn: Any, role_def: Mapping[str, Any], role: str, registration: Mapping[str, Any],
                 active_fb: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """A hold standing in for a quota hold while a ticket that has not started was refused its share here."""
    from . import provider_fallback

    state = state_of(conn)
    refused = [one for one in state.get("asks") or [] if one["role"] == role and one["answer"] == "refused" and not one["ended"]]
    if not refused or not answering(state):
        return None
    own = _on(listener, role_def, role, registration, active_fb)
    tickets = provider_fallback._in_flight_tickets_for_role(conn, role)
    mine = next((one for one in refused if one["allowance"] == own and one["ticket_id"] in tickets), None)
    if mine is None or not all(_not_started(conn, t, role) for t in tickets):
        return None
    return {"id": active_fb["hold_id"] if active_fb else None, "limit": own, "outgrown": True, "reason": REASON, "ask": mine["id"],
            "deadline": active_fb["primary_hold_until"] if active_fb else None}


def refused(conn: Any, role: str, tickets: Sequence[str]) -> bool:
    """Whether one of these tickets was refused a share, and is not to be asked for again yet."""
    return any(one["role"] == role and one["ticket_id"] in tickets and one["answer"] == "refused" and not one["ended"]
               for one in state_of(conn).get("asks") or [])


def candidate(listener: Any, conn: Any, role_def: Mapping[str, Any], role: str, runtime: str, model: str, billing: str = "") -> bool | None:
    """Whether a role may move its tickets to this provider: None while the host has not answered yet."""
    from . import provider_fallback

    allowance = provider_fallback.provider_allowance(runtime, model, billing)
    if allowance not in ALLOWANCES:
        return True
    state = state_of(conn)
    if not answering(state):
        return True
    asks = [_ask(conn, state, role_def, role, ticket, allowance) for ticket in provider_fallback._in_flight_tickets_for_role(conn, role)]
    if any(one["answer"] == "refused" for one in asks):
        return False
    return None if any(not one["answer"] and one["age"] < ANSWER_SECONDS for one in asks) else True


def granted(conn: Any, role: str, ticket: str, runtime: str, model: str) -> bool:
    """Whether a tried model may start the ticket: only on a share it already has. Anything but a shared allowance may."""
    from . import provider_fallback

    allowance = provider_fallback.provider_allowance(runtime, model)
    state = state_of(conn) if allowance in ALLOWANCES else {}
    if not answering(state):
        return True
    found = _open(state, role, ticket, allowance)
    return found is not None and found["answer"] == "granted"


def ordered(conn: Any, entries: Sequence[Mapping[str, Any]]) -> list[tuple[int, Mapping[str, Any]]]:
    """A role's fallbacks with their declared places: free ones first, then the included credits, then plans. A project
    that takes no part keeps the order it declared."""
    from . import provider_fallback

    numbered = list(enumerate(entries, 1))
    rank = {FREE: 0, CREDITS: 1}

    def place(one: tuple[int, Mapping[str, Any]]) -> int:
        entry = one[1]
        return rank.get(provider_fallback.provider_allowance(
            str(entry.get("runtime") or ""), str(entry.get("model") or ""), str(entry.get("billing") or "")), 2)

    if all(place(one) == 2 for one in numbered) or not takes_part(state_of(conn)):
        return numbered
    return sorted(numbered, key=place)


# -- the listener's pass -----------------------------------------------------------------------------------------


def dollars(store: Path | None, since: float, cache: dict[str, Any]) -> tuple[float, float | None]:
    """What every `claude-sdk` turn of this project cost since then, whoever's it was, and when the last one ended."""
    total, last = 0.0, None
    try:
        files = sorted((store / complexity_evidence.COSTS_DIR).glob("*.jsonl")) if store is not None else []
    except OSError:
        files = []
    for path in files:
        try:
            info = path.stat()
            key = info.st_mtime_ns, info.st_size, since
            if (cache.get(path.name) or (None,))[0] != key:
                cost, at = 0.0, None
                for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                    try:
                        one = json.loads(line)
                        when, spent = float(one["at"]), float(one["cost_usd"])
                    except (ValueError, TypeError, KeyError):
                        continue
                    if when >= since and spent > 0:
                        cost, at = cost + spent, max(at or 0.0, when)
                cache[path.name] = key, cost, at
        except OSError:
            continue
        _key, cost, at = cache[path.name]
        total, last = total + cost, max((x for x in (last, at) if x is not None), default=None)
    return round(total, 6), last


def _reading(listener: Any, conn: Any, state: Mapping[str, Any], roles: Mapping[str, Mapping[str, Any]],
             registrations: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    uses = {name for one in roles.values() for name in (one["on"], _own(one["def"]), *_declared(one["def"])) if name}
    answered: dict[str, float] = {}
    found: dict[str, Any] = {"answered": answered, "proxies": 0}
    for role, registration in registrations.items():
        record = _record(listener, role, registration)
        if record is None:
            continue
        uses.add(FREE)
        found["proxies"] += 1
        counter, last = record.get("free_requests"), openrouter_free.answered(record)
        if isinstance(counter, dict) and counter.get("read_at", 0) > (found.get("counter") or {}).get("read_at", 0):
            found["counter"] = {key: counter.get(key) for key in ("limit", "remaining", "read_at")}
        if last is not None:
            answered[FREE] = max(answered.get(FREE, 0.0), last[1])
    since = ((state.get("answer") or {}).get("since") or {}).get(CREDITS)
    if since is not None:
        store = next((place for role in registrations if (place := complexity_evidence.project_store(conn, role)) is not None), None)
        spent, last = dollars(store, float(since), listener.__dict__.setdefault("_shared_allowance_costs", {}))
        found["spent"] = {"since": since, "dollars": spent}
        if spent:
            uses.add(CREDITS)
        if last is not None:
            answered[CREDITS] = last
    if any(registration["runtime"] in api_credits.API_CREDITS_RUNTIMES for registration in registrations.values()):
        uses.add(CREDITS)
    return {**found, "uses": sorted(uses)}


def _pace(listener: Any, state: Mapping[str, Any]) -> None:
    folder = getattr(getattr(getattr(listener.activity_gate, "__self__", None), "state_store", None), "state_dir", None)
    share = (state.get("answer") or {}).get("a_minute")
    if folder and isinstance(share, (int, float)) and not isinstance(share, bool) and share >= 1:
        openrouter_free.write_record(Path(folder) / openrouter_free.PACE_FILE, {"a_minute": int(share), "at": time.time()})


def _why_ended(listener: Any, conn: Any, ask: Mapping[str, Any], info: Mapping[str, Any] | None) -> str:
    """Why a share is needed no more, or ''."""
    if ask["over"]:
        return str(ask["over"])
    gone = listener.__dict__.setdefault("_shared_allowance_gone", {})
    if info is None or not info["live"]:
        return "its session is gone" if time.monotonic() - gone.setdefault(ask["id"], time.monotonic()) >= GONE_SECONDS else ""
    gone.pop(ask["id"], None)
    if ask["answer"] == "refused":
        return "to be asked again" if ask["answered_age"] >= REFUSED_SECONDS else ""
    if info["on"] == ask["allowance"]:
        return ""
    if (ask["answered_age"] if ask["answered_age"] is not None else ask["age"]) < MOVING_SECONDS or not ask["answer"]:
        return "" if ask["age"] < REFUSED_SECONDS else "never answered"
    return "" if ask["age"] < REFUSED_SECONDS and _not_started(conn, ask["ticket_id"], ask["role"]) else "moved to another provider"


def run(listener: Any, conn: Any) -> int:
    """One pass: end the shares nobody needs, count the tickets that run without one, and leave a reading for the host."""
    try:
        return _run(listener, conn)
    except Exception as exc:  # noqa: BLE001 - never in the way of the deliveries
        listener.logger.warning("Shared allowance pass failed: %s", exc)
        return 0


def _run(listener: Any, conn: Any) -> int:
    from . import provider_fallback

    state = state_of(conn)
    if not takes_part(state):
        return 0
    registrations, fallbacks = _registrations(conn), provider_fallback._active_fallback_map(conn)
    roles: dict[str, dict[str, Any]] = {}
    for role in [str(one.get("name") or "") for one in (listener.workflow or {}).get("roles") or [] if isinstance(one, Mapping)]:
        role_def, registration = _role_def(listener, role), registrations.get(role)
        if role_def is not None:
            roles[role] = {"def": role_def, "on": _on(listener, role_def, role, registration, fallbacks.get(role)) if registration else "",
                           "live": bool(registration) and peer_identity.session_is_live(
                               peer_identity.SessionIdentity(registration["pid"], registration["start_time"]))}
    prev_reading = state.get("reading") or {}
    problem = str((state.get("answer") or {}).get("problem") or "")
    was_in_problem = bool(prev_reading.get("in_problem"))
    spell_seq = int(prev_reading.get("spell_seq") or 0)
    in_problem = bool(problem)
    if in_problem and not was_in_problem:
        spell_seq += 1
    spell_changed = in_problem != was_in_problem
    now, changed = time.monotonic(), 0
    if spell_changed or now - listener.__dict__.get("_shared_allowance_read", float("-inf")) >= READ_SECONDS or (
            prev_reading.get("spent") or {}).get("since") != ((state.get("answer") or {}).get("since") or {}).get(CREDITS):
        listener.__dict__["_shared_allowance_read"] = now
        reading = {**_reading(listener, conn, state, roles, registrations), "in_problem": in_problem, "spell_seq": spell_seq}
        conn.execute("SELECT ticket_board.note_shared_allowance_reading(%s::jsonb)", (json.dumps(reading),))
        state["reading"] = reading
        if answering(state):
            _pace(listener, state)
    for ask in [one for one in state["asks"] if not one["ended"]]:
        if why := _why_ended(listener, conn, ask, roles.get(ask["role"])):
            _end(conn, ask, why)
            _nowhere(listener).discard(ask["id"])
            ask["ended"], changed = True, changed + 1
    if not answering(state):
        if (state.get("reading") or {}).get("uses"):
            _tell(listener, conn, state, roles)
        return changed
    for role, info in roles.items():
        if not info["on"] or not info["live"]:
            continue
        for ticket in provider_fallback._in_flight_tickets_for_role(conn, role):
            found = _open(state, role, ticket, info["on"])
            if (found is None or found["answer"] == "refused") and not _not_started(conn, ticket, role):
                if found is not None:
                    _end(conn, found, "")
                else:
                    _ask(conn, state, info["def"], role, ticket, info["on"], started=True)
                changed += 1
    return changed


def _tell(listener: Any, conn: Any, state: Mapping[str, Any], roles: Iterable[str]) -> None:
    """The Director hears once of each spell in which nothing can be reserved."""
    from . import provider_fallback

    problem = str((state.get("answer") or {}).get("problem") or "")
    spell_seq = int((state.get("reading") or {}).get("spell_seq") or 0)
    spell = f"problem:{spell_seq}:{problem}" if problem else f"silent:{int(state['heard_at'])}"
    told, tried = listener.__dict__.get("_shared_allowance_told", ("", float("-inf")))
    if told == spell or time.monotonic() - tried < TELL_AGAIN_SECONDS:
        return
    why = (f"the host's record cannot be used: {problem}" if problem else
           f"the host's service has not answered since {openrouter_free.utc(float(state['heard_at']))}")
    # With no ticket open there is nothing to hang a notice on: it is tried again. The board itself says each one once.
    said = provider_fallback._alert_director_failure(
        listener, conn, next(iter(roles), "director"), f"shared_allowance:{spell}"[:300],
        f"Shared allowances: {why}. Nothing is reserved meanwhile, so tickets start without asking, as they did before, and may "
        "run out of API credits or free requests halfway. Ask the User to run `sudo /opt/switchyard/current/scripts/"
        "switchyard-shared-allowances status` on the host.")
    listener.__dict__["_shared_allowance_told"] = (spell if said else told, time.monotonic())
