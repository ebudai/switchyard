"""Turning the optional Router role on and off in a tenant's declared document (SYRD-599).

`with_router` adds, to the tenant's own document:

* the `router` role, of kind `router`: active, holding `router_assign` and
  nothing else, owning no stage, detached (`slot: null`) with a pane target so
  the board can tell it about work, and Router's own onboarding prompt. Its
  provider, model and effort are the launcher's, like any role's, under the
  same project account, so no credential moves between owners. Its launcher
  entry starts from `template_role`'s, but its model and effort are Router's
  own (SYRD-779): on claude, `ROUTER_DEFAULT_MODEL` at `ROUTER_DEFAULT_EFFORT`
  unless the operator names others (`router_defaults`); on any other runtime,
  that runtime's own default;
* `router_return`, its one move: Implementation to `analysis`, owner-scoped,
  with a reason, nothing else changed;
* `implementer_kick_back`, unless the document already declares it: every
  Implementation owner's way to hand a misrouted ticket back to the Director's
  triage, with a reason. It goes to the Director, never back through Router,
  and the implementer chooses nothing about where it goes next.

`without_router` deactivates the role and removes `router_return`; the role
stays declared so its recorded decisions keep a name, and
`implementer_kick_back` stays, being an ordinary implementer move. The board
refuses either while Router still holds tickets (it would orphan them).

Both results are validated like any document -- by workflow_config and, on
apply, by the board -- so nothing reaches the board that `apply` would refuse.
"""

from __future__ import annotations

import copy
from typing import Any

from scripts.ticket_board.router_role import (
    ASSIGN, KICK_BACK, RETURN, ROUTER_KIND, ROUTER_ROLE, TRIAGE_STAGE, implementation_stage, router_role)
from scripts.ticket_board.workflow_config import DIRECTOR_ROLE, RUNTIMES, validate

#: Router's remit, stored as its onboarding prompt. It names the two operations
#: and nothing else: every other judgement stays the Director's, and the User
#: decided Router is not even to suggest one, so the prompt does not mention them
#: (SYRD-599). It points Router at the `switchyard-router` skill, which carries the
#: same remit through a fresh conversation per ticket and reads this prompt back
#: from the declared workflow each time; the Director adds the project's
#: ownership map here (SYRD-770).
ROUTER_PROMPT = """You are Router. Your only job is to choose which implementer owns a ticket placed in Implementation for you -- new tickets reach you straight from their creation, reports other projects file here included -- or to hand it back to the Director when that choice is not yours to make. Load the switchyard-router skill now and follow it: it carries this remit into every fresh conversation, and it reads this prompt from the board's declared workflow at each ticket, so what your Director adds here about what each implementer owns reaches the next ticket.

When the board tells you a ticket is assigned to you, read it once:

    ticket-board-read ticket <ID> --json

Its `routing` field gives the `revision` you are classifying and the `assignable` owners. Choose from those using the ticket's content, origin, the components and paths it names, and what each owner is known to own. An owner listed under `scopes` with `eligible: false` cannot take this ticket, and `assignable` already leaves it out. One under `size_limits` takes tickets only up to its `max_size`; with `needs_size: true` it can be chosen once you give a size that fits. Then make exactly one write:

    ticket-board-write router-assign <ID> --assignee <owner> --revision <revision> [--complexity 1|2|3 --complexity-reason-file PATH] [--size small|medium|large --size-reason-file PATH]
    ticket-board-write router-return <ID> --reason-file PATH --revision <revision>

When assigning, also rate `complexity` (1, 2, or 3) based on how much reasoning the ticket needs -- NOT how many files it touches -- with a required one-line reason about the ticket (`--complexity-reason-file PATH`; a bare number without a reason is refused):
- `1`: straightforward or mechanical work (e.g., a 40-file mechanical rename, a one-option CLI wiring, a typo or copy fix, adding a straightforward test for an existing helper).
- `2`: moderate design or cross-module work (e.g., wiring a new API field through schema, backend, CLI, and UI with clear specs, or fixing a localized bug across two cooperating modules).
- `3`: hard or subtle reasoning (e.g., a 5-line locking/concurrency race, RBAC/security boundary enforcement, protocol/state-machine invariant design, or debugging an obscure interaction with high regression risk).
- Undefined tickets: if the ticket does not say enough to judge reasoning demand, omit `--complexity` and pass `--complexity-reason-file PATH` explaining why it is left unrated (never guess; unrated tickets run on the implementer's configured model). `router-return` sets no complexity.
- Similar past cases (SYRD-1037): the board may attach up to 5 similar past complexity cases in your hand-off and in `routing.similar_cases`, chosen by text similarity (never by recency) with surprises first. Each line gives the level the ticket actually needed (ground truth, never an earlier guess), the direction of any miss, and Audit's one-line reason (or a low-token estimate). Use them to calibrate your rating alongside the ticket itself; you still read one ticket, have no search tool, and make one write.

In the same write, estimate `size`: how many model calls the ticket needs, over every round of its work, with a one-line reason about the ticket (`--size-reason-file PATH`). It is judged separately from complexity: a one-line locking race can be complexity 3 and small, a mechanical change to forty files complexity 1 and large.
- `small`: up to 50 calls (e.g., one defect with its test, one option, a wording change).
- `medium`: 51 to 120 calls (e.g., one behaviour across two or three modules with their tests and docs).
- `large`: more than 120 calls (e.g., a database migration with its commands and page, or work proved in a VM or against several providers).
- If the ticket does not say enough, omit `--size` and say why in `--size-reason-file PATH`; never guess. Omit it too when `routing.size_fixed` is true: the Director or the User gave the size. The similar past cases show the size each was given and what it took.

Return it to the Director when you are not confident, the ownership signals conflict, the work spans projects, a role it asks for is missing or inactive, its first deliverable is not implementation (a spec, a decision, an investigation), or it is another project's report that is outside this project's scope or that the Director must admit first. A justified return costs far less than a wrong assignment.

Then stop and wait for the next notification. Do not re-read tickets, poll the board, or watch panes. Choosing an owner is your whole job: use no other board operation, and leave everything else about the ticket to the Director. If a write is refused, read the refusal: a stale revision means read the ticket once more; anything else means return the ticket to the Director with that refusal as the reason."""


#: Router's default model and effort on claude: the User's decision of 2026-11-15, "default router model should
#: be haiku 5.5 high, not opus 5" (SYRD-779). One place, so a later model is a one-line change; `router_defaults`
#: checks it against the runtime catalog, so a model the catalog does not know fails loudly.
ROUTER_DEFAULT_RUNTIME = "claude"
ROUTER_DEFAULT_MODEL = "claude-haiku-5-5"
ROUTER_DEFAULT_EFFORT = "high"


def router_defaults(runtime: str) -> tuple[str, str]:
    """Router's default (model, effort) on `runtime`: Haiku 5.5 at high on claude, and ("", "") -- the runtime's
    own default -- on any other. Raises ValueError when the catalog does not offer the claude default."""
    from scripts.ticket_board import runtime_catalog

    if runtime != ROUTER_DEFAULT_RUNTIME:
        return "", ""
    models = {choice.value for choice in runtime_catalog.RECORDED_MODELS.get(runtime, ())}
    efforts = {choice.value for choice in runtime_catalog.RECORDED_EFFORT.get(runtime, ())}
    if ROUTER_DEFAULT_MODEL not in models or ROUTER_DEFAULT_EFFORT not in efforts:
        raise ValueError(f"router: the default {ROUTER_DEFAULT_MODEL} at {ROUTER_DEFAULT_EFFORT} effort is not in "
                         f"{runtime}'s runtime catalog ({', '.join(sorted(models))}; "
                         f"{', '.join(sorted(efforts))}); fix ROUTER_DEFAULT_MODEL or the catalog")
    return ROUTER_DEFAULT_MODEL, ROUTER_DEFAULT_EFFORT


def router_launcher_settings(runtime: str, *, model: str = "", effort: str = "") -> dict[str, str]:
    """The model and effort Router's launcher entry carries: those named, else `router_defaults(runtime)`. An
    empty value means none is recorded, so the runtime's own default applies. Never the template role's."""
    from scripts.ticket_board import runtime_catalog

    default_model, default_effort = router_defaults(runtime)
    chosen_model = model.strip() or default_model
    if chosen_model:
        refusal = runtime_catalog.retired_model_refusal(runtime, chosen_model)
        if refusal:
            raise ValueError(refusal)
    return {"model": chosen_model, "effort": effort.strip() or default_effort}


def _transition(source: str, destination: str, action: str, label: str, actors: list[str]) -> dict[str, Any]:
    return {
        "from": source, "to": destination, "action": action, "label": label, "actors": actors,
        "primitive": "move", "owner_scoped": True, "require_commit": False, "require_reason": True,
        "clear_signoffs": [], "allow_no_code": False, "relays_decision_of": None,
    }


def with_router(document: dict[str, Any], *, runtime: str, template_role: str | None = None) -> dict[str, Any]:
    """`document` with an active Router, validated. Raises ValueError when it cannot be added safely."""
    cfg = validate(copy.deepcopy(document))
    project = str(cfg.get("project") or "").strip()
    if runtime not in RUNTIMES:
        raise ValueError(f"router: runtime must be one of {', '.join(sorted(RUNTIMES))}, not {runtime!r}")
    if not project:
        raise ValueError("router: this workflow names no project, so Router's pane target cannot be named")
    existing = router_role(cfg)
    if existing is not None and existing["active"]:
        raise ValueError("router: this workflow already has an active router; nothing was changed")
    if any(r["name"] == ROUTER_ROLE and r["kind"] != ROUTER_KIND for r in cfg["roles"]):
        raise ValueError("router: this workflow already has a role named router that is not a router; nothing was changed")
    impl = implementation_stage(cfg)
    stages = {s["name"]: s for s in cfg["stages"]}
    triage = stages.get(TRIAGE_STAGE)
    if impl is None or triage is None or triage["owners"] != [DIRECTOR_ROLE]:
        raise ValueError(f"router: Router hands work back to {TRIAGE_STAGE}, which this workflow must declare "
                         f"as the {DIRECTOR_ROLE}'s alone; nothing was changed")
    roles = {r["name"]: r for r in cfg["roles"]}
    template = template_role or impl["owners"][0]
    if template not in roles or template == ROUTER_ROLE:
        raise ValueError(f"router: template role {template!r} is not a role of this workflow")
    router = {
        "name": ROUTER_ROLE, "label": "Router", "kind": ROUTER_KIND, "active": True, "capabilities": [ASSIGN],
        "runtime": runtime, "target": f"{project}-{ROUTER_ROLE}:0.0", "slot": None, "serial": False,
        "template_role": template, "onboarding_prompt": ROUTER_PROMPT, "presentation_label": "Router",
    }
    if existing is not None:  # a router turned off earlier: turn the same role back on
        cfg["roles"] = [router if r["name"] == ROUTER_ROLE else r for r in cfg["roles"]]
    else:
        cfg["roles"].append(router)
    if any(t["action"] == RETURN for t in cfg["transitions"]):
        raise ValueError("router: this workflow already declares router_return; nothing was changed")
    cfg["transitions"].append(_transition(impl["name"], TRIAGE_STAGE, RETURN, "Return to triage", [ROUTER_ROLE]))
    kick = [t for t in cfg["transitions"] if t["action"] == KICK_BACK]
    if not kick:
        cfg["transitions"].append(_transition(impl["name"], TRIAGE_STAGE, KICK_BACK, "Not mine: back to triage",
                                              list(impl["owners"])))
    elif not any(t["from"] == impl["name"] and t["to"] == TRIAGE_STAGE and t["owner_scoped"] and t["require_reason"]
                 and sorted(t["actors"]) == sorted(impl["owners"]) for t in kick):
        raise ValueError(f"router: this workflow's {KICK_BACK} does not let every Implementation owner hand work "
                         f"back to {TRIAGE_STAGE} with a reason; fix it by hand, then enable Router")
    return validate(cfg)


def without_router(document: dict[str, Any]) -> dict[str, Any]:
    """`document` with Router inactive and its move removed, validated."""
    cfg = validate(copy.deepcopy(document))
    existing = router_role(cfg)
    if existing is None or not existing["active"]:
        raise ValueError("router: this workflow has no active router; nothing was changed")
    existing["active"] = False
    existing.pop("slot", None)
    cfg["transitions"] = [t for t in cfg["transitions"] if t["action"] != RETURN]
    return validate(cfg)
