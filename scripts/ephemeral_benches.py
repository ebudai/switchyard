"""Ephemeral benches: a project's implementers and auditors as two pools of N interchangeable workers (SYRD-915).

The User, 2026-11-28: a tenant can be "default ephemeral", with a concurrency N (default 1) that is the number of
ephemeral implementers **and** ephemeral auditors it runs, and a Director can switch to it or resize it mid-project.
The implementers are one general bench: no main/app/ops split, and any free worker takes the next ticket.

Nothing here is a new mechanism. It composes the tenant's own workflow document from pieces that already exist:
- two worker pools (SYRD-37), `impl-1..N` (kind implementer) and `auditor-1..N` (kind reviewer), each copied from
  the role it replaces, owning that role's stages and acting on its transitions, ephemeral (a cleared session per
  ticket, SYRD-135) and on demand (no pane until somebody watches);
- pull scheduling (SYRD-539): a `ready` stage the Director admits work to, and one `claim` out of it that any idle
  implementer of the bench takes. No Router or Director picks a worker, and admitted work waits in `ready` while every
  worker is busy. Demand start (SYRD-688) brings stopped workers up for it;
- review balancing (SYRD-745): the auditors all own the review stage, which offers its oldest waiting review to an
  idle one.

The persistent implementers and auditor the benches replace are deactivated, never deleted: their names stay in the
document, so their tickets, comments and traces keep resolving. What each of them owned (stages, transitions, slot)
is returned as a snapshot, which the caller keeps in the launcher config, so switching back restores exactly that.

Pure functions over a document: the command (`ephemeral_command.py`) reads the live board, checks held work, and
writes the result through the ordinary workflow path (journal, rollback).
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from scripts import worker_pool
from scripts.worker_pool import DocumentChange, WorkerIdentity
from scripts.worker_pool_command import WorkerPool
from scripts.ticket_board.research_stage import RESEARCH_STAGE, REVIEW_STAGE as RESEARCH_REVIEW_STAGE

IMPLEMENTER_BENCH = "impl"
#: Not `audit`: a persistent role named `audit-2` exists on a tenant, and `<pool>-<N>` would count it as a member.
AUDITOR_BENCH = "auditor"
IMPLEMENTER, REVIEWER = "implementer", "reviewer"
DEFAULT_CONCURRENCY = 1
MAX_CONCURRENCY = 64  # the pools' own bound (WORKER_POOL_MAX_SIZE)
READY_STAGE = "ready"
DEFAULT_REVIEW_STAGE = "audit"
#: Each bench's remit, declared once for every worker in it (SYRD-36): a worker starts with no long memory, and the
#: board refuses to start one with no instructions. A template role's own prompt, where it has one, is used instead.
BENCH_PROMPTS = {
    "implementer": (
        "You are one of this project's ephemeral implementers: a bench of interchangeable workers, every ticket in a "
        "fresh session. Load the switchyard-board skill now and follow it. When the board hands you a ticket, read "
        "the whole ticket and every comment, implement it in your own worktree, run the suites it touches using the "
        "project's own picker where it has one (in Switchyard's checkout, `tests/sweep.py --affected --against HEAD^`, "
        "which leaves what only opens a changed file to the next batch) "
        "and choosing by hand only without one (not the whole project's, which is tested on main once per batch of "
        "tickets), record what you did on the ticket, and take its submit transition yourself. You hold one ticket at "
        "a time; then stop and wait for the next one."),
    "reviewer": (
        "You are one of this project's ephemeral auditors: a bench of interchangeable reviewers, every ticket in a "
        "fresh session. Load the switchyard-board skill now and follow it. When the board hands you a ticket to audit, "
        "read the whole ticket and every comment, verify the candidate yourself rather than trusting the packet, with "
        "focused checks rather than the whole suite, and the release smoke when served code changed. Install it in a "
        "VM only for a change to installation, upgrades, provisioning or a database migration, or for a risk you name. "
        "Then make one decision: sign off with what you verified, or kick it "
        "back with concrete findings. Never review a ticket you implemented. Then stop and wait for the next one."),
}
#: The transitions the pull policy adds, by (from, to, action): what `disable` takes back out.
PULL_ACTIONS = ("admit", "claim", "defer", "withdraw", "director_start")


def bench_record(config_path) -> dict[str, Any] | None:
    """The launcher config's `ephemeral` record, or None when the project does not run ephemeral benches: the one
    sign other commands read, so a pool of its own that happens to be named `impl` is never taken for a bench."""
    import json

    try:
        record = json.loads(Path(config_path).read_text(encoding="utf-8")).get("ephemeral")
    except (OSError, ValueError, AttributeError):
        return None
    return record if isinstance(record, dict) else None


def resize_hint(project: str) -> list[str]:
    """What to run instead, on a bench project, of anything that would change its pools by hand."""
    import shlex

    quoted = shlex.quote(project)
    return [f"  switchyard ephemeral {quoted} set-concurrency <N>",
            f"  switchyard ephemeral {quoted} set-concurrency <N> --apply"]


#: The role each bench is copied from, by name, when it is among the roles the bench replaces; otherwise the first
#: listed. By name, because the order of a stage's owners is the order its roles were chosen in (`--audit-role` is
#: repeatable), and copying whichever reviewer happened to come first gave every auditor that role's runtime, model
#: and prompt instead of the auditor the User configured (Audit, SYRD-915 round 2).
TEMPLATE_NAMES = {"implementer": "main", "reviewer": "audit"}


def template_name(kind: str, replaced: list[str]) -> str:
    preferred = TEMPLATE_NAMES[kind]
    return preferred if preferred in replaced else replaced[0]


class BenchRefusal(ValueError):
    """Why the benches cannot be composed as asked, in words a Director can act on."""


@dataclass
class Composition:
    document: dict[str, Any]
    changes: list[DocumentChange] = field(default_factory=list)
    #: Members this composition retires: the caller must see that none holds work first.
    retiring: list[str] = field(default_factory=list)
    #: Members it declares: the caller prepares each before its first start.
    added: list[str] = field(default_factory=list)
    #: What switching back needs (enable only), kept by the caller in the launcher config.
    snapshot: dict[str, Any] = field(default_factory=dict)


def _roles(document: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [role for role in document.get("roles") or [] if isinstance(role, dict)]


def _stages(document: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [stage for stage in document.get("stages") or [] if isinstance(stage, dict)]


def _role(document: Mapping[str, Any], name: str) -> dict[str, Any] | None:
    return next((role for role in _roles(document) if role.get("name") == name), None)


def _stage(document: Mapping[str, Any], name: str) -> dict[str, Any] | None:
    return next((stage for stage in _stages(document) if stage.get("name") == name), None)


def _transition_key(transition: Mapping[str, Any]) -> list[str]:
    return [str(transition.get("from")), str(transition.get("to")), str(transition.get("action"))]


def implementation_stage(document: Mapping[str, Any]) -> str:
    stage = next((s for s in _stages(document) if s.get("kind") == "implementation"), None)
    if stage is None:
        raise BenchRefusal("the workflow declares no implementation stage for an implementer bench to work in")
    return str(stage["name"])


def _bench_pool(name: str, kind: str, runtime: str, size: int) -> WorkerPool:
    return WorkerPool(name=name, runtime=runtime, size=size, kind=kind, presentation="on-demand", ephemeral=True)


def members(document: Mapping[str, Any], bench: str, *, live: bool = True) -> list[str]:
    """The bench's members in number order, live (active) only unless `live` is False."""
    found = []
    for role in _roles(document):
        index = worker_pool.member_index(bench, str(role.get("name")))
        if index is not None and (role.get("active") is True or not live):
            found.append((index, str(role["name"])))
    return [name for _, name in sorted(found)]


def is_enabled(document: Mapping[str, Any]) -> bool:
    return bool(members(document, IMPLEMENTER_BENCH)) and (document.get("scheduling") or {}).get("mode") == "pull"


@dataclass(frozen=True)
class BenchStatus:
    enabled: bool
    implementers: list[str]
    auditors: list[str]
    persistent_implementers: list[str]
    persistent_auditors: list[str]

    @property
    def concurrency(self) -> int:
        return len(self.implementers)


def status(document: Mapping[str, Any], *, review_stage: str = DEFAULT_REVIEW_STAGE) -> BenchStatus:
    impl_stage = _stage(document, implementation_stage(document)) or {}
    review = _stage(document, review_stage) or {}
    bench = set(members(document, IMPLEMENTER_BENCH)) | set(members(document, AUDITOR_BENCH))
    def persistent(stage, kind, companions=()):
        """The roles a bench replaces: owners of this stage (active, as the validator requires of owners) of the
        bench's kind that own no other stage but its `companions`. A role that also owns another -- the Inspector, a
        designer who also implements -- does more than the bench does, so it is left exactly as it is. The research
        stage's review is the auditor's own work, owned by whoever owns the review stage (SYRD-842), so an auditor
        that also owns it is still the one the bench replaces, and the bench takes both (v2gap)."""
        allowed = {stage.get("name"), *companions}
        return [owner for owner in stage.get("owners") or []
                if owner not in bench and ((_role(document, owner) or {}).get("kind") == kind)
                and stage.get("name") in _ownership(document, owner)[0]
                and set(_ownership(document, owner)[0]) <= allowed]
    return BenchStatus(is_enabled(document), members(document, IMPLEMENTER_BENCH), members(document, AUDITOR_BENCH),
                       persistent(impl_stage, IMPLEMENTER), persistent(review, REVIEWER, (RESEARCH_REVIEW_STAGE,)))


def _check_concurrency(size: int) -> int:
    if isinstance(size, bool) or not isinstance(size, int) or not 1 <= size <= MAX_CONCURRENCY:
        raise BenchRefusal(f"concurrency must be a whole number from 1 to {MAX_CONCURRENCY}: {size!r}")
    return size


def _add_members(document: dict[str, Any], bench: str, kind: str, template: Mapping[str, Any], count: int, *,
                 project: str, worktree_base: Path | None, stages: list[str],
                 transitions: list[list[str]]) -> tuple[list[str], list[DocumentChange]]:
    """Declare `count` new members of `bench`, each copied from `template`, owning `stages` and acting on
    `transitions` (keys). New numbers come after every member the bench has ever had (retired ones too), as a
    replaced worker's do: a retired identity is never reissued."""
    pool = _bench_pool(bench, kind, str(template.get("runtime") or ""), count)
    if not pool.runtime:
        raise BenchRefusal(f"{template.get('name')} declares no runtime for the {bench} bench to run")
    start = worker_pool.next_member_index(document, pool)
    added = []
    for offset in range(count):
        identity = WorkerIdentity(project, bench, start + offset, worktree_base)
        definition = worker_pool.worker_role_definition(
            identity, pool, template, onboarding_prompt=str(template.get("onboarding_prompt") or BENCH_PROMPTS[kind]))
        document["roles"].append(definition)
        added.append(identity.role)
    if not added:
        return [], []
    for stage in _stages(document):
        if stage.get("name") in stages:
            stage["owners"] = list(stage.get("owners") or []) + [name for name in added
                                                                  if name not in (stage.get("owners") or [])]
    for transition in document.get("transitions") or []:
        if isinstance(transition, dict) and _transition_key(transition) in transitions:
            transition["actors"] = list(transition.get("actors") or []) + [name for name in added
                                                                          if name not in transition["actors"]]
    change = DocumentChange("roles", f"{len(added)} {pool.runtime} {kind} worker(s) declared on the {bench} bench, "
                                     f"copied from {template.get('name')}: {', '.join(added)}; they own "
                                     f"{', '.join(stages)}")
    return added, [change]


def _ownership(document: Mapping[str, Any], name: str) -> tuple[list[str], list[list[str]]]:
    owned = [str(stage["name"]) for stage in _stages(document) if name in (stage.get("owners") or [])]
    acted = [_transition_key(tr) for tr in document.get("transitions") or []
             if isinstance(tr, dict) and name in (tr.get("actors") or [])]
    return owned, acted


def _deactivate(document: dict[str, Any], name: str) -> dict[str, Any]:
    """Take a persistent role out of service, keeping its name, runtime and target; returns what restores it."""
    role = _role(document, name)
    owned, acted = _ownership(document, name)
    kept = {"slot": role.get("slot"), "stages": owned, "transitions": acted}
    role["active"] = False
    role["slot"] = None
    for stage in _stages(document):
        if name in (stage.get("owners") or []):
            stage["owners"] = [owner for owner in stage["owners"] if owner != name]
    for transition in document.get("transitions") or []:
        if isinstance(transition, dict) and name in (transition.get("actors") or []):
            remaining = [actor for actor in transition["actors"] if actor != name]
            if remaining:  # a transition keeps at least one actor; a bench member always joins it first
                transition["actors"] = remaining
    return kept


def _cohort(document: Mapping[str, Any], implementers: list[str]) -> dict[str, Any]:
    """The implementer bench as one provider cohort (SYRD-628): at most N tickets held at once, and a cohort the board
    can drain, which is how a shrink stops a worker it is waiting for from claiming anything new."""
    runtime = str((_role(document, implementers[0]) or {}).get("runtime") or "")
    return {"runtime": runtime, "ceiling": len(implementers)}


def _pull_policy(document: dict[str, Any], *, impl_stage: str, review_stage: str, claimants: list[str],
                 changes: list[DocumentChange]) -> bool:
    """Add the ready stage, the Director's admit/withdraw/defer/start and the bench's claim. Returns whether the
    ready stage was added here (so switching back removes only what this added)."""
    added_stage = False
    if _stage(document, READY_STAGE) is None:
        analysis = next((s for s in _stages(document) if s.get("name") == "analysis"), None)
        if analysis is None:
            raise BenchRefusal("the workflow has no `analysis` stage to admit work from")
        ready = {**copy.deepcopy(analysis), "name": READY_STAGE, "label": "Ready", "owners": [],
                 "notify": {"kind": "none", "role": None}}
        document["stages"].insert(document["stages"].index(analysis) + 1, ready)
        if READY_STAGE in (document.get("remove_stages") or []):  # left by an earlier disable
            document["remove_stages"] = [name for name in document["remove_stages"] if name != READY_STAGE]
            if not document["remove_stages"]:
                document.pop("remove_stages")
        added_stage = True
        changes.append(DocumentChange(f"stage {READY_STAGE}", "added: admitted work waits here, unassigned, until "
                                                              "an idle implementer of the bench claims it"))
    route = next((tr for tr in document.get("transitions") or [] if isinstance(tr, dict)
                  and tr.get("from") == "analysis" and tr.get("to") == impl_stage), None)
    if route is None:
        raise BenchRefusal(f"the workflow has no Director route from analysis to {impl_stage} to model the "
                           "admission on")
    have = {tuple(_transition_key(tr)) for tr in document.get("transitions") or [] if isinstance(tr, dict)}
    for source, target, action, label, actors in (
            ("analysis", READY_STAGE, "admit", "Admit", ["director"]),
            (READY_STAGE, impl_stage, "claim", "Claim", list(claimants)),
            (READY_STAGE, "backlog", "defer", "Defer", ["director"]),
            (READY_STAGE, "analysis", "withdraw", "Withdraw", ["director"]),
            (READY_STAGE, impl_stage, "director_start", "Start", ["director"])):
        if (source, target, action) in have or _stage(document, target) is None:
            continue
        document["transitions"].append({**copy.deepcopy(route), "from": source, "to": target, "action": action,
                                        "label": label, "actors": actors, "require_reason": False,
                                        "owner_scoped": False})
    changes.append(DocumentChange("transitions", "the Director admits work to ready (admit), and may withdraw, "
                                                 "defer or start it on a worker; any idle bench implementer claims "
                                                 "the next one (claim)"))
    document["queue"] = {"stage": READY_STAGE, "assignee": "unassigned"}
    document["scheduling"] = {"mode": "pull", "ready_stage": READY_STAGE, "release_after": review_stage,
                              "cohorts": [_cohort(document, claimants)]}
    changes.append(DocumentChange("scheduling", f"pull: a worker holds one ticket at a time, released when "
                                                f"{review_stage} approves; work for a busy bench waits in ready; the "
                                                f"bench is one cohort of {len(claimants)}, so a worker can be drained"))
    return added_stage


def enable(document: Mapping[str, Any], *, project: str, concurrency: int = DEFAULT_CONCURRENCY,
           worktree_base: Path | None = None, review_stage: str = DEFAULT_REVIEW_STAGE) -> Composition:
    """Switch a project from its persistent implementers and auditor to two benches of `concurrency` each."""
    size = _check_concurrency(concurrency)
    result = copy.deepcopy(dict(document))
    if is_enabled(result):
        raise BenchRefusal("the benches are already on; use set-concurrency to resize them")
    if result.get("scheduling"):
        raise BenchRefusal("this project already has a scheduling policy of its own; its pool is managed with "
                           "`switchyard worker-pool`, not here")
    impl_stage = implementation_stage(result)
    review = _stage(result, review_stage)
    if review is None or review.get("kind") != "review":
        raise BenchRefusal(f"the workflow has no review stage named {review_stage!r} for an auditor bench")
    current = status(result, review_stage=review_stage)
    if not current.persistent_implementers:
        res_owners = (_stage(result, RESEARCH_STAGE) or {}).get("owners") or []
        res_owner = res_owners[0] if len(res_owners) == 1 else None
        if (res_owner and (_role(result, res_owner) or {}).get("kind") == IMPLEMENTER
                and impl_stage in _ownership(result, res_owner)[0]):
            raise BenchRefusal(
                f"the research stage is owned by {res_owner}, the only active implementer in {impl_stage}, so no "
                "implementer is left for the bench to replace; switch the research stage to a dedicated Researcher "
                "(or add another implementer) before enabling ephemeral benches"
            )
        raise BenchRefusal(f"no active implementer owns {impl_stage} for the implementer bench to be copied from")
    plan_owner = (result.get("plan") or {}).get("owner")
    if plan_owner in current.persistent_implementers:
        raise BenchRefusal(
            f"the plan gate is owned by implementer {plan_owner}, which the implementer bench deactivates; "
            "switch the plan gate to a dedicated Planner (or designer) before enabling ephemeral benches"
        )
    if not current.persistent_auditors:
        raise BenchRefusal(f"no active reviewer owns {review_stage} for the auditor bench to be copied from")
    if members(result, IMPLEMENTER_BENCH, live=False) and not is_enabled(result):
        pass  # retired members from an earlier time on: new ones are numbered past them
    changes: list[DocumentChange] = []
    added: list[str] = []
    snapshot: dict[str, Any] = {"review_stage": review_stage, "queue": copy.deepcopy(result.get("queue")),
                                "roles": {}}
    for bench, kind, persistent in ((IMPLEMENTER_BENCH, IMPLEMENTER, current.persistent_implementers),
                                    (AUDITOR_BENCH, REVIEWER, current.persistent_auditors)):
        source = template_name(kind, persistent)
        template = _role(result, source)
        stages, transitions = _ownership(result, source)
        new, said = _add_members(result, bench, kind, template, size, project=project, worktree_base=worktree_base,
                                 stages=stages, transitions=transitions)
        added += new
        changes += said
    # The order of the owners of every stage a deactivated role owns: the first owner is the template for roles
    # enabled later, and a restored role is otherwise appended behind one that stayed, a Planner (SYRD-1077).
    replaced = set(current.persistent_implementers) | set(current.persistent_auditors)
    snapshot["owners"] = {str(stage["name"]): list(stage["owners"]) for stage in _stages(document)
                          if replaced & set(stage.get("owners") or [])}
    snapshot["added_ready_stage"] = _pull_policy(result, impl_stage=impl_stage, review_stage=review_stage,
                                                 claimants=members(result, IMPLEMENTER_BENCH), changes=changes)
    for name in current.persistent_implementers + current.persistent_auditors:
        snapshot["roles"][name] = _deactivate(result, name)
        changes.append(DocumentChange("roles", f"{name} is deactivated, not deleted: its tickets and history keep "
                                               "resolving to it, and disable restores it"))
    # The review lanes the implementer bench feeds get a head and an order (SYRD-37); the auditors are serial already.
    serial_before = {str(role["name"]) for role in _roles(result) if role.get("serial") is True}
    result, serialised = worker_pool.serialise_review_lanes(result, _bench_pool(IMPLEMENTER_BENCH, IMPLEMENTER, "x", 1))
    changes += serialised
    snapshot["serialised"] = sorted(str(role["name"]) for role in _roles(result)
                                    if role.get("serial") is True and role["name"] not in serial_before
                                    and worker_pool.member_index(IMPLEMENTER_BENCH, str(role["name"])) is None
                                    and worker_pool.member_index(AUDITOR_BENCH, str(role["name"])) is None)
    return Composition(result, changes, [], added, snapshot)


def set_concurrency(document: Mapping[str, Any], concurrency: int, *, project: str,
                    worktree_base: Path | None = None, review_stage: str = DEFAULT_REVIEW_STAGE) -> Composition:
    """Resize both benches to `concurrency`: grow by copying a live member, shrink from the highest number down."""
    size = _check_concurrency(concurrency)
    result = copy.deepcopy(dict(document))
    if not is_enabled(result):
        raise BenchRefusal("the benches are off; enable them first")
    changes: list[DocumentChange] = []
    added: list[str] = []
    retiring: list[str] = []
    for bench, kind in ((IMPLEMENTER_BENCH, IMPLEMENTER), (AUDITOR_BENCH, REVIEWER)):
        live = members(result, bench)
        if not live:
            raise BenchRefusal(f"the {bench} bench has no live member to copy")
        if size > len(live):
            template = _role(result, live[0])
            stages, transitions = _ownership(result, live[0])
            new, said = _add_members(result, bench, kind, template, size - len(live), project=project,
                                     worktree_base=worktree_base, stages=stages, transitions=transitions)
            added += new
            changes += said
        for member in reversed(live[size:]):
            result, said = worker_pool.retire_worker(result, _bench_pool(bench, kind, "x", 1), member)
            retiring.append(member)
            changes += said
    if not changes:
        changes.append(DocumentChange("benches", f"both benches already have {size} worker(s); nothing to change"))
    else:
        result["scheduling"]["cohorts"] = [_cohort(result, members(result, IMPLEMENTER_BENCH))]
        changes.append(DocumentChange("scheduling", f"the implementer cohort's ceiling becomes {size}"))
    return Composition(result, changes, retiring, added, {})


def disable(document: Mapping[str, Any], snapshot: Mapping[str, Any]) -> Composition:
    """Switch back: restore the persistent roles exactly as `enable` found them, retire every bench member, and
    take out the pull policy `enable` added."""
    result = copy.deepcopy(dict(document))
    if not is_enabled(result):
        raise BenchRefusal("the benches are off; there is nothing to switch back from")
    kept = dict(snapshot.get("roles") or {})
    if not kept:
        raise BenchRefusal("no record of the persistent roles to restore was found in the launcher config "
                           "(its `ephemeral.restore` key); switching back needs it")
    missing = [name for name in kept if _role(result, name) is None]
    if missing:
        raise BenchRefusal(f"the roles to restore are no longer in the workflow: {', '.join(missing)}")
    changes: list[DocumentChange] = []
    taken = {role.get("slot") for role in _roles(result) if role.get("active") is True and role.get("slot") is not None}
    for name, record in kept.items():
        role = _role(result, name)
        role["active"] = True
        slot = record.get("slot")
        role["slot"] = slot if slot is not None and slot not in taken else None
        taken.add(role["slot"])
        for stage in _stages(result):
            if stage.get("name") in record.get("stages", []) and name not in (stage.get("owners") or []):
                stage["owners"] = list(stage.get("owners") or []) + [name]
        for transition in result.get("transitions") or []:
            if (isinstance(transition, dict) and _transition_key(transition) in record.get("transitions", [])
                    and name not in (transition.get("actors") or [])):
                transition["actors"] = list(transition.get("actors") or []) + [name]
        changes.append(DocumentChange("roles", f"{name} is restored: active again, owning "
                                               f"{', '.join(record.get('stages', [])) or 'nothing'}"))
    for stage in _stages(result):
        recorded = (snapshot.get("owners") or {}).get(stage.get("name"))
        if recorded:  # a record from before SYRD-1077 has none, and leaves the order as restored
            now = stage.get("owners") or []
            stage["owners"] = ([owner for owner in recorded if owner in now]
                               + [owner for owner in now if owner not in recorded])
    for name in snapshot.get("serialised") or []:
        role = _role(result, name)
        if role is not None and role.get("serial") is True:
            role.pop("serial")
            changes.append(DocumentChange("roles", f"{name} is no longer serial, as before the benches"))
    retiring = []
    for bench, kind in ((IMPLEMENTER_BENCH, IMPLEMENTER), (AUDITOR_BENCH, REVIEWER)):
        for member in reversed(members(result, bench)):
            result, said = worker_pool.retire_worker(result, _bench_pool(bench, kind, "x", 1), member)
            retiring.append(member)
            changes += said
    pulled = [tr for tr in result.get("transitions") or [] if isinstance(tr, dict)
              and (tr.get("from") == READY_STAGE or tr.get("to") == READY_STAGE) and tr.get("action") in PULL_ACTIONS]
    result["transitions"] = [tr for tr in result.get("transitions") or [] if not any(tr is p for p in pulled)]
    result.pop("scheduling", None)
    if snapshot.get("queue") is not None:
        result["queue"] = copy.deepcopy(snapshot["queue"])
    if snapshot.get("added_ready_stage"):
        result["stages"] = [stage for stage in result.get("stages") or [] if stage.get("name") != READY_STAGE]
        # A board drops a stage only when the document says so: never by silence.
        result["remove_stages"] = sorted({*(result.get("remove_stages") or []), READY_STAGE})
    changes.append(DocumentChange("scheduling", "pull scheduling is taken out: the Director (or Router) routes "
                                                "work to a persistent implementer again"))
    return Composition(result, changes, retiring, [], {})
