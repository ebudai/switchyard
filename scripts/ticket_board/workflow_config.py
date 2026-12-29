"""Validated, executable-code-free workflow documents and metadata helpers."""

from __future__ import annotations

import copy
import json
import re
from typing import Any

from .documentation_gate import audit_documentation_return, validate_documentation_gate
from .research_stage import validate_research_stage
from .plan_gate import validate_plan_gate
from .publisher_stage import validate_publisher
from .router_role import router_holds, validate_router
from .user_wait import validate_user_waits
from .board_stall import validate_declared as validate_board_stall; from .notice_limits import validate_declared as validate_notice_limits
from . import batch_detective, batch_testing
from .role_kinds import IMPLEMENTER, has_kind, validate_role_kinds
from .audit_return import advertise as advertise_audit_return
from .close_commit import validate_close_commit

SCHEMA = "switchyard.workflow.v1"
NAME = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
ROLE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
KINDS = {"system", "draft", "implementer", "reviewer", "support", "user", "router"}  # router: SYRD-599
PRIMITIVES = {"move", "approve", "return", "reopen"}
RUNTIMES = {"claude", "claude-sdk", "claude-glm", "codex", "agy", "hermes", "copilot"}
# The director is a structural role of this model, not a tenant-chosen name: a
# document without it is rejected below. Anything needing to find the director role
# derives it from here rather than repeating the literal.
DIRECTOR_ROLE = "director"
# Marker for the one-time director onboarding backfill. Once set, a director with
# no stored prompt means the operator cleared it, not that the tenant predates the
# feature -- which is what keeps `role-prompt clear director` durable.
DIRECTOR_ONBOARDING_MIGRATION = "director_onboarding"
# A role remit, not a document. Bounded so a stored prompt cannot grow the tenant
# configuration without limit, and so it stays small enough to prepend to a session.
ONBOARDING_PROMPT_MAX_CHARS = 16384
# Named operations a role may be granted. Unrelated to the document's own
# `reassign` field below, which maps a stage to the owner its tickets move to
# when a configuration change would orphan them; the capability here is the
# per-ticket director operation.
CAPABILITIES = {
    "create_ticket",
    "file_bug",
    "add_comment",
    "edit_fields",
    "await_role",
    "clear_awaiting_role",
    "set_blockers",
    "set_manually_controlled",
    "crop_attachment",
    "merge",
    "dismiss_notification",
    "reassign",
    # SYRD-93: the two halves of publication. An implementer asks; the control
    # role decides. Neither one is a credential, which is the point.
    "request_publication",
    "resolve_publication",
    # SYRD-83: the Director's generic edit. A capability like any other, so a
    # tenant that does not want it simply does not grant it, and the handler
    # decides from the document rather than from a name.
    "director_edit",
    # SYRD-133: taking the transition a stalled ticket's owner did not take,
    # bounded to the one declared step that owner could have taken.
    "recover_stalled_ticket",
    # The router role's one operation (SYRD-599), and the detective's (SYRD-1231).
    "router_assign", "test_batch",
}
# The control floor: what a declarative document may never take away from the
# director, and what it may never give. A tenant configures its own pipeline;
# it does not get to leave the project without a controller, and it does not get
# to make the controller a reviewer of its own work (SYRD-82).
#
# Each entry is here because it carries one of the authorities the ticket names,
# not because the current document happens to list it:
#   reassign                -> route/reassign: move work to another owner
#   set_manually_controlled -> hold; with `merge`, half of what identifies the
#                              control role, which is what the database derives
#                              force_move/override_move authority from (SYRD-78)
#   set_blockers            -> block
#   merge                   -> merge; the other half of that identity
#   edit_fields             -> hierarchy (a ticket's parent is set through it)
#   dismiss_notification    -> notification recovery
#   resolve_publication     -> publish or reject an implementer's ref: the only
#                              path to an outbound push, so a project without it
#                              has work that can be committed and never shipped
#                              (SYRD-93)
#   recover_stalled_ticket  -> take the transition a stalled ticket's owner did
#                              not take, to its next required gate and no
#                              further (SYRD-133)
#   director_edit           -> the generic edit: the one way to move a field the
#                              transition table has nothing to say about, which
#                              is what a Director reworking somebody else's
#                              ticket needs (SYRD-83)
# Queue, defer, cancel and reopen are transitions rather than capabilities, so
# they are held by the structural rules below instead: a director that cannot
# leave a stage has lost them whatever its capability list says.
DIRECTOR_CONTROL_CAPABILITIES = frozenset(
    {
        "reassign",
        "set_manually_controlled",
        "set_blockers",
        "merge",
        "edit_fields",
        "dismiss_notification",
        "director_edit",
        "resolve_publication",
        # SYRD-133: without it, an owner who reports completion and does not
        # transition leaves work nobody can move -- their own submission is
        # owner-scoped, and force_move/override_move are capabilities a document
        # may not grant at all. A control the document does not grant is not a
        # control, which is what SYRD-131 discovered at the worst moment.
        "recover_stalled_ticket",
    }
)
# The subset that identifies which role is the controller, for consumers that
# must find it without trusting the name. Kept here so it cannot drift from the
# floor: a discriminator naming a capability the floor does not guarantee would
# stop finding the director the moment a tenant dropped it.
DIRECTOR_IDENTIFYING_CAPABILITIES = frozenset(
    {"merge", "set_blockers", "set_manually_controlled"}
)
assert DIRECTOR_IDENTIFYING_CAPABILITIES <= DIRECTOR_CONTROL_CAPABILITIES

RESERVED_FLAGS = {
    "id",
    "ticket_number",
    "title",
    "body",
    "state",
    "assignee",
    "parent_id",
    "origin_project",
    "test_tier", "test_tier_reason",  # SYRD-836: the Director's test tier lives in workflow_flags
    "external_source_ref",
    "blocked_reason",
    "implementation",
    "audit_prompt",
    "regression",
    "manually_controlled",
    "parked",
    "commit_hash",
    "commit_exempt",
    "created_text",
    "updated_text",
    "created_at",
    "updated_at",
    "workflow_flags",
}
BUILTIN_FLAGS = {
    "needs_inspection": "gate",
    "needs_audit": "gate",
    "needs_user_signoff": "gate",
    "inspector_signoff": "signoff",
    "audit_signoff": "signoff",
    "user_signoff": "signoff",
}


#: Operations a legacy board admits only from the ticket's assignee (or the
#: director), whatever the workflow row's own `owner_scoped` says.
#:
#: Named here rather than inline because it is AUTHORITY, and it is authority
#: the legacy transition table does not record: those rows carry
#: `owner_scoped = false` for every one of these, and this check is what
#: actually narrows them. `legacy_workflow` reads this same constant when it
#: declares a legacy tenant's workflow, so the declared document cannot widen
#: what the legacy board allowed without this line changing too (SYRD-240).
LEGACY_ASSIGNEE_SCOPED_OPERATIONS = frozenset({
    "start_work",
    "submit_to_inspection",
    "submit_to_audit",
    "submit_to_audit_without_commit",
    "implementer_kick_back",
    "request_commit_exempt",
    "start_task",
    "complete_task",
})


def director_hold_stage_names(cfg: dict[str, Any]) -> set[str]:
    """Stages the Director alone holds work in to decide it: not a review, not terminal (SYRD-629).

    Handing work to the Director is not a verdict, so a review may move work there without its sign-off, and the
    review's record -- sign-offs, commit -- rides along. ticket_board.declared_director_hold is the same rule."""
    return {stage["name"] for stage in cfg["stages"]
            if not stage["terminal"] and stage["kind"] != "review" and stage["owners"] == [DIRECTOR_ROLE]}


def parking_stage_names(cfg: dict[str, Any]) -> set[str]:
    """Stages that hold work nobody is doing.

    Described by shape rather than by name, because the label is the tenant's:
    somewhere a ticket can wait that is not finished, that nobody owns, and that
    notifies nobody. That is what makes deferral different from cancelling --
    the work survives -- and different from routing, which always lands on an
    owner (SYRD-92).
    """
    # A pull policy's ready stage has the same shape but is not deferral: its
    # work is admitted and waiting to be claimed, so it must not be parked
    # (SYRD-539). declared_parking_stage makes the same exception.
    ready = (cfg.get("scheduling") or {}).get("ready_stage")
    return {
        stage["name"]
        for stage in cfg["stages"]
        if not stage["terminal"] and not stage["owners"] and stage["notify"]["kind"] == "none"
        and stage["name"] != ready
    }


#: What provisioning calls a role on its pane when the document does not say.
#:
#: A suffix by KIND, not a list of role names: the User asked for implementers
#: to read `<role> Developer`, and an implementer is something the document
#: declares. So an implementer invented next week inherits it without anyone
#: editing code, and a reviewer or a system role keeps its plain name.
PRESENTATION_LABEL_SUFFIX_BY_KIND = {"implementer": " Developer"}
#: And the exceptions provisioning ships, by name, because they ARE names: Ops
#: is an implementer whose pane the User wants to read `Ops`. A tenant that
#: disagrees says so in its own document, which wins over both of these.
PRESENTATION_LABEL_DEFAULTS = {"ops": "Ops"}


def role_display_label(role: dict[str, Any]) -> str:
    """One role's name as a person reads it, from the slug the project uses."""
    slug = str(role.get("name") or "").strip()
    return slug[:1].upper() + slug[1:] if slug else slug


def role_presentation_label(role: dict[str, Any]) -> str:
    """What this role's presentation pane is called (SYRD-141).

    Three answers in order, and only the first of them is the tenant's: an
    explicit `presentation_label` in the document, then what provisioning
    configures for a role of that name, then the suffix its kind carries. A
    role with none of those reads as its own name, which is what every role did
    before this existed.
    """
    explicit = str(role.get("presentation_label") or "").strip()
    if explicit:
        return explicit
    name = str(role.get("name") or "").strip().lower()
    if name in PRESENTATION_LABEL_DEFAULTS:
        return PRESENTATION_LABEL_DEFAULTS[name]
    display = role_display_label(role)
    if not display:
        return ""
    return display + PRESENTATION_LABEL_SUFFIX_BY_KIND.get(str(role.get("kind") or ""), "")


def ephemeral_roles(cfg: dict[str, Any]) -> set[str]:
    """Roles that start each ticket with a cleared CLI session (SYRD-135).

    Absent is false, and only `true` is true: a role is ephemeral because the
    document says so, never because a value happened to be truthy. Read from
    the document rather than from a role name, so the policy is the tenant's
    and applies to implementers, reviewers and future roles alike.
    """
    return {
        role["name"]
        for role in cfg.get("roles", [])
        if role.get("ephemeral") is True
    }


def pull_claimant_pool(cfg: dict[str, Any]) -> list[str]:
    """Who may claim ready work under a pull policy: the board's `pull_claimant_pool` (SYRD-573).

    Every active, ephemeral implementer that owns the implementation stage --
    read from the role declarations, not from the claim transition's actor
    list, which names whoever ran when pull was enabled and goes stale when a
    rotation stops some workers and starts others. Which of them may be given
    work now is the listener's to judge, from a running registered process.
    """
    if not isinstance(cfg.get("scheduling"), dict):
        return []
    owners = {owner for stage in cfg.get("stages", []) if stage.get("kind") == "implementation"
              for owner in stage.get("owners") or []}
    return sorted(role["name"] for role in cfg.get("roles", [])
                  if has_kind(role, IMPLEMENTER) and role.get("active") is True
                  and role.get("ephemeral") is True and role["name"] in owners)


def _is_claim(cfg: dict[str, Any], tr: dict[str, Any]) -> bool:
    """THE claim: the move from the ready stage into implementation taken only by implementers."""
    policy = cfg.get("scheduling")
    if not isinstance(policy, dict):
        return False
    roles = {role["name"]: role for role in cfg.get("roles", [])}
    implementation = next((stage["name"] for stage in cfg.get("stages", [])
                           if stage.get("kind") == "implementation"), None)
    return (tr["from"] == policy.get("ready_stage") and tr["to"] == implementation and tr["primitive"] == "move"
            and bool(tr["actors"]) and all(has_kind(roles.get(actor), IMPLEMENTER) for actor in tr["actors"]))


def transition_allows_actor(cfg: dict[str, Any], tr: dict[str, Any], actor: str) -> bool:
    """One of the transition's actors, or, for the claim, any declared claimant (`transition_allows_actor`)."""
    return actor in tr["actors"] or (_is_claim(cfg, tr) and actor in pull_claimant_pool(cfg))


#: The stage a role is serialised in when the document says nothing. Every
#: tenant's implementation stage is already one-ticket-at-a-time -- the board
#: reroutes a second ticket to its queue -- so a role that owns it was serial
#: before this field existed, and a document that declares nothing must keep
#: behaving exactly as it did (SYRD-37).
IMPLEMENTATION_STAGE = "in_progress"


def serial_roles(cfg: dict[str, Any]) -> dict[str, bool]:
    """Each role's declared serial policy, by name, for the roles that declare one.

    Absent means "unchanged": the caller applies the default for the stage it is
    asking about rather than this function inventing one. Only a real `true` or
    `false` appears here, so a tenant that turns serialisation OFF for a role
    that would otherwise have it is recorded as having said so.
    """
    return {
        role["name"]: bool(role["serial"])
        for role in cfg.get("roles", [])
        if isinstance(role, dict) and type(role.get("serial")) is bool
    }


def stage_owners(cfg: dict[str, Any], state: str) -> list[str]:
    """Who owns one stage, or nothing if the document does not name it."""
    stage = next((s for s in cfg.get("stages", []) if s.get("name") == state), None)
    return list(stage.get("owners") or []) if stage else []


def role_is_serial_in(cfg: dict[str, Any], role: str, state: str) -> bool:
    """Whether `role` is handed one ticket at a time while it owns `state`.

    Two conditions, and both are the document's: the role has to own the stage,
    because serialising a role against a stage somebody else owns would hold
    work for a queue it is not in; and the role has to be serial, which it is by
    declaration, or -- when it declares nothing -- in the implementation stage
    alone, which is where the board already enforced it.
    """
    if role not in stage_owners(cfg, state):
        return False
    declared = serial_roles(cfg).get(role)
    if declared is not None:
        return declared
    return state == IMPLEMENTATION_STAGE


#: SYRD-539: implementers pull admitted work; absent keeps Director dispatch.
SCHEDULING_MODES = ("pull",)
IDLE_ALERT_SECONDS_RANGE = (60, 86400)


def _validate_scheduling(cfg: dict[str, Any], stages: dict[str, Any], roles: dict[str, Any], need: Any) -> None:
    """The opt-in pull policy (SYRD-539): where admitted work waits, how it is
    claimed, and the review stage whose approval releases the author."""
    policy = cfg["scheduling"]
    need(isinstance(policy, dict) and set(policy) <= {"mode", "ready_stage", "release_after", "idle_alert_seconds", "cohorts"}
         and {"mode", "ready_stage", "release_after"} <= set(policy), "invalid scheduling policy")
    need(policy["mode"] in SCHEDULING_MODES, "invalid scheduling mode")
    # One authoritative reservation policy: pull releases at release_after,
    # lifecycle holds to the end; together they would contradict each other.
    need(cfg.get("reservation", "review") == "review", "scheduling cannot be combined with reservation lifecycle")
    ready = {"stage": policy["ready_stage"]}
    need(isinstance(ready["stage"], str) and ready["stage"] in stages,
         "scheduling ready stage must be a declared stage")
    ready_stage = stages[ready["stage"]]
    need(not ready_stage["terminal"] and ready_stage["kind"] not in {"implementation", "review"},
         "scheduling ready stage must be a non-terminal holding stage")
    # Admission is the Director's: nothing but a Director transition may put work there.
    need(all(tr["actors"] == [DIRECTOR_ROLE] for tr in cfg["transitions"] if tr["to"] == ready["stage"]),
         "only the director may admit work to the ready stage")
    # ...and nothing but the Director may take it back out for reconsideration.
    # (Also what keeps the stored-document validator, which reads the ready
    # stage's parking shape, satisfied that it has an ordinary way back.)
    need(any(tr["from"] == ready["stage"] and DIRECTOR_ROLE in tr["actors"] and not stages[tr["to"]]["terminal"]
             and stages[tr["to"]]["kind"] not in {"implementation", "review"}
             and (stages[tr["to"]]["owners"] or stages[tr["to"]]["notify"]["kind"] != "none")
             for tr in cfg["transitions"]),
         "the director must be able to withdraw admitted work from the ready stage")
    implementation = next(name for name, stage in stages.items() if stage["kind"] == "implementation")
    claims = [tr for tr in cfg["transitions"] if tr["from"] == ready["stage"] and tr["to"] == implementation
              and tr["primitive"] == "move" and tr["actors"]
              and all(has_kind(roles[actor], IMPLEMENTER) for actor in tr["actors"])]
    need(len(claims) == 1, "scheduling needs exactly one implementer move from the ready stage into implementation")
    # The claim is taken for a worker by the board itself, which has no reason
    # to give and no owner to match (admitted work is unassigned). A claim the
    # canonical action would refuse for either must not be declared, or the
    # automatic claim would take what the declared transition forbids.
    # A claimed ticket gets its own conversation: the claimant's session is
    # cleared on each new ticket, and that clear is what proves which
    # conversation a ticket was worked in (SYRD-540).
    need(all(roles[actor].get("ephemeral") is True for actor in claims[0]["actors"]),
         "every role that can claim must be ephemeral, so each claimed ticket starts its own conversation")
    need(not claims[0]["require_reason"] and not claims[0]["owner_scoped"], "the claim transition cannot require a reason or be owner-scoped: a pulled claim has neither")
    release = policy["release_after"]
    need(release in stages and stages[release]["kind"] == "review", "scheduling release_after must be a review stage")
    # Pinned rework waits where admitted work waits: a kickback diverted to a
    # busy author lands in the ready stage, claimable by that author alone.
    need((cfg.get("queue") or {}).get("stage") == ready["stage"], "scheduling needs the queue to be the ready stage")
    # Checked, never filled in: a revalidated document must not change (SYRD-276).
    seconds = policy.get("idle_alert_seconds", 900)
    need(isinstance(seconds, int) and not isinstance(seconds, bool)
         and IDLE_ALERT_SECONDS_RANGE[0] <= seconds <= IDLE_ALERT_SECONDS_RANGE[1],
         "scheduling idle_alert_seconds must be an integer from 60 to 86400")
    if "cohorts" in policy:
        from .scheduling_cohorts import validate_cohorts  # SYRD-628
        validate_cohorts(policy["cohorts"], need, runtimes=RUNTIMES)


def _review_hands_back(transitions: list[Any], stages: dict[str, Any], review: str, work: str) -> bool:
    """Whether a `return` from `review` to `work` gives work back to the stage it came from (SYRD-567).

    A return goes back without a verdict and past a blocker, so it may only go
    back: out of a review, to a stage that is not a review and that submits
    into this review with an ordinary forward move. A design review handing a
    spec back to its designer is one; a review "returning" work onward to a
    later stage is not, because nothing there submits into it, and neither is
    a terminal stage, whose only exit is a reopen.
    """
    return (
        stages[review]["kind"] == "review"
        and stages[work]["kind"] != "review"
        and any(
            isinstance(m, dict) and m.get("from") == work and m.get("to") == review
            and m.get("primitive") in ("move", "approve")
            for m in transitions
        )
    )


def validate(document: Any, *, project: str | None = None) -> dict[str, Any]:
    """Validate the complete desired graph. Never infer silence or actor authority."""
    cfg = copy.deepcopy(document)

    def need(condition: bool, message: str) -> None:
        if not condition:
            raise ValueError(message)

    need(
        isinstance(cfg, dict) and cfg.get("schema") == SCHEMA,
        f"workflow schema must be {SCHEMA}",
    )
    need(
        set(cfg)
        <= {
            "schema", "roles", "stages", "transitions", "flags",
            "reassign", "queue", "project", "remove_stages", "migrations", "reservation", "scheduling",
            "user_waits", "board_stall", "batch_testing", "notice_limits",  # SYRD-662, SYRD-724, SYRD-1221, SYRD-1274
            "research", "plan", "provider_ranking",  # SYRD-842, SYRD-843, SYRD-1039
        },
        "unknown workflow configuration field",
    )
    # SYRD-276: how long an implementer stays reserved by work it has touched.
    # Absent is "review" -- what every tenant has always had -- and is left
    # absent, so no stored document changes by being revalidated.
    if "reservation" in cfg:
        need(cfg["reservation"] in ("review", "lifecycle"), "invalid reservation policy")
    if project is not None:
        need(
            cfg.get("project", project) == project,
            "workflow belongs to another project",
        )
        cfg["project"] = project
    if cfg.get("project") is not None:
        need(
            isinstance(cfg["project"], str)
            and bool(re.fullmatch(r"[a-z0-9][a-z0-9_]{0,39}", cfg["project"])),
            "invalid workflow project",
        )
        project = cfg["project"]
    for key in ("roles", "stages", "transitions"):
        need(
            isinstance(cfg.get(key), list) and bool(cfg[key]),
            f"{key} must be a nonempty list",
        )
    migrations = cfg.get("migrations")
    if migrations is not None:
        # Durable one-time markers. They record that a backfill has already been
        # considered for this document, so a value an operator deliberately removed is
        # not treated as missing and refilled on the next write.
        need(
            isinstance(migrations, dict)
            and all(
                isinstance(k, str) and bool(NAME.fullmatch(k)) and isinstance(v, bool)
                for k, v in migrations.items()
            ),
            "migrations must map migration names to booleans",
        )
    flags = cfg.setdefault("flags", {})
    need(isinstance(flags, dict), "flags must be an object")
    for name, spec in flags.items():
        need(name not in RESERVED_FLAGS, "flag collides with protected ticket field")
        need(bool(NAME.fullmatch(name)) and isinstance(spec, dict), "invalid flag")
        need(
            set(spec) == {"kind", "default"}
            and spec["kind"] in {"gate", "signoff"}
            and type(spec["default"]) is bool,
            f"invalid flag policy: {name}",
        )
        need(
            name not in BUILTIN_FLAGS or BUILTIN_FLAGS[name] == spec["kind"],
            f"cannot change builtin flag kind: {name}",
        )
        need(
            spec["kind"] != "signoff" or spec["default"] is False,
            "signoffs cannot default to approved",
        )
    roles: dict[str, Any] = {}
    slots: set[int] = set()
    targets: set[str] = set()
    for role in cfg["roles"]:
        need(isinstance(role, dict), "role must be an object")
        need(
            set(role)
            <= {
                "name",
                "label",
                "kind",
                "active",
                "capabilities",
                "runtime",
                "target",
                "slot",
                "onboarding",
                "onboarding_prompt",
                "template_role",
                "ephemeral",
                "presentation_label",
                "serial",
                "additional_kinds",  # SYRD-678
                "routing_scope", "review_scope", "fallbacks", "fallback_level", "billing", "endpoint", "max_size",  # SYRD-678, SYRD-1020, SYRD-1025, SYRD-1032, SYRD-1039, SYRD-1090
            },
            "unknown role field",
        )
        name = role.get("name", "")
        need(
            isinstance(name, str) and bool(ROLE.fullmatch(name)) and name not in roles,
            f"invalid/duplicate role: {name}",
        )
        need(
            isinstance(role.get("label"), str) and bool(role["label"].strip()),
            f"role needs a label: {name}",
        )
        need(
            role.get("kind") in KINDS and type(role.get("active")) is bool,
            f"role needs kind and active: {name}",
        )
        caps = role.get("capabilities")
        need(
            isinstance(caps, list)
            and all(c in CAPABILITIES for c in caps)
            and len(set(caps)) == len(caps),
            f"invalid capabilities: {name}",
        )
        runtime, target = role.get("runtime"), role.get("target")
        need(
            (runtime is None and target is None)
            or (
                runtime in RUNTIMES
                and isinstance(target, str)
                and bool(re.fullmatch(r"[a-zA-Z0-9_-]+:[0-9]+\.[0-9]+", target))
            ),
            f"invalid runtime/target: {name}",
        )
        if target is not None and project is not None:
            target_session = target.split(":", 1)[0]
            need(
                target_session.startswith(f"{project}-"),
                f"runtime target must belong to selected project: {project}",
            )
        slot = role.get("slot")
        need(
            slot is None
            or (
                type(slot) is int
                and 0 <= slot < 6
                and role["active"]
                and target is not None
            ),
            f"invalid visible slot: {name}",
        )
        if slot is not None:
            need(slot not in slots, "visible slots must be unique")
            slots.add(slot)
        if target is not None and role["active"]:
            need(target not in targets, "active pane targets must be unique")
            targets.add(target)
        if role.get("onboarding") is not None:
            need(
                isinstance(role["onboarding"], str)
                and role["onboarding"].startswith("/")
                and "\n" not in role["onboarding"],
                "onboarding must be an absolute file path",
            )
        if role.get("onboarding_prompt") is not None:
            # Prompt text, not a path: multiline is the point, so newlines are allowed
            # here where `onboarding` forbids them. A cleared prompt is an absent key
            # rather than an empty string, so that "set" and "clear" cannot be confused
            # when reading the document back.
            prompt = role["onboarding_prompt"]
            need(
                isinstance(prompt, str) and bool(prompt.strip()),
                f"onboarding_prompt must be non-empty text: {name}",
            )
            need(
                len(prompt) <= ONBOARDING_PROMPT_MAX_CHARS,
                f"onboarding_prompt must be at most {ONBOARDING_PROMPT_MAX_CHARS} characters: {name}",
            )
            need("\x00" not in prompt, f"onboarding_prompt must not contain NUL: {name}")
        if "presentation_label" in role:
            # SYRD-141: what a person reads on this role's pane. Optional,
            # because the default below is right for most roles; a string when
            # present, because a terminal renders it.
            label = role["presentation_label"]
            need(
                isinstance(label, str) and bool(label.strip()) and "\n" not in label,
                f"presentation_label must be non-empty single-line text: {name}",
            )
        if "serial" in role:
            # SYRD-37: whether this role is handed one ticket at a time in the
            # stages it owns. A real boolean or nothing, for the same reason
            # `ephemeral` is: a quoted "false" would read as a value and behave
            # as its truthiness, and a role would quietly stop -- or start --
            # being serialised without anyone changing the policy they wrote.
            need(
                type(role["serial"]) is bool,
                f"serial must be a boolean: {name}",
            )
        if "ephemeral" in role:
            # SYRD-135: absent means false, and only a real boolean may say
            # otherwise. A string "false" or a 0 would read as a value and
            # behave as its truthiness, which is how a role quietly stops
            # being cleared -- or starts being cleared -- without anyone
            # changing the policy they think they wrote. Presence is what is
            # tested rather than non-None, so that an explicit null is rejected
            # here exactly as PostgreSQL rejects it, instead of the two
            # validators disagreeing about one spelling of "no value".
            need(
                type(role["ephemeral"]) is bool,
                f"ephemeral must be a boolean: {name}",
            )
        if role.get("template_role") is not None:
            need(
                isinstance(role["template_role"], str)
                and bool(ROLE.fullmatch(role["template_role"])),
                "invalid template role",
            )
        roles[name] = role
    need(
        all(name in roles for name in (DIRECTOR_ROLE, "user", "unassigned")),
        "director, user and unassigned identities are required",
    )
    need(
        all(
            r.get("template_role") is None or r["template_role"] in roles
            for r in roles.values()
        ),
        "unknown template role",
    )
    removed = cfg.setdefault("remove_stages", [])
    need(
        isinstance(removed, list)
        and all(isinstance(n, str) and NAME.fullmatch(n) for n in removed)
        and len(set(removed)) == len(removed),
        "invalid explicit stage removals",
    )
    need(roles[DIRECTOR_ROLE]["active"], "director must remain active")
    stripped = sorted(DIRECTOR_CONTROL_CAPABILITIES - set(roles[DIRECTOR_ROLE]["capabilities"]))
    need(
        not stripped,
        "director must keep its control capabilities: " + ", ".join(stripped),
    )
    stages: dict[str, Any] = {}
    for stage in cfg["stages"]:
        need(isinstance(stage, dict), "stage must be an object")
        need(
            set(stage)
            == {
                "name",
                "label",
                "owners",
                "kind",
                "gate",
                "skip_to",
                "signoff",
                "terminal",
                "notify",
            },
            "stage fields must be explicit",
        )
        name = stage["name"]
        need(
            isinstance(name, str) and bool(NAME.fullmatch(name)) and name not in stages,
            f"invalid/duplicate stage: {name}",
        )
        need(
            isinstance(stage["label"], str) and bool(stage["label"].strip()),
            "stage needs a label",
        )
        need(
            stage["kind"] in {"draft", "implementation", "review", "system"}
            and type(stage["terminal"]) is bool,
            "invalid stage kind/terminal policy",
        )
        owners = stage["owners"]
        need(
            isinstance(owners, list)
            and len(set(owners)) == len(owners)
            and all(r in roles and roles[r]["active"] for r in owners),
            f"invalid stage owners: {name}",
        )
        if stage["kind"] == "implementation":
            need(
                bool(owners) and all(has_kind(roles[r], IMPLEMENTER) for r in owners),  # SYRD-678
                "implementation owners must be implementers",
            )
        for field, kind in (("gate", "gate"), ("signoff", "signoff")):
            flag = stage[field]
            need(
                flag is None or (flag in flags and flags[flag]["kind"] == kind),
                f"unknown {field}: {name}",
            )
        need(
            (stage["gate"] is None) == (stage["skip_to"] is None),
            "gated stages must name a skip target",
        )
        notify = stage["notify"]
        need(
            isinstance(notify, dict) and set(notify) == {"kind", "role"},
            "notification policy must be explicit",
        )
        need(
            notify["kind"]
            in {"none", "assignee", "fixed_role", "stage_owner_fallback"},
            "invalid notification policy",
        )
        need(
            (
                (notify["role"] in roles and roles[notify["role"]]["active"])
                if notify["kind"] == "fixed_role"
                else notify["role"] is None
            ),
            "invalid fixed notification role",
        )
        destinations = (
            [notify["role"]]
            if notify["kind"] == "fixed_role"
            else (
                owners if notify["kind"] in {"assignee", "stage_owner_fallback"} else []
            )
        )
        need(
            all(roles[r].get("target") for r in destinations),
            "notifying owners require declared pane targets; choose explicit silence otherwise",
        )
        stages[name] = stage
    need(
        sum(s["kind"] == "implementation" for s in stages.values()) == 1,
        "exactly one implementation stage is supported",
    )
    outgoing: dict[str, set[str]] = {name: set() for name in stages}
    incoming: set[str] = set()
    seen: set[tuple[str, str, str]] = set()
    for tr in cfg["transitions"]:
        if isinstance(tr, dict):
            tr.setdefault("allow_no_code", False)
            # Absent means "this action is the actor's own decision", which is
            # every transition that existed before relaying did.
            tr.setdefault("relays_decision_of", None)
        need(
            isinstance(tr, dict)
            and set(tr)
            == {
                "allow_no_code",
                "from",
                "to",
                "action",
                "label",
                "primitive",
                "actors",
                "owner_scoped",
                "require_commit",
                "require_reason",
                "clear_signoffs",
                "relays_decision_of",
            },
            "transition fields must be explicit",
        )
        a, b = tr["from"], tr["to"]
        need(a in stages and b in stages and a != b, "invalid transition endpoints")
        need(
            isinstance(tr["action"], str) and bool(NAME.fullmatch(tr["action"])),
            "invalid action name",
        )
        key = (a, b, tr["action"])
        need(key not in seen, "duplicate transition")
        seen.add(key)
        need(
            tr["primitive"] in PRIMITIVES
            and isinstance(tr["label"], str)
            and bool(tr["label"].strip()),
            "invalid behavior primitive/label",
        )
        need(
            all(
                type(tr[k]) is bool
                for k in ("owner_scoped", "require_commit", "require_reason")
            ),
            "transition switches must be booleans",
        )
        need(
            isinstance(tr["actors"], list)
            and bool(tr["actors"])
            and all(r in roles and roles[r]["active"] for r in tr["actors"]),
            "invalid transition actors",
        )
        need(
            not stages[a]["terminal"] or tr["primitive"] == "reopen",
            "terminal exit must be an explicit reopen",
        )
        need(
            tr["primitive"] != "approve" or stages[a]["signoff"] is not None,
            "approval requires a source-stage signoff",
        )
        need(
            tr["primitive"] != "return" or stages[b]["kind"] == "implementation"
            or _review_hands_back(cfg["transitions"], stages, a, b) or audit_documentation_return(tr, stages),
            "return must target the implementation stage, or a stage that submits into the review it leaves",
        )
        need(
            isinstance(tr["clear_signoffs"], list)
            and all(
                f in flags and flags[f]["kind"] == "signoff"
                for f in tr["clear_signoffs"]
            ),
            "only signoffs may be cleared",
        )
        need(
            type(tr["allow_no_code"]) is bool
            and (
                not tr["allow_no_code"]
                or (
                    stages[a]["kind"] == "implementation"
                    and tr["require_reason"]
                    and not tr["require_commit"]
                )
            ),
            "no-code completion requires implementation origin and reason",
        )
        # A relay records somebody else's decision, which is a narrow and
        # easily-abused thing to let one role do for another.
        #
        # SYRD-214 admitted returns only, reasoning that a relayed approval is
        # a forged sign-off. SYRD-217 is the case that reasoning missed: the
        # User's acceptance is exactly as unreachable as their rejection, and
        # refusing to record it protected nobody -- it moved the same decision
        # into a narrated override, where the destination is whatever the
        # Director types and no gate is checked at all. The sign-off the board
        # was declining to forge simply went unrecorded on a shipped ticket.
        #
        # So the rule is no longer "never approve". It is "never anything the
        # relayed role could not have done itself, from here":
        #
        # * the relay must mirror a move that role can actually make out of
        #   this stage -- same primitive, same destination, same sign-off
        #   clearing -- so a relay is that role's own move with a different
        #   hand on it and a different record, and never a shortcut the role
        #   does not itself have;
        # * it must take a reason, because the record is what the other party
        #   said;
        # * the relayed role may not be an actor of it, since a role that can
        #   act does not need anyone to relay for it;
        # * it is not owner-scoped, because the relayer is not the owner;
        # * and an approval relayed for somebody must name the artefact it
        #   accepts, and must not be the move that ends the ticket -- a relay
        #   hands work on, it never finishes it.
        relayed = tr["relays_decision_of"]
        need(
            relayed is None or (isinstance(relayed, str) and relayed in roles),
            "a relayed decision must name a known role",
        )
        if relayed is not None:
            need(
                tr["primitive"] in ("return", "approve"),
                "a relayed decision may only return or approve work",
            )
            need(tr["require_reason"], "a relayed decision must carry its reason")
            need(
                relayed not in tr["actors"],
                "a role does not relay its own decision",
            )
            need(
                not tr["owner_scoped"],
                "a relay is performed by somebody other than the owner",
            )
            mirrored = [
                other
                for other in cfg["transitions"]
                if isinstance(other, dict)
                and other.get("from") == a
                and other.get("primitive") == tr["primitive"]
                and isinstance(other.get("actors"), list)
                and relayed in other["actors"]
            ]
            need(
                bool(mirrored),
                "a relay must mirror a move the relayed role can make from here",
            )
            need(
                all(
                    other["to"] == b
                    and sorted(other.get("clear_signoffs") or [])
                    == sorted(tr["clear_signoffs"])
                    for other in mirrored
                ),
                "a relay must land exactly where the relayed role's own move lands",
            )
            if tr["primitive"] == "approve":
                # The bound that keeps a relayed approval from eroding the
                # separation an approval exists to enforce: it is only for a
                # role with no pane of its own. Every role that can be driven
                # on this board has a target; the User is the one that does
                # not, which is the whole reason its verdict arrives in
                # conversation. A reviewer that can sign off for itself must,
                # and an installation that does give the User a surface keeps
                # direct sign-off, which is the right answer there.
                #
                # Approvals only, deliberately. Applied to returns as well it
                # would retroactively invalidate documents pgu952 legitimately
                # produced, and the migration written to clean those up would
                # fight pgu952 on every run, each undoing the other. Returning
                # work is not what this protects anyway (SYRD-217).
                need(
                    roles[relayed].get("target") is None,
                    "an approval is only relayed for a role with no pane of its own",
                )
                need(
                    tr["require_commit"],
                    "a relayed approval must name the commit it accepts",
                )
                need(
                    not stages[b]["terminal"],
                    "a relayed approval may not be the move that ends a ticket",
                )
        outgoing[a].add(b)
        incoming.add(b)
    for name, stage in stages.items():
        trail: set[str] = set()
        cursor = name
        while stages[cursor]["skip_to"] is not None:
            need(cursor not in trail, "gate skip cycle")
            trail.add(cursor)
            cursor = stages[cursor]["skip_to"]
            need(cursor in stages, "unknown gate skip target")
        if stage["terminal"]:
            continue
        need(bool(outgoing[name]), f"stage has no exit: {name}")
        need(
            name in incoming or stage["kind"] == "draft", f"stage has no entry: {name}"
        )
        reached, todo = set(), [name]
        while todo:
            node = todo.pop()
            if node not in reached:
                reached.add(node)
                todo.extend(outgoing[node] - reached)
        need(
            any(stages[n]["terminal"] for n in reached),
            f"stage cannot reach a terminal: {name}",
        )
    # What the capability list cannot express. Queue, defer, cancel and reopen
    # are transitions, and their names are the tenant's to choose, so the floor
    # is stated as the shape they have to leave behind rather than as a list of
    # actions to look for: a director that cannot leave a stage has lost control
    # of every ticket sitting in it, whatever the document calls the move
    # (SYRD-82).
    # Before the parking checks: they read the ready stage it names (SYRD-539).
    if "scheduling" in cfg:
        _validate_scheduling(cfg, stages, roles, need)
    director_exits: set[str] = set()
    director_reopens: set[str] = set()
    for tr in cfg["transitions"]:
        if DIRECTOR_ROLE not in tr["actors"]:
            continue
        director_exits.add(tr["from"])
        if tr["primitive"] == "reopen":
            director_reopens.add(tr["from"])
    stuck = sorted(
        name for name, stage in stages.items() if not stage["terminal"] and name not in director_exits
    )
    need(not stuck, "director must be able to move work out of every stage: " + ", ".join(stuck))
    # Being able to leave is not the same as being able to put something down.
    # This floor was satisfied by `cancel`, which is an exit from everywhere and
    # the wrong one: it ends the work rather than parking it, so a director with
    # nothing but cancel has to destroy a ticket to clear a queue. A tenant must
    # keep somewhere to defer to, and a way to get there and back (SYRD-92).
    parking = parking_stage_names(cfg)
    need(bool(parking), "workflow must keep a stage where deferred work can wait")
    parked_from: set[str] = set()
    parked_revivals: set[str] = set()
    for tr in cfg["transitions"]:
        if DIRECTOR_ROLE not in tr["actors"]:
            continue
        if tr["to"] in parking:
            parked_from.add(tr["from"])
        if tr["from"] in parking and tr["to"] not in parking and not stages[tr["to"]]["terminal"]:
            parked_revivals.add(tr["from"])
    # Every stage where work is live: not finished and not already parked. That
    # includes reviews. A defer is not a review decision -- it raises no
    # sign-off, clears none, and leaves every gate, comment and flag where it
    # was -- so a stage being a review is no reason to take the control away.
    # Whether anybody is mid-judgement is an operational question the director
    # answers before using it; the document must not answer it by silently
    # removing the control (SYRD-92).
    active = sorted(
        name for name, stage in stages.items() if not stage["terminal"] and name not in parking
    )
    unparkable = [name for name in active if name not in parked_from]
    need(
        not unparkable,
        "director must be able to defer work out of every active stage: " + ", ".join(unparkable),
    )
    stranded = sorted(name for name in parking if name not in parked_revivals)
    need(
        not stranded,
        "deferred work must have an ordinary way back: " + ", ".join(stranded),
    )
    sealed = sorted(
        name for name, stage in stages.items() if stage["terminal"] and name not in director_reopens
    )
    need(not sealed, "director must be able to reopen every terminal stage: " + ", ".join(sealed))
    # The other half of the floor, and the one that is a prohibition rather than
    # a guarantee. An `approve` transition is what writes its source stage's
    # sign-off flag, so listing the director among its actors is how a document
    # would hand the controller the power to approve the work it directs.
    #
    # SYRD-217 narrows it by exactly one case, and it is worth being explicit
    # that this is a weakening of SYRD-82's floor. A relayed approval writes
    # somebody else's sign-off, not the director's: the relay fence above has
    # already forced it to mirror a move that role can make from that stage, to
    # name the commit it accepts, to carry the reason it was given, and to be
    # relayable only for a role that has no way to act for itself. The director
    # still holds no approval of its own anywhere in the document.
    #
    # What this cannot do is make the director honest. A director who
    # misreports what the User said produces a false sign-off, and the board
    # cannot tell. It could not tell before either -- the same false acceptance
    # was reached by a narrated override, which named no commit, checked no
    # gate, and left no structured record at all. This trades an undetectable
    # bypass for an undetectable lie that is at least written down as a relay.
    approvals = sorted(
        tr["action"]
        for tr in cfg["transitions"]
        if tr["primitive"] == "approve"
        and DIRECTOR_ROLE in tr["actors"]
        and tr["relays_decision_of"] is None
    )
    need(
        not approvals,
        "director must not be granted sign-off authority: " + ", ".join(approvals),
    )
    queue = cfg.setdefault("queue", None)
    if queue is not None:
        need(
            isinstance(queue, dict) and set(queue) == {"stage", "assignee"},
            "invalid queue policy",
        )
        need(
            queue["stage"] in stages and queue["assignee"] in roles,
            "unknown queue destination",
        )
        need(
            queue["assignee"] == "unassigned" or roles[queue["assignee"]]["active"],
            "queue owner must be active",
        )
        stage = stages[queue["stage"]]
        need(
            not stage["terminal"]
            and stage["kind"] not in {"implementation", "review"}
            and stage["gate"] is None,
            "queue must be an ungated holding stage",
        )
        need(
            not stage["owners"] or queue["assignee"] in stage["owners"],
            "queue assignee must own holding stage",
        )
    assignments = cfg.setdefault("reassign", {})
    need(
        isinstance(assignments, dict)
        and all(
            s in stages
            and r in roles
            and (not stages[s]["owners"] or r in stages[s]["owners"])
            for s, r in assignments.items()
        ),
        "invalid deliberate stage reassignment",
    )
    validate_router(cfg, need); batch_detective.validate(cfg, need)  # SYRD-1231
    validate_documentation_gate(cfg, need)
    validate_publisher(cfg, need)  # SYRD-625
    validate_user_waits(cfg, need)  # SYRD-662
    validate_board_stall(cfg, need); batch_testing.validate_declared(cfg, need); validate_notice_limits(cfg, need)  # SYRD-724, SYRD-1221, SYRD-1274
    validate_role_kinds(cfg, need)  # SYRD-678
    validate_research_stage(cfg, need)  # SYRD-842
    validate_plan_gate(cfg, need)  # SYRD-843
    validate_close_commit(cfg, need)  # SYRD-864
    return cfg


def read_configuration(conn: Any) -> dict[str, Any] | None:
    # Older exported releases/fixtures remain usable until the foundation migration.
    row = conn.execute(
        "SELECT to_regclass('ticket_board.workflow_configuration') AS relation"
    ).fetchone()
    if not row or not (row.get("relation") if isinstance(row, dict) else row[0]):
        return None
    row = conn.execute(
        "SELECT document FROM ticket_board.workflow_configuration WHERE singleton"
    ).fetchone()
    if not row:
        return None
    value = row["document"] if isinstance(row, dict) else row[0]
    return json.loads(value) if isinstance(value, str) else value


def available_transitions(
    cfg: dict[str, Any], ticket: dict[str, Any], actor: str | None = None
) -> list[dict[str, Any]]:
    return [
        tr
        for tr in cfg["transitions"]
        if tr["from"] == ticket["state"]
        and (
            actor is None
            or (
                transition_allows_actor(cfg, tr, actor)
                and (not tr["owner_scoped"] or actor == ticket["assignee"])
            )
        )
    ]


def declared_review_return(cfg: dict[str, Any], source: str, destination: str) -> bool:
    """Whether moving `source` -> `destination` hands review work back (SYRD-536).

    The mirror of ticket_board.declared_review_return, and it must answer the
    same: the destination is where this stage already sends work back by its
    own `return` or `reopen`, it is not on the stage's declared forward path
    (its approvals' destinations and gate skips, transitively), and it is not
    terminal. Read from the declaration, never from a label or an action name.
    """
    stages = {s["name"]: s for s in cfg.get("stages", [])}
    if not destination or destination == source or bool((stages.get(destination) or {"terminal": True})["terminal"]):
        return False
    # Only out of a review: a stage that carries a sign-off (SYRD-536 Audit).
    if not (stages.get(source) or {}).get("signoff"):
        return False
    transitions = cfg.get("transitions", [])
    if not any(t["from"] == source and t["to"] == destination and t["primitive"] in ("return", "reopen") for t in transitions):
        return False

    def forward_from(names: set[str]) -> set[str]:
        nxt = {t["to"] for t in transitions if t["from"] in names and t["primitive"] == "approve"}
        nxt |= {stages[n]["skip_to"] for n in names if n in stages and stages[n].get("skip_to")}
        return nxt

    forward: set[str] = set()
    frontier = forward_from({source})
    while frontier - forward:
        forward |= frontier
        frontier = forward_from(frontier) - forward
    return destination not in forward


def _ticket_flag(cfg: dict[str, Any], ticket: dict[str, Any], flag: str) -> bool:
    """ticket_board.workflow_flag: the ticket's own field, its workflow_flags, the declared default."""
    if ticket.get(flag) is not None:
        return bool(ticket[flag])
    flags = ticket.get("workflow_flags") or {}
    if flags.get(flag) is not None:
        return bool(flags[flag])
    return bool((cfg.get("flags", {}).get(flag) or {}).get("default", False))


def advertised_transitions(cfg: dict[str, Any], ticket: dict[str, Any], actor: str | None = None) -> list[dict[str, Any]]:
    """The transitions a ticket can take now: `available_transitions` without the moves its
    stage's missing sign-off refuses (SYRD-536).

    A review stage's sign-off gates leaving it forward. A move the board would
    refuse for want of that sign-off is not an action anyone can take, and
    advertising it is how MEFP-233's Director was offered a route to audit the
    board then refused. The same rule as ticket_board.enforce_declared_ticket_update.
    Audit's kick-back also says where it returns this ticket, or why not (SYRD-673).
    """
    stages = {s["name"]: s for s in cfg.get("stages", [])}
    source = stages.get(ticket.get("state")) or {}
    signoff = source.get("signoff")
    if not signoff or _ticket_flag(cfg, ticket, signoff):
        return [advertise_audit_return(tr, ticket) for tr in available_transitions(cfg, ticket, actor)]
    # SYRD-629: the User may hand their review to the Director; no other review's work goes to a hold unsigned.
    handoff = director_hold_stage_names(cfg) if source.get("kind") == "review" and "user" in source.get("owners", []) else set()
    parking = set(parking_stage_names(cfg)) | handoff
    return [
        advertise_audit_return(tr, ticket) for tr in available_transitions(cfg, ticket, actor)
        if tr["primitive"] in ("approve", "return", "reopen")
        or tr["to"] in parking
        or declared_review_return(cfg, tr["from"], tr["to"])
    ]


def unassigned_stage_owner(cfg: dict[str, Any], state: str, assignee: str) -> str | None:
    """Who untriaged work in this stage belongs to, or None (SYRD-120).

    The mirror of ticket_board.unassigned_stage_owner, and it has to answer the
    same way: the board enqueues the handoff, the listener decides at delivery
    whether it is still the board's meaning, and the read client decides whose
    queue the ticket appears in. Two of the three disagreeing is how a notice
    gets delivered to somebody the board would not admit it belongs to.

    Only where the ordinary notification is silent, only for a live stage that
    announces at all, and only when exactly one role owns it -- choosing between
    several owners would be this function inventing the assignment whose absence
    is the entire subject.
    """
    if notification_role(cfg, state, assignee) is not None:
        return None
    stage = next((s for s in cfg["stages"] if s["name"] == state), None)
    if not stage or stage["terminal"]:
        return None
    if stage["notify"]["kind"] == "none":
        return None
    owners = stage["owners"]
    if len(owners) != 1:
        return None
    return owners[0]


def notification_role(cfg: dict[str, Any], state: str, assignee: str) -> str | None:
    stage = next((s for s in cfg["stages"] if s["name"] == state), None)
    if not stage:
        return None
    policy, owners = stage["notify"], stage["owners"]
    if policy["kind"] == "fixed_role":
        return policy["role"]
    if policy["kind"] in {"assignee", "stage_owner_fallback"}:
        if assignee in owners or router_holds(cfg, state, assignee):
            return assignee
        if policy["kind"] == "stage_owner_fallback" and owners:
            return owners[0]
    return None
