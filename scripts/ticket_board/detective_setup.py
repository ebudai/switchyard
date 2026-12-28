"""Turning the optional Detective on and off in a project's declared workflow (SYRD-1231).

`with_detective` adds the role `detective` of `batch_detective`: active, detached (`slot: null`) with a pane target so the board
can tell it about a batch, ephemeral, with a fallback provider for when its own is used up, and its own onboarding prompt.
Its launcher entry starts from `template_role`'s, but its model and effort are its own: a mid-size model on claude, and any
other runtime's own default, unless others are named. `without_detective` makes the role inactive; it stays declared, so what
it judged keeps a name. Nothing else in the document changes, and both results are validated like any document.
"""

from __future__ import annotations

import copy
from typing import Any

from scripts.ticket_board.batch_detective import CAPABILITY, KIND, ROLE, detective_role
from scripts.ticket_board.batch_testing import DECLARED_KEY
from scripts.ticket_board.workflow_config import RUNTIMES, validate

DETECTIVE_PROMPT = """You are the Detective. When a test batch of this project leaves failures over, the board hands them to you, all together. You decide what broke, and you file the tickets that repair it. Load the switchyard-detective skill now and follow it: it carries this remit into every fresh conversation.

For each failure decide what is at fault -- the product, a test, or the surroundings (the machine, the network, a leftover) -- and whether the blamed commit is the one that broke it. Then file one ticket for each cause, not one for each red suite, and record the batch's result. The board gives each ticket to the implementer whose commit broke it.

You change no code, move no ticket, and release nothing: the board refuses all of that. When undoing a commit is better than waiting for its repair, say so on the ticket you file; the Director decides.

Keep nothing for later in this conversation. It is cleared before the next batch, and what is worth knowing then belongs in the record: the note of a judgment, or the ticket. When the result is recorded, stop and wait."""

#: A mid-size model: it reads logs and commits and weighs them, which is less than building and more than routing.
DETECTIVE_DEFAULT_RUNTIME = "claude"
DETECTIVE_DEFAULT_MODEL = "claude-sonnet-5-6"
DETECTIVE_DEFAULT_EFFORT = "high"
#: The level its fallback's model is picked at: that of the default above.
DETECTIVE_FALLBACK_LEVEL = 2


def detective_defaults(runtime: str) -> tuple[str, str]:
    """The Detective's default (model, effort) on `runtime`; ("", "") -- the runtime's own -- on any but claude. Raises
    ValueError when the catalog does not offer the claude default."""
    from scripts.ticket_board import runtime_catalog

    if runtime != DETECTIVE_DEFAULT_RUNTIME:
        return "", ""
    models = {choice.value for choice in runtime_catalog.RECORDED_MODELS.get(runtime, ())}
    efforts = {choice.value for choice in runtime_catalog.RECORDED_EFFORT.get(runtime, ())}
    if DETECTIVE_DEFAULT_MODEL not in models or DETECTIVE_DEFAULT_EFFORT not in efforts:
        raise ValueError(f"detective: the default {DETECTIVE_DEFAULT_MODEL} at {DETECTIVE_DEFAULT_EFFORT} effort is not in "
                         f"{runtime}'s runtime catalog; fix DETECTIVE_DEFAULT_MODEL or the catalog")
    return DETECTIVE_DEFAULT_MODEL, DETECTIVE_DEFAULT_EFFORT


def detective_launcher_settings(runtime: str, *, model: str = "", effort: str = "") -> dict[str, str]:
    """The model and effort of the Detective's launcher entry: those named, else `detective_defaults(runtime)`. Empty means none
    is recorded, so the runtime's own default applies; never the template role's."""
    from scripts.ticket_board import runtime_catalog

    default_model, default_effort = detective_defaults(runtime)
    chosen = model.strip() or default_model
    refusal = runtime_catalog.retired_model_refusal(runtime, chosen) if chosen else None
    if refusal:
        raise ValueError(refusal)
    return {"model": chosen, "effort": effort.strip() or default_effort}


def with_detective(document: dict[str, Any], *, runtime: str, template_role: str | None = None) -> dict[str, Any]:
    """`document` with an active Detective, validated. Raises ValueError when it cannot be added."""
    cfg = validate(copy.deepcopy(document))
    project = str(cfg.get("project") or "").strip()
    if runtime not in RUNTIMES:
        raise ValueError(f"detective: runtime must be one of {', '.join(sorted(RUNTIMES))}, not {runtime!r}")
    if not project:
        raise ValueError("detective: this workflow names no project, so the Detective's pane target cannot be named")
    if DECLARED_KEY not in cfg:
        raise ValueError("detective: this project does not test in batches, so there would be nothing to judge; turn that on "
                         "first (`ticket-board-write batch-testing on`); nothing was changed")
    existing = detective_role(cfg)
    if existing is not None and existing["active"]:
        raise ValueError("detective: this workflow already has an active detective; nothing was changed")
    if existing is None and any(role["name"] == ROLE for role in cfg["roles"]):
        raise ValueError("detective: this workflow already has a role named detective that is not this one; nothing was changed")
    roles = {role["name"]: role for role in cfg["roles"]}
    template = template_role or next(iter(next((s["owners"] for s in cfg["stages"] if s["kind"] == "implementation"), [])), "director")
    if template not in roles or template == ROLE:
        raise ValueError(f"detective: template role {template!r} is not a role of this workflow")
    detective = {
        "name": ROLE, "label": "Detective", "kind": KIND, "active": True, "capabilities": [CAPABILITY], "runtime": runtime,
        "target": f"{project}-{ROLE}:0.0", "slot": None, "serial": False, "ephemeral": True, "fallbacks": "ranked",
        "fallback_level": DETECTIVE_FALLBACK_LEVEL, "template_role": template, "onboarding_prompt": DETECTIVE_PROMPT,
        "presentation_label": "Detective",
    }
    cfg["roles"] = [role for role in cfg["roles"] if role["name"] != ROLE] + [detective]
    return validate(cfg)


def without_detective(document: dict[str, Any]) -> dict[str, Any]:
    """`document` with the Detective inactive, validated."""
    cfg = validate(copy.deepcopy(document))
    existing = detective_role(cfg)
    if existing is None or not existing["active"]:
        raise ValueError("detective: this workflow has no active detective; nothing was changed")
    existing["active"] = False
    existing.pop("slot", None)
    return validate(cfg)
