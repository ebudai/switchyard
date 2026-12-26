"""Change an existing role's agent runtime, and put its panes back.

Switching a live role from one CLI to another touches four things that can each
fail independently: the board's declared workflow, the launcher's projection of
it, the worker tmux session, and the presentation slots showing that worker.

The order here is chosen so a failure is recoverable rather than confusing.
Everything that can be checked is checked while nothing has changed -- including
asking the board to validate the new workflow document without applying it.
Only then is anything written, and every write is journalled so it can be undone
in the reverse order.

The failure this exists to prevent is a silent one. A slot's proxy is an attach
to a worker session; when that session is replaced the proxy's session-closed
hook parks it on a recovery message and nothing re-attaches it. The replacement
worker runs perfectly well behind a blank pane, and the board reports success.
"""

from __future__ import annotations

import copy
import json
import os
import subprocess
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from scripts import presentation_controller, team_launcher
from scripts import agy_compaction, owner_writes, runtime_arguments, runtime_return_records, stopped_project_model_repair
from scripts.role_command import role_registers_runtime
from scripts import interrupted_switch, role_runtime_own_pane as own_pane  # SYRD-1086
from scripts.interrupted_switch import recovery_for as _recovery_for
from scripts.runtime_projection import (  # SYRD-558: every tenant copy of the declaration
    noop_repair as _noop_repair,
    projection_text as _projection_text,
    required_text as _required_text,
    restore_projection as _restore_projection,
    runtime_projection_files,
    write_runtime_projection as _write_runtime_projection,
)
from scripts.runtime_handover import (
    Holder,
    RuntimeHandover,
    await_holders_gone,
    await_registration,
    board_holder,
    pane_holders,
    prove_worker,
    slot_binding_problem,
)
from scripts import project_commercial, training_accounts
from scripts.ticket_board import model_policy, runtime_catalog
from scripts.tmux_session_argv import tmux_current_command_args
from scripts.ticket_board.write_client import DEFAULT_BOARD_URL, TicketBoardWriteClient

DIRECTOR_ROLE = "director"
JOURNAL_SCHEMA = "switchyard.role-runtime.v1"


class RoleRuntimeRefusal(SystemExit):
    """A refusal that changed nothing. The message names what to do instead."""


@dataclass(frozen=True)
class RuntimePreflight:
    project: str
    role: str
    current_runtime: str
    requested_runtime: str
    visible_slots: tuple[int, ...]
    detached: bool
    busy: bool
    workflow_revision: int
    blockers: tuple[str, ...] = ()
    #: What the role runs today, and what the caller asked for. `None` means
    #: the caller had nothing to say about the model, which is how every
    #: pre-SYRD-250 caller behaves.
    current_model: str = ""
    requested_model: str | None = None
    #: What the board declares the role to run, when its document names the
    #: role. It can differ from the launcher's `current_runtime`: a switch
    #: whose rollback could not undo its workflow write leaves exactly that
    #: split, and a request for the launcher's runtime is then the repair, not
    #: a no-op (SYRD-525).
    board_runtime: str | None = None
    #: What the switch would do to the role's stored arguments: another
    #: runtime's effort, approval or startup flags it translates or drops.
    #: A role already on the requested runtime with such arguments left over
    #: is a repair, not a no-op (SYRD-533).
    argument_changes: tuple[str, ...] = ()

    @property
    def is_noop(self) -> bool:
        """Nothing to do only when NEITHER half of the choice is changing.

        The model used to be invisible here, so `set-role-runtime` on a role
        already using that runtime returned "no change" and kept a model the
        account does not recognise -- leaving no supported way to repair
        test2's audit role at all (SYRD-250 DAT).
        """
        if self.current_runtime != self.requested_runtime:
            return False
        if self.board_runtime is not None and self.board_runtime != self.requested_runtime:
            return False
        if self.argument_changes:
            return False
        return self.requested_model is None or self.requested_model == self.current_model

    @property
    def ok(self) -> bool:
        return not self.blockers


@dataclass
class RuntimeJournal:
    """Exactly what to undo, in the order it was done."""

    schema: str = JOURNAL_SCHEMA
    project: str = ""
    role: str = ""
    previous_runtime: str = ""
    requested_runtime: str = ""
    previous_workflow_revision: int = 0
    previous_workflow_document: dict[str, Any] = field(default_factory=dict)
    previous_config_bytes: str = ""
    config_path: str = ""
    #: Every tenant file the runtime projection rewrites, as it was before
    #: (None: it did not exist). A workflow-driven tenant carries the declared
    #: workflow in several of them, and every one names the role's runtime
    #: (SYRD-558).
    previous_projection: dict[str, str | None] = field(default_factory=dict)
    #: Each of those files as the switch wrote it (sha256), and what it changed on the role's launcher entry (key:
    #: before, after). An undo later on puts back that and nothing written since (SYRD-1086).
    written_projection: dict[str, str] = field(default_factory=dict)
    role_change: dict[str, list[Any]] = field(default_factory=dict)
    owner_user: str = ""  # whose journal and projection these are, from the configuration (SYRD-612)
    slots: tuple[int, ...] = ()
    steps_applied: list[str] = field(default_factory=list)
    started_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    #: The revision the forward workflow write created. Undoing that write is
    #: an apply on top of it; using the revision read before the switch, or 0,
    #: is refused by the board every time (SYRD-486).
    applied_workflow_revision: int = 0
    #: What the rollback could not undo, and the one supported way on, kept in
    #: the journal an operator is pointed at rather than only on a terminal.
    rollback_problems: list[str] = field(default_factory=list)
    recovery: str = ""
    #: What the board, the launcher config and the worker actually showed when
    #: the rollback stopped -- read, never inferred from what was requested
    #: (SYRD-486 Director review). A value that could not be read says so.
    observed: dict[str, Any] = field(default_factory=dict)
    #: What was asked for beside the runtime (None: nothing said), and the process carrying it out, by pid and start
    #: time: what finishing an interrupted switch needs (SYRD-1086, `interrupted_switch`).
    requested_model: str | None = None
    requested_effort: str | None = None
    requested_compact_at: str | None = None
    writer: tuple[int, int] = (0, 0)
    #: The conversation the role was in, by its record, when the runtime stays: an undo resumes it (SYRD-1086).
    conversation_record: str = ""

    def record(self, step: str) -> None:
        self.steps_applied.append(step)

    def write(self, path: Path) -> None:
        payload = asdict(self)
        payload["slots"] = list(self.slots)
        # As root, the owner's journal by descriptor from its root, never owned off a by-path stat (SYRD-612).
        team_launcher._write_private_json_atomic(path, payload, owner_user=self.owner_user or None,
                                                 private_parent=False)  # the shared project state directory (SYRD-656)
        if not team_launcher.root_writes_for(self.owner_user):
            stopped_project_model_repair.keep_owner(path, Path(self.config_path))


@dataclass(frozen=True)
class RuntimeSwitchResult:
    project: str
    role: str
    previous_runtime: str
    runtime: str
    configured_changed: bool
    live_session_changed: bool
    reconnected_slots: tuple[int, ...]
    forced: bool = False
    reason: str = ""
    journal_path: str = ""
    recoverable_failure: str = ""
    #: What the board declared before, when that was not what the launcher ran.
    previous_board_runtime: str = ""
    #: What happened to the role's stored arguments (SYRD-533).
    argument_changes: tuple[str, ...] = ()
    #: Whether the model changes too; such a switch is described as the move it
    #: always was, not as an argument repair (SYRD-534).
    model_changed: bool = False
    #: Tenant files out of line with the board's declaration, and whether they were rewritten (SYRD-558).
    projection_repaired: tuple[str, ...] = ()
    projection_written: bool = False
    #: The successor's transaction, when the role is this command's own pane: it ends and starts it (SYRD-1086).
    handed_over: str = ""

    @property
    def argument_repair(self) -> bool:
        """The runtime and model stay; only the effort and stored arguments change."""
        return bool(self.argument_changes) and not self.model_changed and self.previous_runtime == self.runtime and (
            not self.previous_board_runtime or self.previous_board_runtime == self.runtime
        )

    @property
    def was(self) -> str:
        """What the role ran before, as both halves had it."""
        if self.previous_board_runtime and self.previous_board_runtime != self.previous_runtime:
            return f"{self.previous_runtime}, while the board declared {self.previous_board_runtime}"
        return self.previous_runtime

    def describe(self) -> str:
        if not self.configured_changed and self.projection_repaired:
            files = ", ".join(self.projection_repaired)
            if self.projection_written:
                return (f"switchyard: {self.role} already runs {self.runtime}; its tenant projection did not match "
                        f"the board's declared workflow and was brought in line: {files}")
            return (f"switchyard: {self.role} already runs {self.runtime}, but its tenant projection does not match "
                    f"the board's declared workflow in {files}; run without --dry-run to bring it in line")
        if not self.configured_changed:
            return f"switchyard: {self.role} already runs {self.runtime}; nothing to change"
        live = (
            "its pane ends once this command exits, and starts again on what was chosen"
            if self.handed_over
            else "restarted its session"
            if self.live_session_changed
            else f"it was not running, and will start as {self.runtime} at the next launch"
        )
        slots = (
            "reconnected slot " + ", ".join(str(slot) for slot in self.reconnected_slots)
            if self.reconnected_slots
            else "the display slots that show it are reconnected then" if self.handed_over
            else "no display slot showed it"
        )
        if self.argument_repair:
            return (
                f"switchyard: {self.role} still runs {self.runtime}, with its effort and arguments updated "
                f"as listed; {live}; {slots}"
            )
        return (
            f"switchyard: {self.role} now runs {self.runtime} (was {self.was}); "
            f"{live}; {slots}"
        )


def _require_director(config: team_launcher.ProjectConfig, environ: Mapping[str, str]) -> str:
    """Refuse to act as, or across, anyone else.

    The board enforces this too -- only a director may configure the workflow --
    but refusing here means a wrong caller is told so before any local file is
    touched, rather than halfway through.
    """
    actor = (environ.get("TICKET_BOARD_CALLER_ROLE") or "").strip().lower()
    if actor != DIRECTOR_ROLE:
        raise RoleRuntimeRefusal(
            "switchyard: changing a role runtime requires TICKET_BOARD_CALLER_ROLE=director; while the "
            "Director is not running, root may repair a stopped role's model with the same command (SYRD-593)"
        )
    selected = (environ.get("TICKET_BOARD_PROJECT") or "").strip()
    if selected and selected != config.project:
        raise RoleRuntimeRefusal(
            f"switchyard: refusing a cross-project runtime change from {selected!r} to {config.project!r}"
        )
    return actor


def _role_or_refuse(config: team_launcher.ProjectConfig, role_name: str) -> team_launcher.RoleConfig:
    role = next((candidate for candidate in config.roles if candidate.role == role_name), None)
    if role is None:
        known = ", ".join(sorted(candidate.role for candidate in config.roles))
        raise RoleRuntimeRefusal(
            f"switchyard: {config.project} has no role {role_name!r}; it has {known}"
        )
    return role


def _runtime_of(role: team_launcher.RoleConfig) -> str:
    return team_launcher._role_cli_name(role)


def workflow_document(
    *,
    board_url: str,
    opener: Callable[[str], Any] | None = None,
) -> tuple[dict[str, Any], int]:
    """The board's declared workflow and its revision, read over HTTP."""
    from urllib import request as urllib_request

    url = f"{board_url.rstrip('/')}/api/workflow"
    open_url = opener or (lambda target: urllib_request.urlopen(target, timeout=10))
    with open_url(url) as response:
        payload = json.load(response)
    document = payload.get("document")
    if not isinstance(document, dict):
        raise RoleRuntimeRefusal(
            f"switchyard: {url} returned no declared workflow; this project's board is not workflow-driven"
        )
    return document, int(payload.get("revision") or 0)


def document_with_runtime(document: Mapping[str, Any], *, role: str, runtime: str) -> dict[str, Any]:
    """The same workflow document with one role's runtime replaced."""
    updated = copy.deepcopy(dict(document))
    roles = updated.get("roles")
    if not isinstance(roles, list):
        raise RoleRuntimeRefusal("switchyard: declared workflow has no roles list")
    for entry in roles:
        if not isinstance(entry, dict) or entry.get("name") != role:
            continue
        if entry.get("runtime") is None:
            raise RoleRuntimeRefusal(
                f"switchyard: {role} has no runtime in the declared workflow; "
                "only roles the launcher starts have one to change"
            )
        entry["runtime"] = runtime
        return updated
    raise RoleRuntimeRefusal(f"switchyard: {role} is not in the declared workflow")


def _readiness_blockers(
    config: team_launcher.ProjectConfig,
    role: team_launcher.RoleConfig,
    runtime: str,
    *,
    runner: Callable[..., subprocess.CompletedProcess[Any]],
) -> tuple[str, ...]:
    """Whether ``runtime`` could actually start, checked before anything stops.

    Reuses the launcher's own first-run checks rather than a second opinion, so a runtime that passes here is one
    the launcher would also accept. A local-model profile signs in to nothing: only its install counts (SYRD-732).
    """
    owner_user = config.run_as_user or team_launcher.current_user_name()
    owner_home = team_launcher._owner_home_for_auth(owner_user)
    blockers: list[str] = []
    status = team_launcher._cli_auth_status(
        runtime, owner_user=owner_user, owner_home=owner_home, runner=runner
    )
    if status == "not_installed":
        blockers.append(f"{runtime} is not installed for {owner_user}")
    elif status not in {"authenticated", "unknown"} and getattr(role, "hermes_local", None) is None:
        login = " ".join(team_launcher.login_command(runtime))  # in a project VM, its loopback-free login (SYRD-911)
        blockers.append(team_launcher.auth_blocker_text(runtime, status, owner_user, login))
    if runtime in team_launcher.FIRST_RUN_TRUST_CLIS and not owner_writes.holds_as_owner(  # as the owner (SYRD-612)
        owner_user, lambda: team_launcher._workdir_is_trusted(runtime, owner_home=owner_home, workdir=Path(role.workdir),
                                                            **team_launcher._trust_kwargs(runtime, role))
    ):
        blockers.append(f"{runtime} does not trust {role.workdir} yet")
    return tuple(blockers)


def _is_busy(
    role: team_launcher.RoleConfig,
    *,
    pane_state_dir: Path,
    runner: Callable[..., subprocess.CompletedProcess[Any]],
) -> bool:
    """Whether switching now would interrupt work in progress.

    A role that is not running has nothing to interrupt. Beyond that this is the
    launcher's own activity gate, which fails closed: a live session whose hooks
    have written no state reads as busy, because the alternative is to kill a
    turn on the strength of an absent record. `--force --reason` is the way past
    it, and it is deliberately not silent.
    """
    from scripts.ticket_board.notify_listener import PaneActivityGate, PaneHookStateStore

    running = runner(
        team_launcher.tmux_has_session_args(role),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ).returncode == 0
    if not running:
        return False
    return PaneActivityGate(state_store=PaneHookStateStore(pane_state_dir)).is_busy(role.target)


def _effort_kwargs(effort: str | None = None, compact_at: str | None = None) -> dict[str, str]:
    """`effort` and `compact_at` for the projection only when one was chosen, so a caller's own
    projection that predates the choice is still called as it always was."""
    return {name: value for name, value in (("effort", effort), ("compact_at", compact_at)) if value is not None}


def _verifiable_projection_blockers(
    config_path: Path, role_name: str, runtime: str, *, model: str | None, owner_user: str = "", **chosen: str | None,
) -> list[str]:
    """Refuse, before anything stops, a switch its own start check could not confirm.

    The start verifier accepts exactly the projected entry's live commands. If
    they would not name the new runtime -- or would still name another -- a
    healthy new session reads as absent and the working session has already
    been stopped for nothing (SYRD-486). Computed with the same projection the
    switch writes, on a copy.
    """
    try:  # as root for the owner, by descriptor: nothing read through a link decides this (SYRD-612)
        raw = json.loads(_projection_text(config_path, owner_user) or "")
    except (OSError, ValueError, SystemExit) as exc:
        return [f"cannot read {config_path} to check the projection: {exc}"]
    entry = next(
        (item for item in raw.get("roles") or [] if isinstance(item, dict) and item.get("role") == role_name),
        None,
    )
    if entry is None:
        return [f"{config_path} has no role {role_name!r}"]
    projected = copy.deepcopy(entry)
    try:
        project_role_runtime(projected, runtime=runtime, model=model, **_effort_kwargs(**chosen))
    except RoleRuntimeRefusal as exc:
        return [str(exc).removeprefix("switchyard: ")]
    accepted = projected_live_commands(projected)
    others = sorted(accepted & set(team_launcher.SUPPORTED_CONFIG_CLI_NAMES) - {runtime})
    if runtime not in accepted or others:
        return [
            f"the launcher projection for {role_name} would accept {sorted(accepted)} as its live "
            f"process, so a {runtime} session could not be confirmed after the switch"
        ]
    return []


def _argument_changes(
    config_path: Path, role_name: str, runtime: str, *, model: str | None, owner_user: str = "", **chosen: str | None
) -> tuple[list[str], str]:
    """What the switch would do to the role's stored arguments, on a copy: (changes, refusal)."""
    try:  # as root for the owner, by descriptor (SYRD-612)
        raw = json.loads(_projection_text(config_path, owner_user) or "")
    except (OSError, ValueError, SystemExit):
        return [], ""
    entry = next(
        (item for item in raw.get("roles") or [] if isinstance(item, dict) and item.get("role") == role_name),
        None,
    )
    if entry is None:
        return [], ""
    try:
        return list(project_role_runtime(copy.deepcopy(entry), runtime=runtime, model=model, **_effort_kwargs(**chosen)) or []), ""
    except RoleRuntimeRefusal as exc:
        return [], str(exc)


def preflight(
    config: team_launcher.ProjectConfig,
    *,
    config_path: Path,
    role_name: str,
    runtime: str,
    #: The model the role should run. `None` leaves whatever is configured and
    #: keeps this a runtime-only decision.
    model: str | None = None,
    #: The effort level the role should run at. `None` keeps whatever it has;
    #: an explicit level is a change even on the same runtime and model (SYRD-534).
    effort: str | None = None,
    compact_at: str | None = None,
    pane_state_dir: Path | None = None,
    board_url: str = "",
    force: bool = False,
    environ: Mapping[str, str] = os.environ,
    runner: Callable[..., subprocess.CompletedProcess[Any]] = subprocess.run,
    workflow_reader: Callable[..., tuple[dict[str, Any], int]] | None = None,
    busy_check: Callable[..., bool] = _is_busy,
    #: The role is this command's own pane: its turn is the one running this, and other work in it refuses (SYRD-1086).
    own: bool = False,
    #: An interrupted switch is taken up, so a role already configured as asked still has to be restarted.
    unfinished: bool = False,
) -> tuple[RuntimePreflight, dict[str, Any]]:
    """Everything that can be decided before anything changes."""
    role = _role_or_refuse(config, role_name)
    current = _runtime_of(role)
    if runtime not in team_launcher.SUPPORTED_CONFIG_CLI_NAMES:
        supported = ", ".join(team_launcher.SUPPORTED_CONFIG_CLI_NAMES)
        raise RoleRuntimeRefusal(f"switchyard: unsupported runtime {runtime!r}; choose one of {supported}")

    read_workflow = workflow_reader or workflow_document
    document, revision = read_workflow(
        board_url=board_url or config.board_url or DEFAULT_BOARD_URL
    )

    owner = config.run_as_user or team_launcher.current_user_name()
    # Root only repairs a stopped role, so it reconnects no slot and reads no display state (SYRD-612).
    slots = presentation_controller.slots_showing_role(config, config_path=config_path, role_name=role_name) if (
        not team_launcher.root_writes_for(owner) and presentation_controller.presentation_enabled(config, config_path=config_path)) else ()

    state_dir = pane_state_dir or team_launcher.default_pane_state_dir_for_user(
        config.run_as_user or team_launcher.current_user_name(), project=config.project
    )
    busy = not own and busy_check(role, pane_state_dir=state_dir, runner=runner)

    current_model = str(getattr(role, "model", "") or "")
    board_runtime = _declared_runtime(document, role_name)
    chosen = _effort_kwargs(effort, compact_at)
    argument_changes, argument_refusal = _argument_changes(config_path, role_name, runtime, model=model, owner_user=owner, **chosen)
    # A model-only change restarts the role as a runtime change does, earning readiness and busy checks (SYRD-525).
    changing = (
        current != runtime or (board_runtime is not None and board_runtime != runtime)
        or (model is not None and model != current_model) or bool(argument_changes) or bool(argument_refusal)
        or unfinished
    )
    retired_refusal = runtime_catalog.retired_model_refusal(runtime, model) if model else ""
    blockers: list[str] = [retired_refusal] if retired_refusal else []
    # SYRD-1092, SYRD-1180: a new runtime or model is a new choice, checked as the role would then run.
    chosen_model, ep = (current_model if model is None else model), project_commercial.role_endpoint(role, document, role_name)
    if current != runtime or chosen_model != current_model or unfinished:
        refused = model_policy.project_refusal(
            config.project, runtime, chosen_model, accounts=training_accounts.of_role(config, role, runtime, endpoint=ep),
            held=current == runtime, local=runtime == "hermes" and getattr(role, "hermes_local", None) is not None, endpoint=ep)
        if refused:
            blockers.append(refused)
    if changing:
        blockers.extend(_readiness_blockers(config, role, runtime, runner=runner))
        blockers.extend(_verifiable_projection_blockers(config_path, role_name, runtime, model=model, owner_user=owner, **chosen))
        # The whole tenant projection, computed before anything stops: one that
        # cannot be produced must not be discovered after the board moved (SYRD-558).
        try:
            if board_runtime is not None:
                runtime_projection_files(config_path, role_name=role_name, runtime=runtime,
                                         document=document_with_runtime(document, role=role_name, runtime=runtime),
                                         model=model, owner_user=owner, **chosen)
        except SystemExit as exc:  # a refusal, or a descriptor read's (SYRD-612)
            blockers.append(str(exc).removeprefix("switchyard: "))
        if busy and not force:
            blockers.append(
                f"{role.target} is busy; wait for an idle checkpoint, or pass --force with "
                "--reason to interrupt it deliberately"
            )
        blockers.extend(own_pane.blockers(config, role, runtime=runtime, runner=runner) if own else ())
    return (
        RuntimePreflight(
            project=config.project,
            role=role_name,
            current_runtime=current,
            requested_runtime=runtime,
            visible_slots=slots,
            detached=role.detached,
            busy=busy,
            workflow_revision=revision,
            blockers=tuple(blockers),
            current_model=current_model,
            requested_model=model,
            board_runtime=board_runtime,
            argument_changes=tuple(argument_changes),
        ),
        document,
    )


def _declared_runtime(document: Mapping[str, Any] | None, role_name: str) -> str | None:
    """The runtime the board's document declares for the role, or None when it names none."""
    entry = next(
        (item for item in (document or {}).get("roles") or [] if isinstance(item, Mapping) and item.get("name") == role_name),
        None,
    )
    declared = (entry or {}).get("runtime")
    return str(declared) if declared else None


def project_role_runtime(
    entry: dict[str, Any], *, runtime: str, model: str | None = None, effort: str | None = None,
    compact_at: str | None = None,
) -> list[str]:
    """Rewrite one role's launcher entry, in place, for a new runtime.

    Every field that belongs to the runtime moves with it; everything else
    stays. The switch and its preflight both call this, so what preflight
    checks is exactly what the switch will write.
    """
    # The arguments first, while the entry still says which runtime it was:
    # only the program changed before, so a role moved from Codex kept Codex's
    # effort setting and Claude read its `-c` as --continue (SYRD-533).
    previous = entry.get("cli")
    previous_runtime = (
        team_launcher._command_name(str(previous[0])) if isinstance(previous, list) and previous else ""
    )
    try:
        notes = runtime_arguments.reconcile(entry, runtime=runtime, previous_runtime=previous_runtime, effort=effort)
    except runtime_arguments.ArgumentRefusal as exc:
        raise RoleRuntimeRefusal(f"switchyard: {exc}") from exc
    notes += agy_compaction.record(entry, compact_at)
    # `cli` is a list so a role can carry flags; only the program changes.
    existing = entry.get("cli")
    if isinstance(existing, list) and existing:
        entry["cli"] = [runtime, *existing[1:]]
    else:
        entry["cli"] = [runtime]
    # The names the start verifier accepts as this role's live process. Every
    # generator writes the runtime's own name here, and the switch never
    # rewrote it: a role moved to Codex kept `live_commands: ["claude"]`, so
    # the verifier called a healthy fresh Codex session absent, the switch
    # "failed", and its rollback stranded the worker (SYRD-388, SYRD-447,
    # SYRD-485, SYRD-486). A runtime's name is only ever the runtime's, so any
    # supported runtime named here is replaced by the new one -- which also
    # repairs a list a previous switch left stale -- while a custom command
    # name is kept, and the new runtime is always accepted. No list stays no
    # list: the verifier already derives it from `cli`.
    live = entry.get("live_commands")
    if isinstance(live, list) and live:
        runtimes = set(team_launcher.SUPPORTED_CONFIG_CLI_NAMES)
        kept = [
            str(command) for command in live
            if team_launcher._command_name(str(command)) not in runtimes
        ]
        entry["live_commands"] = list(dict.fromkeys([runtime, *kept]))
    for key, table in (
        ("resume_mode", team_launcher.DEFAULT_RESUME_MODE_BY_CLI),
        ("resume_flag", team_launcher.DEFAULT_RESUME_FLAG_BY_CLI),
        ("resume_subcommand", team_launcher.DEFAULT_RESUME_SUBCOMMAND_BY_CLI),
    ):
        # Resume semantics belong to the runtime, so a stale one left behind
        # would try to resume the new CLI with the old CLI's flag.
        entry.pop(key, None)
        if runtime in table:
            entry[key] = table[runtime]
    # A model belongs to the runtime exactly as resume semantics do, and it
    # was the one thing left behind: a role moved from Codex to Claude kept
    # `gpt-5.5`, so the new runtime was started with the old one's model
    # name. `model=None` means the caller had nothing to say and the value
    # stays; `model=""` means it does not belong here any more (SYRD-115).
    if model is not None:
        entry.pop("model", None)
        if model:
            entry["model"] = model
    if not runtime_catalog.runtime_takes_effort(runtime):
        # agy drops an effort level before it reaches the command line, so
        # one recorded for the runtime being left is now noise at best.
        entry.pop("effort", None)
    if runtime != "hermes":  # a local model profile is Hermes configuration, and leaves with it (SYRD-692)
        entry.pop("hermes_local", None)
    return notes


def projected_live_commands(entry: Mapping[str, Any]) -> set[str]:
    """What the start verifier will accept for this entry -- its own rule, applied."""
    live = entry.get("live_commands")
    cli = entry.get("cli") if isinstance(entry.get("cli"), list) else []
    configured = [str(c) for c in live] if isinstance(live, list) and live else [str(c) for c in cli[:1]]
    return {team_launcher._command_name(c) for c in configured if team_launcher._command_name(c)}


def _session_is_live(
    role: team_launcher.RoleConfig,
    *,
    runner: Callable[..., subprocess.CompletedProcess[Any]],
) -> bool:
    return runner(
        team_launcher.tmux_has_session_args(role),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ).returncode == 0


def _default_start(
    role: team_launcher.RoleConfig,
    *,
    config: team_launcher.ProjectConfig,
    pane_state_dir: Path,
    runner: Callable[..., subprocess.CompletedProcess[Any]],
) -> int:
    return team_launcher.ensure_visible_role_session_for_viewer(
        role,
        mode="attach-or-start",
        session_dir=team_launcher.role_session_dir(config, role),
        pane_state_dir=pane_state_dir,
        bin_user=config.run_as_user,
        runner=runner,
    )


def _restart_worker(
    config: team_launcher.ProjectConfig,
    *,
    role_name: str,
    pane_state_dir: Path,
    runner: Callable[..., subprocess.CompletedProcess[Any]],
    start: Callable[..., int] = _default_start,
    on_stopped: Callable[[], None] | None = None,
    handover: RuntimeHandover | None = None,
    recorded_holder: Holder | None = None,
    stopped: set[Holder] | None = None,
    print_func: Callable[[str], None] = print,
) -> bool:
    """Replace the role's session, if it has one, with the configured runtime.

    A role that is not running stays not running. Changing a runtime is a
    configuration change; starting a role nobody asked to start would alter the
    running shape of the team as a side effect, and an operator who wanted it up
    launches the project. It will come up under the new runtime when it next
    does.

    Either way a resume id recorded by another runtime is cleared: it belongs to
    the runtime being left behind, and a stopped role that kept it would have the
    old CLI's session handed to a new CLI that cannot read it at the next launch.
    One the same runtime recorded stays: a new model or effort is taken by the
    conversation the role is in (SYRD-1086).

    ``on_stopped`` fires between the stop and the start. A stop that is not
    recorded the moment it happens is invisible to rollback if the start then
    fails, which leaves the role down while the command reports the switch
    cleanly undone.

    Returns whether a live session was actually replaced, which is what tells a
    later reader configured state from live state.

    The replacement starts only once the stopped pane's process has gone,
    because until then the board refuses its registration (SYRD-559).
    ``recorded_holder`` is the board's holder as read before the workflow
    changed, when the board could still show it. ``stopped`` collects the
    processes this stop was waiting for, so a rollback can wait for any that
    are still there before it restarts the old runtime.
    """
    handover = handover or RuntimeHandover()
    role = team_launcher._role_by_name(config, role_name)
    was_live = _session_is_live(role, runner=runner)
    holders: set[Holder] = set()
    if was_live:
        holders = pane_holders(role, runner=runner, handover=handover, recorded=recorded_holder)
        if stopped is not None:
            stopped.update(holders)
        kill = runner(team_launcher.tmux_kill_session_args(role))
        if kill.returncode != 0:
            raise RuntimeError(f"could not stop {role.tmux_session} (exit {kill.returncode})")
        if on_stopped is not None:
            on_stopped()
    stopped_project_model_repair.clear_role_records(config, role, pane_state_dir=pane_state_dir, keep_own=True)
    if not was_live:
        return False
    await_holders_gone(
        holders, role=role, replacement=team_launcher._role_cli_name(role),
        handover=handover, print_func=print_func,
    )
    _start_and_prove(
        role, config=config, pane_state_dir=pane_state_dir, runner=runner, start=start,
        handover=handover,
    )
    return True


def _start_and_prove(
    role: team_launcher.RoleConfig,
    *,
    config: team_launcher.ProjectConfig,
    pane_state_dir: Path,
    runner: Callable[..., subprocess.CompletedProcess[Any]],
    start: Callable[..., int] = _default_start,
    handover: RuntimeHandover | None = None,
) -> None:
    """Start the role and confirm it is really up.

    A start's exit code says the launcher was happy, not that a session exists.
    Trusting it is how a blank pane gets reported as a success. A session is
    not enough either for a pane that registers with the board: it exists from
    the moment tmux makes it, including the 47 ms a refused pane takes to close
    (SYRD-559), so that pane is up only once the board's row names it.
    """
    result = start(role, config=config, pane_state_dir=pane_state_dir, runner=runner)
    if result != 0:
        raise RuntimeError(f"{role.role} did not come up under {team_launcher._role_cli_name(role)} (exit {result})")
    if not _session_is_live(role, runner=runner):
        raise RuntimeError(f"{role.role} reported a successful start but left no live session")
    if role_registers_runtime(role):
        await_registration(config, role, runner=runner, handover=handover or RuntimeHandover())
    # SYRD-560: up means observed up -- the declared provider, still running, still registered.
    prove_worker(config, role, runner=runner, handover=handover or RuntimeHandover())


def journal_path_for(config: team_launcher.ProjectConfig, *, config_path: Path, role_name: str) -> Path:
    return team_launcher.default_layout_output_path(config, config_path=config_path).parent / (
        f"role-runtime-{role_name}.journal.json"
    )


def _journal_role(journal: RuntimeJournal, config_path: Path, held: team_launcher.ProjectConfig | None = None):
    """The launcher's config and the journal's role, as the config says now -- or, as root, the one root held (SYRD-612)."""
    held = held if held is not None and team_launcher.root_writes_for(journal.owner_user) else None
    config = held or team_launcher.load_project_config(journal.project, config_path)
    return config, team_launcher._role_by_name(config, journal.role)


def _observe(
    journal: RuntimeJournal,
    *,
    config_path: Path,
    read_board: Callable[[], tuple[dict[str, Any], int]],
    runner: Callable[..., subprocess.CompletedProcess[Any]],
    held: team_launcher.ProjectConfig | None = None,
) -> dict[str, Any]:
    """What the board, the launcher config and the worker say right now.

    Read, one source at a time, so a source that cannot be read is recorded as
    unknown and the others are still reported. Nothing here changes anything.
    """
    observed: dict[str, Any] = {}
    try:
        document, revision = read_board()
        entry = next(
            (item for item in (document or {}).get("roles") or [] if item.get("name") == journal.role),
            None,
        )
        observed["board_revision"] = revision
        observed["board_runtime"] = (entry or {}).get("runtime")
    except Exception as exc:  # noqa: BLE001 - an unreadable board is a finding, not a crash
        observed["board_error"] = f"{type(exc).__name__}: {exc}"
    role = None
    try:
        raw = json.loads(_required_text(Path(journal.config_path), journal.owner_user))  # by descriptor (SYRD-612)
        entry = next(item for item in raw.get("roles") or [] if item.get("role") == journal.role)
        cli = entry.get("cli") if isinstance(entry.get("cli"), list) else []
        observed["launcher_runtime"] = team_launcher._command_name(str(cli[0])) if cli else None
        observed["launcher_live_commands"] = entry.get("live_commands")
        _config, role = _journal_role(journal, config_path, held)
    except (Exception, SystemExit) as exc:  # noqa: BLE001 - a descriptor refusal is a finding too
        observed["launcher_error"] = f"{type(exc).__name__}: {exc}"
    if role is not None:
        try:
            live = _session_is_live(role, runner=runner)
            observed["worker_live"] = live
            if live:
                shown = runner(
                    tmux_current_command_args(role),
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                )
                observed["worker_command"] = str(shown.stdout or "").strip() if shown.returncode == 0 else None
                # The start check itself, not a name comparison: it accepts a
                # wrapper whose process tree runs a declared command. A worker
                # it rejects, and one nothing could be read from, are not the
                # same finding, and neither is a healthy worker.
                if team_launcher.live_command_matches_role(role, runner=runner):
                    observed["worker_check"] = "passes"
                else:
                    observed["worker_check"] = "fails" if observed["worker_command"] else "unknown"
        except Exception as exc:  # noqa: BLE001
            observed["worker_error"] = f"{type(exc).__name__}: {exc}"
    return observed


def _rollback(
    journal: RuntimeJournal,
    *,
    config_path: Path,
    pane_state_dir: Path,
    client: TicketBoardWriteClient,
    runner: Callable[..., subprocess.CompletedProcess[Any]],
    start: Callable[..., int] = _default_start,
    print_func: Callable[[str], None] = print,
    read_board: Callable[[], tuple[dict[str, Any], int]] | None = None,
    handover: RuntimeHandover | None = None,
    stopped_holders: set[Holder] | None = None,
    held: team_launcher.ProjectConfig | None = None,
) -> str:
    """Undo exactly the steps that were applied: board, projection, then worker.

    Returns "" when the prior state is restored, or a description of what is
    still wrong. A partial rollback is reported rather than swallowed: a wrong
    state an operator knows about is recoverable, one they do not is not.
    """
    problems: list[str] = []
    applied = set(journal.steps_applied)
    handover = handover or RuntimeHandover()
    # Whoever the board says holds the role now -- typically the attempt being
    # undone -- read while the board still declares that attempt's runtime;
    # once the workflow is put back, its row is no longer shown.
    attempt_holder: Holder | None = None
    if "worker_stopped" in applied:
        try:
            attempt_config, attempt_role = _journal_role(journal, config_path, held)
            attempt_holder = board_holder(attempt_config, attempt_role, handover)
        except Exception:  # noqa: BLE001 - the pane's own process is still waited for
            attempt_holder = None

    def attempt(step: str, undo: Callable[[], None]) -> bool:
        try:
            undo()
        except (Exception, SystemExit) as exc:  # noqa: BLE001 - every failure must be reported, not raised
            problems.append(f"{step}: {exc}")
            print_func(f"switchyard: rollback of {step} failed: {exc}")
            return False
        return True

    # The board's declaration first, then the launcher's projection, then the
    # worker -- and each only once the one before it holds. The projection used
    # to be restored first; when the workflow undo was then refused, the config
    # named the old runtime while the board still declared the new one, and
    # the old worker's restart was refused against that mismatch. MEFP Audit
    # was left with no session at all (SYRD-485).
    workflow_restored = True
    if "workflow" in applied:
        workflow_restored = attempt(
            "workflow",
            lambda: client.configure_workflow(
                journal.previous_workflow_document,
                expected_revision=journal.applied_workflow_revision,
                dry_run=False,
            ),
        )
    def stop_here() -> str:
        # Nothing after a failed step runs, and what is left is described from
        # what the three sources actually show -- never from what was asked for.
        # The board may have been moved by another writer, and the projection
        # may never have been written at all.
        journal.rollback_problems = list(problems)
        journal.observed = (
            _observe(journal, config_path=config_path, read_board=read_board, runner=runner, held=held)
            if read_board is not None
            else {"board_error": "no board reader was available"}
        )
        journal.recovery = _recovery_for(journal, journal.observed)
        return "; ".join(problems)

    if not workflow_restored:
        # The board did not take the undo, so neither the projection nor the
        # worker is rolled back: restoring either would put them against a
        # board that may declare anything. An original worker the switch never
        # stopped is left exactly as it is.
        return stop_here()
    if "projection" in applied and not attempt("projection", lambda: _restore_projection(journal)):
        # The worker would be started from whatever the config says now, which
        # is still the switch's projection. Stop before touching it.
        return stop_here()

    restored_worker = True
    if "worker_stopped" in applied:
        # The role is down right now. Bringing it back is the whole point of the
        # rollback, so a clean report is only honest once its session is live.
        def restart_previous() -> None:
            # Unlike the forward path, this is not "replace it if it is running":
            # the journal records that it *was* running, and bringing it back is
            # the whole point of the rollback.
            config, role = _journal_role(journal, config_path, held)
            # The original session was stopped by this switch, so any session
            # under the role's name now is the attempt being undone -- live even
            # when its check said otherwise (SYRD-447). Starting "attach or
            # start" over it would call the old runtime restored while the new
            # one kept the pane.
            holders: set[Holder] = set()
            if _session_is_live(role, runner=runner):
                holders = pane_holders(role, runner=runner, handover=handover, recorded=attempt_holder)
                kill = runner(team_launcher.tmux_kill_session_args(role))
                if kill.returncode != 0:
                    raise RuntimeError(
                        f"could not stop the failed {journal.requested_runtime} attempt in "
                        f"{role.tmux_session} (exit {kill.returncode})"
                    )
            elif attempt_holder is not None and handover.live(attempt_holder):
                # The attempt's session is gone but its process is not: it
                # still holds the role, exactly as the original did (SYRD-559).
                holders = {attempt_holder}
            # And the original pane, if the switch failed because it would not
            # leave: the restored runtime registers against it just the same.
            holders |= {holder for holder in (stopped_holders or ()) if handover.live(holder)}
            session_dir = team_launcher.role_session_dir(config, role)
            if not runtime_return_records.is_own_record(role, session_dir):  # the attempt's; its own resumes
                team_launcher.clear_session_record_for_role(role, session_dir)
            runtime_return_records.put_record_back(role, session_dir, journal.conversation_record)
            await_holders_gone(
                holders, role=role, replacement=f"the restored {journal.previous_runtime}",
                handover=handover, print_func=print_func,
            )
            _start_and_prove(
                role, config=config, pane_state_dir=pane_state_dir, runner=runner, start=start,
                handover=handover,
            )

        restored_worker = attempt("worker", restart_previous)

    if restored_worker and (journal.slots or "slots" in applied):
        attempt(
            "slots",
            lambda: presentation_controller.reconnect_role_slots(
                team_launcher.load_project_config(journal.project, config_path),
                config_path=config_path,
                role_name=journal.role,
                runner=runner,
            ),
        )
    return "; ".join(problems)


def switch_role_runtime(
    config: team_launcher.ProjectConfig,
    *,
    config_path: Path,
    role_name: str,
    runtime: str,
    #: The model the role should run on the NEW runtime. None leaves whatever
    #: is configured; "" drops it, which is what a move between runtimes means
    #: for a model name that belonged to the one being left (SYRD-115).
    model: str | None = None,
    #: The effort level to run at; None keeps the role's own (SYRD-534).
    effort: str | None = None,
    compact_at: str | None = None,
    force: bool = False,
    reason: str = "",
    dry_run: bool = False,
    pane_state_dir: Path | None = None,
    environ: Mapping[str, str] = os.environ,
    runner: Callable[..., subprocess.CompletedProcess[Any]] = subprocess.run,
    client: TicketBoardWriteClient | None = None,
    workflow_reader: Callable[..., tuple[dict[str, Any], int]] | None = None,
    start: Callable[..., int] = _default_start,
    busy_check: Callable[..., bool] = _is_busy,
    print_func: Callable[[str], None] = print,
    #: How the stopped pane's board registration is handed to the new one
    #: (SYRD-559). None uses the defaults and the tenant's own board.
    handover: RuntimeHandover | None = None,
    before_change: Callable[[], None] = lambda: None,  # called once nothing refuses the switch any more (SYRD-1141)
) -> RuntimeSwitchResult:
    # Root repairing a stopped role's model needs no Director: the gate that
    # names this repair is what keeps the Director down (SYRD-593).
    operator = stopped_project_model_repair.operator_repair(environ)
    stopped_project_model_repair.refuse_root_director(operator)
    _require_director(config, {**environ, "TICKET_BOARD_CALLER_ROLE": DIRECTOR_ROLE} if operator else environ)
    if force and not reason.strip():
        raise RoleRuntimeRefusal(
            "switchyard: --force interrupts a working role, so it requires --reason describing why"
        )

    role = _role_or_refuse(config, role_name)
    left = None if operator else interrupted_switch.left_by(
        config, config_path=config_path, role_name=role_name, runner=runner)
    own = not operator and own_pane.is_own(config, role, runner=runner)
    checks, document = preflight(
        config,
        config_path=config_path,
        role_name=role_name,
        runtime=runtime,
        model=model,
        effort=effort,
        compact_at=compact_at,
        pane_state_dir=pane_state_dir,
        force=force,
        environ=environ,
        runner=runner,
        workflow_reader=workflow_reader,
        busy_check=busy_check,
        own=own,
        unfinished=left is not None,
    )
    if operator:
        stopped_project_model_repair.check_repair(config, checks, effort=effort, force=force, runner=runner)
    if checks.blockers:
        raise RoleRuntimeRefusal(
            f"switchyard: cannot switch {role_name} to {runtime}:\n  - "
            + "\n  - ".join(checks.blockers)
        )
    if checks.is_noop and left is None:
        # The role and the board agree, yet the tenant's copies of the declared
        # workflow can still name another runtime: an interrupted write, or a
        # switch made before this one wrote them all (Otto, SYRD-558). The same
        # command brings them in line with the board, with no worker restarted.
        stale = _noop_repair(config_path, document, role_name=role_name, runtime=runtime,
                             declared=checks.board_runtime is not None) if os.geteuid() else {}  # and the artifact (SYRD-899)
        if stale and not dry_run:
            from scripts.workflow_manage import apply_files

            apply_files(stale)
            for path in stale:
                team_launcher.ensure_owner_file(config, path, runner=runner)
        return RuntimeSwitchResult(
            project=config.project,
            role=role_name,
            previous_runtime=checks.current_runtime,
            previous_board_runtime=checks.board_runtime or "",
            runtime=runtime,
            configured_changed=False,
            live_session_changed=False,
            reconnected_slots=(),
            projection_repaired=tuple(str(path) for path in stale),
            projection_written=bool(stale) and not dry_run,
        )

    board = None if operator else client or TicketBoardWriteClient(
        board_url=config.board_url or DEFAULT_BOARD_URL, caller_role=DIRECTOR_ROLE
    )
    proposed = document_with_runtime(document, role=role_name, runtime=runtime)
    # The board validates the whole document, so this rejects a change the
    # launcher would happily write and the board would then refuse.
    if board is not None:
        board.configure_workflow(proposed, expected_revision=checks.workflow_revision, dry_run=True)
    if checks.board_runtime is not None and checks.board_runtime != checks.current_runtime:
        # Said before anything else, because "from codex to codex" alone reads
        # as nothing to do: the board is the half that moves (SYRD-525).
        print_func(
            f"switchyard: the board declares {role_name} as {checks.board_runtime} while the launcher "
            f"runs {checks.current_runtime}; this switch sets both to {runtime}"
        )
    for change in checks.argument_changes:
        print_func(f"switchyard: {role_name} {change}")
    if left is not None:
        print_func(f"switchyard: {role_name}'s switch to {left.requested_runtime}, interrupted at {left.started_at}, "
                   "is taken up by this one")
    print_func(f"switchyard: {runtime_return_records.after_switch(config, role, runtime)}")
    if own:
        print_func(f"switchyard: {role_name} is this command's own pane: a successor ends it once this command exits, "
                   "and starts it again")
    if dry_run:
        return RuntimeSwitchResult(
            project=config.project,
            role=role_name,
            previous_runtime=checks.current_runtime,
            previous_board_runtime=checks.board_runtime or "",
            runtime=runtime,
            configured_changed=True,
            live_session_changed=False,
            reconnected_slots=checks.visible_slots,
            forced=force and not own, reason=reason,
            argument_changes=checks.argument_changes,
            model_changed=not (checks.requested_model is None or checks.requested_model == checks.current_model),
        )

    state_dir = pane_state_dir or team_launcher.default_pane_state_dir_for_user(
        config.run_as_user or team_launcher.current_user_name(), project=config.project
    )
    journal_owner = config.run_as_user or team_launcher.current_user_name()
    journal = RuntimeJournal(
        project=config.project,
        role=role_name,
        previous_runtime=checks.current_runtime,
        requested_runtime=runtime,
        previous_workflow_revision=checks.workflow_revision,
        previous_workflow_document=copy.deepcopy(dict(document)),
        previous_config_bytes=_required_text(config_path, journal_owner),
        config_path=str(config_path), owner_user=journal_owner,
        slots=checks.visible_slots, requested_model=model, requested_effort=effort, requested_compact_at=compact_at,
        writer=interrupted_switch.writer_identity(),
        conversation_record=runtime_return_records.own_record_text(role, team_launcher.role_session_dir(config, role))
        if checks.current_runtime == runtime and not operator else "",
    )
    journal_path = journal_path_for(config, config_path=config_path, role_name=role_name)
    if operator:
        stopped_project_model_repair.make_owner_dirs(journal_path.parent, config_path, owner_user=journal.owner_user)
    before_change()
    journal.write(journal_path)

    if own:
        transaction = own_pane.hand_over(
            config, role, config_path=config_path, runtime=runtime, model=model, effort=effort, document=proposed,
            compact_at=compact_at, board=board, expected_revision=checks.workflow_revision,
            read_workflow=lambda: (workflow_reader or workflow_document)(board_url=config.board_url or DEFAULT_BOARD_URL), journal=journal, journal_path=journal_path,
            pane_state_dir=state_dir, runner=runner, print_func=print_func)
        return RuntimeSwitchResult(
            project=config.project, role=role_name, previous_runtime=checks.current_runtime,
            previous_board_runtime=checks.board_runtime or "", runtime=runtime, configured_changed=True,
            live_session_changed=True, reconnected_slots=(), journal_path=str(journal_path),
            argument_changes=checks.argument_changes, handed_over=transaction,
            model_changed=checks.requested_model not in (None, checks.current_model))

    live_changed = False
    reconnected: tuple[int, ...] = ()
    handover = handover or RuntimeHandover()
    # The board's record of who holds the role, read while it still declares
    # the runtime that holder registered under: after the workflow changes,
    # its row is hidden from the read but still counted by the refusal.
    recorded_holder = board_holder(config, team_launcher._role_by_name(config, role_name), handover)
    stopped: set[Holder] = set()
    try:
        if board is not None:  # a model-only repair leaves the declared workflow as it is
            applied = board.configure_workflow(proposed, expected_revision=checks.workflow_revision, dry_run=False)
            journal.applied_workflow_revision = int((applied or {}).get("revision") or 0)
            journal.record("workflow")
            journal.write(journal_path)

        updated = _write_runtime_projection(
            config, config_path=config_path, role_name=role_name, runtime=runtime,
            runner=runner, model=model, effort=effort, compact_at=compact_at, document=proposed,
            journal=journal, journal_path=journal_path,
        )
        journal.record("projection")
        journal.write(journal_path)

        def note_stopped() -> None:
            journal.record("worker_stopped")
            journal.write(journal_path)

        live_changed = _restart_worker(
            updated,
            role_name=role_name,
            pane_state_dir=state_dir,
            runner=runner,
            start=start,
            on_stopped=note_stopped,
            handover=handover,
            recorded_holder=recorded_holder,
            stopped=stopped,
            print_func=print_func,
        )
        if not live_changed and left is not None and "worker_stopped" in left.steps_applied:
            # Down because the interrupted switch stopped it, not because anybody wanted it down (SYRD-1086).
            note_stopped()
            _start_and_prove(team_launcher._role_by_name(updated, role_name), config=updated, pane_state_dir=state_dir,
                             runner=runner, start=start, handover=handover)
            live_changed = True
        journal.record("worker")
        journal.write(journal_path)

        # Only now: a slot reconnected into the gap between kill and start
        # attaches to nothing and parks itself again.
        if live_changed and presentation_controller.presentation_enabled(updated, config_path=config_path):
            reconnected = presentation_controller.reconnect_role_slots(
                updated, config_path=config_path, role_name=role_name, runner=runner
            )
            unbound = slot_binding_problem(updated, config_path=config_path, role_name=role_name,
                                           slots=tuple(reconnected), runner=runner)
            if unbound:  # SYRD-560: reconnected means `present list` shows it, not that a call returned
                raise RuntimeError(unbound)
            journal.record("slots")
            journal.write(journal_path)
    except (Exception, SystemExit) as exc:  # noqa: BLE001 - a half-applied switch must not look like success
        print_func(f"switchyard: {role_name} runtime switch failed: {exc}")
        read_workflow = workflow_reader or workflow_document
        remaining = _rollback(
            journal,
            config_path=config_path,
            pane_state_dir=state_dir,
            client=board,
            runner=runner,
            start=start,
            print_func=print_func,
            read_board=lambda: read_workflow(board_url=config.board_url or DEFAULT_BOARD_URL),
            handover=handover,
            stopped_holders=stopped, held=config,
        )
        if remaining:
            if not journal.rollback_problems:
                journal.rollback_problems = remaining.split("; ")
            journal.write(journal_path)
            recovery = f" {journal.recovery}" if journal.recovery else ""
            raise RoleRuntimeRefusal(
                f"switchyard: {role_name} is left between runtimes and needs an operator: {remaining}.{recovery} "
                f"The exact prior state is in {journal_path}."
            ) from exc
        stopped_project_model_repair.remove_journal(journal_path, journal.owner_user, print_func)
        raise RoleRuntimeRefusal(
            f"switchyard: {role_name} still runs {checks.current_runtime}; the switch was undone: {exc}"
        ) from exc

    stopped_project_model_repair.remove_journal(journal_path, journal.owner_user, print_func)
    return RuntimeSwitchResult(
        project=config.project,
        role=role_name,
        previous_runtime=checks.current_runtime,
        previous_board_runtime=checks.board_runtime or "",
        runtime=runtime,
        configured_changed=True,
        live_session_changed=live_changed,
        reconnected_slots=reconnected,
        forced=force, reason=reason,
        journal_path=str(journal_path),
        argument_changes=checks.argument_changes,
        model_changed=not (checks.requested_model is None or checks.requested_model == checks.current_model),
    )
