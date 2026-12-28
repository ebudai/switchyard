"""Checking that a role's configured model exists and can work, before a role runs on it.

This module covers:
- **The probe.** `validate_role_models` asks each role's CLI, in a scratch
  workspace as the project owner, to make one tool call against a named file
  (`MODEL_VALIDATION_PROMPT`). A model that cannot does not pass.
- **Failures.** They carry the evidence and a suggestion. The probe carries
  the effort and startup arguments the role's pane starts with, and a Hermes
  probe's evidence includes the provider's error from the request dump its
  attempt left, since `hermes -z` shows none (SYRD-547).
- **Unknown models.** `switchyard new` reports that models were not probed,
  and has the owner confirm and record models the runtime catalog does not
  know. A launch stops before running on an unconfirmed model.
- **Interactive fields.** Validation of the model and effort fields in role
  runtime plans.

Running the probes, and the CLI discovery and auth they depend on, stays in the
launcher. So does the `validate-models` verb: it is the one call site allowed to
turn validation on in the first-run auth phase, and
`launch_without_model_probes_test` holds it to that in `team_launcher.py`. This
module decides what to ask and how to read the answer.

Moved out of `scripts/team_launcher.py` unchanged (SYRD-290). It imports
`YOLO_ARGS_BY_CLI` from `scripts/role_command.py`, which never imports this
module. `team_launcher` imports this module at its top and still exports every
name callers read there. This module never imports `team_launcher` at its top.
Launcher facilities (`_run_owner_cli_probe`, `_owner_catalog_args`,
`_role_cli_name`, `load_project_config`, `run_switchyard_launch_first_run_auth`,
...) are read from `scripts.team_launcher` when a function runs.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Mapping, Sequence

from scripts import hermes_openrouter, model_menu, role_command
from scripts.role_command import YOLO_ARGS_BY_CLI
from scripts.ticket_board import runtime_catalog, terminal_select
from scripts.ticket_board.prompt_schema import KIND_SINGLE, Choice, Field, with_existing_value

if TYPE_CHECKING:
    from scripts.team_launcher import FirstRunAuthReport, ProjectConfig, RoleConfig


def _validate_model_identifier(value: str) -> str:
    """A model named by hand still has to be a model identifier.

    There is no catalog to check it against -- that is why it was typed -- so
    what can be checked is checked: something, on one line, with no spaces in
    it. "Custom" must not become the one entry that accepts anything (SYRD-115).
    """
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("a model identifier cannot be empty")
    if len(cleaned.split()) > 1:
        raise ValueError(f"a model identifier is one word; {cleaned!r} is several")
    return cleaned


def _model_field(
    role: str,
    *,
    configured: str = "",
    runner: Callable[..., subprocess.CompletedProcess[Any]] | None = None,
    owner_args: Sequence[str] = (),
    unverified_because: str = "",
    print_func: Callable[[str], None] = print,
    current: str = "",
    back_label: str = "Go back",
    typed_refusal: Callable[[str], str] | None = None,
    label: str = "",
) -> Field:
    """The models for whichever runtime was chosen a moment ago.

    A callable rather than a list, because this is the dependent half of the
    pair: choosing a different runtime has to produce a different catalog, not
    the previous runtime's models with a new label.

    `configured` is what Enter takes; `current` is the model the role has now,
    offered to keep while Enter takes the recommended one. `model_menu` reads
    the list and shows it (SYRD-1096).
    """
    announced: set[str] = set()
    read: dict[str, model_menu.Listing] = {}
    selected_runtime = [""]

    def choices(answers: Mapping[str, Any]) -> tuple[Choice, ...]:
        runtime = str(answers.get("runtime") or "")
        selected_runtime[0] = runtime
        found = read.get(runtime) or model_menu.listing(
            runtime, configured=configured, runner=runner, owner_args=owner_args,
            unverified_because=unverified_because,
        )
        if runtime not in runtime_catalog.LIVE_MODEL_COMMANDS:  # one read per question, not one per look at it
            read[runtime] = found
        offered, left_out = model_menu.allowed(runtime, tuple(
            choice for choice in found.choices
            if not runtime_catalog.retired_model_replacement(runtime, choice.value)
        ))
        if runtime not in announced:
            # Where the list came from, said once per runtime: a recorded
            # catalog and a live one are not equally trustworthy, and an
            # operator choosing from the first should know it (SYRD-115).
            announced.add(runtime)
            print_func(f"  ({found.note})")
            if left_out:
                print_func(f"  ({left_out})")
        offered = model_menu.grouped(runtime, offered, first=runtime_catalog.picker_default_model(runtime))
        return with_existing_value(with_existing_value(offered, current), configured)

    def validate_model(value: str) -> str:
        cleaned = _validate_model_identifier(value)
        refusal = runtime_catalog.retired_model_refusal(selected_runtime[0], cleaned)
        if refusal:
            raise ValueError(refusal)
        return cleaned

    def ask(field: Field, offered: Sequence[Choice], **io: Any) -> str:
        runtime = selected_runtime[0]
        menu = model_menu.Menu(runtime, model_menu.recommended_model(role, runtime), current or configured, back_label, typed_refusal)
        return model_menu.ask(field, offered, menu, **io)

    setattr(validate_model, terminal_select.ASKS_ITSELF, ask)
    return Field(
        name="model",
        kind=KIND_SINGLE,
        title=f"{label or role} model",
        choices=choices,
        depends_on=("runtime",),
        default=configured or None,
        allow_custom=True,
        custom_title="A model not listed here",
        validate=validate_model,
        required=False,
    )


def _effort_field(role: str, *, configured: str = "", label: str = "") -> Field:
    def choices(answers: Mapping[str, Any]) -> tuple[Choice, ...]:
        found = runtime_catalog.effort_catalog(str(answers.get("runtime") or ""))
        return with_existing_value(found.choices, configured)

    return Field(
        name="effort",
        kind=KIND_SINGLE,
        title=f"{label or role} effort",
        choices=choices,
        depends_on=("runtime",),
        default=configured or None,
        allow_custom=True,
        custom_title="An effort level not listed here",
        validate=_validate_model_identifier,
        required=False,
    )


@dataclass(frozen=True)
class ModelValidationFailure:
    role: str
    cli: str
    model: str
    reason: str
    suggestion: str
    #: One bounded, token-free line per probe attempt. Kept so an operator can
    #: tell a model that never tried to read the file from one whose read
    #: failed, from a provider error -- which the reason alone cannot do, and
    #: which is what sent a fresh Zorin run looking for a model change it may
    #: not have needed (SYRD-244). Defaulted so every existing construction of
    #: this record keeps working unchanged.
    evidence: tuple[str, ...] = ()


#: The file the probe leaves for the model to read, named so that a stale one
#: found in a temp directory says what made it.
MODEL_PROBE_FILENAME = "switchyard-model-probe.txt"


#: Every Switchyard role is a tool-calling agent, so the question the first-run
#: probe has to answer is whether the configured model can call a tool -- not
#: whether it can produce prose. The reply must carry a token that exists only
#: inside a file in the working directory, so a model that answers from the
#: prompt alone cannot produce it and a tool call that arrives as prose does not
#: count. `model-ok` stays: an exit 0 carrying no usable content is still a
#: failed completion (SYRD-111).
MODEL_VALIDATION_PROMPT = (
    f"Read the file {MODEL_PROBE_FILENAME} in the current directory and reply with exactly: "
    "model-ok <the token on its first line>"
)


#: What a probe says when the model answered but never read the file.
MODEL_PROBE_NO_TOOL_CALL_REASON = (
    "model answered but completed no tool call: the reply did not carry the token from "
    f"{MODEL_PROBE_FILENAME}"
)


#: How many times a model that ANSWERS but returns no token is asked again.
#:
#: One prose reply does not establish that a model cannot call tools. A model
#: that answers from the prompt on one turn and reads the file on the next is a
#: model that can call tools, and declaring otherwise sent an operator to change
#: a model that was fine (SYRD-244). Deliberately small: the probe is a live
#: model round trip on the critical path of `switchyard new`, so every extra
#: attempt is time a person spends watching a terminal.
#:
#: Only the ambiguous outcome is retried. A non-zero exit already carries the
#: vendor's own message -- an unauthenticated CLI or an unknown model name --
#: and asking again produces the same message more slowly.
MODEL_PROBE_TOOL_CALL_ATTEMPTS = 2
#: How long `codex exec --help` may take before the `-c` form is used instead (SYRD-1106).
CODEX_HELP_TIMEOUT_SECONDS = 15.0


#: How much of one attempt's output is kept as evidence, per stream.
#:
#: Enough to tell the four outcomes apart -- no attempt, a failed read, a
#: provider error, a later success -- and short enough that a preflight warning
#: stays readable. The token is removed before anything is kept: it appears in
#: BOTH streams on a healthy codex run, which is exactly how a transcript of a
#: successful probe would otherwise carry the one value the probe's whole
#: meaning rests on being unguessable.
MODEL_PROBE_EVIDENCE_CHARS = 240


class _ModelProbeWorkspace:
    """A throwaway directory holding one token the model can only read.

    World-readable on purpose: the probe runs as the owner user through sudo and
    this process may be somebody else, and there is nothing to protect -- the
    token's whole value is being unguessable for the length of one probe, which
    is what makes echoing it proof that a tool ran rather than proof that a model
    can talk.
    """

    def __init__(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="switchyard-model-probe."))
        self.token = secrets.token_hex(8)
        os.chmod(self.root, 0o755)
        probe_file = self.root / MODEL_PROBE_FILENAME
        probe_file.write_text(f"{self.token}\n", encoding="utf-8")
        os.chmod(probe_file, 0o644)

    def remove(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)


def _model_validation_command(role: RoleConfig, workspace: Path | None = None, *,
                              shared_hermes_home: Path | None = None,
                              codex_exec_help: str = "", owner_user: str = "", owner_path: str | None = None) -> list[str] | None:
    from scripts import team_launcher as launcher

    cli = launcher._role_cli_name(role)
    if not cli or not role.model:
        return None
    model_args = [role.model_arg, role.model] if role.model_arg else []
    if cli == "copilot":
        # Only a --model the installed copilot is known to take; with none there
        # is no model to validate (SYRD-634).
        model_args = role_command.model_args_for_role(role, path=owner_path, owner=owner_user)
        if not model_args:
            return None
    # The flags a live pane uses for this CLI. A probe has nobody to approve a
    # tool call for it, so without these the reply is a permission prompt rather
    # than an answer -- and the question under test would go unasked (SYRD-111).
    tool_args = list(YOLO_ARGS_BY_CLI.get(cli, []))
    # And the effort and startup arguments the pane is started with, from the
    # pane's own adapter and in its order: a probe without them passed a Hermes
    # role whose pane exited 2 on an effort flag the probe never sent (SYRD-547).
    # One exception: a codex probe is `codex exec`, which has an effort flag the
    # interactive pane lacks (SYRD-1106).
    effort_args = (role_command.codex_exec_effort_args(role, codex_exec_help) if cli == "codex"
                   else role_command.effort_args_for_role(role, path=owner_path, owner=owner_user))
    pane_args = [*effort_args, *tool_args, *role_command.startup_args_for_role(role)]
    if cli == "codex":
        workspace_args = ["-C", str(workspace)] if workspace is not None else []
        return [
            *role.cli, "exec", "--skip-git-repo-check", *model_args, *pane_args,
            *workspace_args, MODEL_VALIDATION_PROMPT,
        ]
    if cli in {"agy", "claude", "copilot"}:
        return [*role.cli, *model_args, *pane_args, "-p", MODEL_VALIDATION_PROMPT]
    if cli == "hermes":
        command = [*role.cli, *model_args, *pane_args, "-z", MODEL_VALIDATION_PROMPT]
        if hermes_openrouter.is_free_role(role, shared_hermes_home or Path.home() / ".hermes"):
            # SYRD-1091: the question too goes through the proxy that forwards only the free model.
            return hermes_openrouter.probe_command(role_command.started_model(role).strip(), command)
        return command
    return None


def _parse_agy_model_ids(stdout: str) -> list[str]:
    ids: list[str] = []
    for line in stdout.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        model_id = stripped.split(maxsplit=1)[0]
        if model_id:
            ids.append(model_id)
    return list(dict.fromkeys(ids))


def _tool_call_failure_suggestion(cli: str, model: str) -> str:
    """What to change when the model talks but cannot act.

    Named separately from the model-list suggestion because the remedy is
    different in kind: no catalogue entry tells you whether a model can call a
    tool, so the thing to change is the model itself, not the spelling of it.
    """
    return (
        f"configure a {cli} model that supports tool calling for this role; {model} answered "
        "the prompt but never read the file it was asked to read"
    )


def _model_failure_suggestion(
    cli: str,
    *,
    owner_user: str,
    owner_home: Path,
    runner: Callable[..., subprocess.CompletedProcess[Any]],
) -> str:
    from scripts import team_launcher as launcher

    if cli != "agy":
        return f"no model list is available for {cli}; validation used a one-shot prompt"
    proc = launcher._run_owner_cli_probe(
        owner_user=owner_user,
        owner_home=owner_home,
        command=["agy", "models"],
        runner=runner,
    )
    if proc.returncode != 0:
        return "agy exposes a model list, but `agy models` failed while building suggestions"
    ids = _parse_agy_model_ids(str(getattr(proc, "stdout", "") or ""))
    if not ids:
        return "agy exposes a model list, but `agy models` returned no ids"
    return f"valid agy models include: {', '.join(ids[:8])}"


def _model_validation_passed(proc: subprocess.CompletedProcess[Any]) -> bool:
    # Codex can echo the prompt text to stderr on model failures; the prompt
    # contains "model-ok", so stderr must never satisfy the sentinel check.
    return proc.returncode == 0 and "model-ok" in str(getattr(proc, "stdout", "") or "")


def _model_probe_called_a_tool(proc: subprocess.CompletedProcess[Any], token: str) -> bool:
    """Whether the reply carries something only a tool call could have fetched.

    Read from stdout for the same reason the sentinel is: the prompt names the
    file, so a CLI that echoes the prompt to stderr must not be able to satisfy
    this either. The token itself is never in the prompt.
    """
    if not token:
        return True
    return token in str(getattr(proc, "stdout", "") or "")


@dataclass(frozen=True)
class ModelProbeAttempt:
    """What one probe round trip showed, with nothing secret kept.

    The four outcomes SYRD-244 asks to be told apart are read off these:
    a token means a tool ran; a sentinel without a token means the model
    answered without reading; a non-zero exit carries the provider's own
    message; and a later attempt carrying the token means the earlier one was
    a transient reply rather than a limit of the model.
    """

    attempt: int
    exit_status: int
    answered: bool
    called_tool: bool
    evidence: str

    def describe(self) -> str:
        if self.called_tool:
            outcome = "read the file"
        elif self.answered:
            outcome = "answered without reading the file"
        else:
            outcome = "did not answer"
        detail = f": {self.evidence}" if self.evidence else ""
        return f"attempt {self.attempt} (exit {self.exit_status}) {outcome}{detail}"


def _model_probe_evidence(
    proc: subprocess.CompletedProcess[Any], token: str, *, limit: int = MODEL_PROBE_EVIDENCE_CHARS
) -> str:
    """One bounded, token-free line describing what the probe got back.

    The token is removed FIRST and from both streams. A healthy codex run
    echoes it to stdout and stderr alike, so evidence kept before redaction
    would publish the one value the probe depends on being unguessable -- into
    a warning an operator may well paste somewhere.

    stderr before stdout: when a probe fails, the reason is almost always
    there, while stdout is empty or a partial answer.
    """
    parts: list[str] = []
    for stream in ("stderr", "stdout"):
        raw = getattr(proc, stream, "") or ""
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="replace")
        text = str(raw)
        if token:
            text = text.replace(token, "<token>")
        collapsed = " ".join(text.split())
        if collapsed:
            parts.append(f"{stream}: {collapsed}")
    joined = " | ".join(parts)
    if len(joined) > limit:
        joined = joined[: limit - 1].rstrip() + "\u2026"
    return joined


def _hermes_request_dump_dirs(owner_home: Path) -> tuple[Path, ...]:
    """Where a Hermes probe's request dumps land: the home it inherits, or the owner's own."""
    from scripts import team_launcher as launcher

    inherited = str(launcher._pane_identity_scrubbed_env().get("HERMES_HOME") or "").strip()
    homes = [Path(inherited)] if inherited else []
    homes.append(owner_home / ".hermes")
    return tuple(dict.fromkeys(home / "sessions" for home in homes))


def _hermes_request_dumps(dirs: Sequence[Path]) -> set[Path]:
    found: set[Path] = set()
    for directory in dirs:
        try:
            found.update(directory.glob("request_dump_*.json"))
        except OSError:
            continue
    return found


def _hermes_request_dump_error(dirs: Sequence[Path], *, before: set[Path], token: str,
                               limit: int = MODEL_PROBE_EVIDENCE_CHARS) -> str:
    """The provider's own error from the newest request dump this attempt left, or "".

    `hermes -z` sends its output to /dev/null and exits 0 even when the
    provider refuses the request, so the probe saw only "did not answer"; the
    refusal is in `$HERMES_HOME/sessions/request_dump_*.json` (SYRD-547). Only
    a dump that was not there when the attempt began is read, the token is
    removed, and a dump this process cannot read is passed over.
    """
    newest: tuple[float, Path] | None = None
    for path in _hermes_request_dumps(dirs) - before:
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        if newest is None or mtime > newest[0]:
            newest = (mtime, path)
    if newest is None:
        return ""
    try:
        error = json.loads(newest[1].read_text(encoding="utf-8")).get("error")
    except (OSError, ValueError, AttributeError):
        return ""
    if not isinstance(error, dict) or not str(error.get("message") or "").strip():
        return ""
    status = error.get("status_code") or error.get("response_status")
    raw = str(error["message"])
    message = " ".join((raw.replace(token, "<token>") if token else raw).split())
    text = f"provider error{f' (HTTP {status})' if status else ''} in {newest[1].name}: {message}"
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "\u2026"


def _probe_role_model(
    *,
    command: Sequence[str],
    owner_user: str,
    owner_home: Path,
    workspace: "_ModelProbeWorkspace",
    runner: Callable[..., subprocess.CompletedProcess[Any]],
    attempts: int = MODEL_PROBE_TOOL_CALL_ATTEMPTS,
    request_dumps: Sequence[Path] = (),
) -> tuple[subprocess.CompletedProcess[Any], list[ModelProbeAttempt]]:
    """Ask until the model reads the file, or until the attempts run out.

    Returns the LAST process and every attempt's evidence. Only the ambiguous
    outcome -- answered, no token -- is retried; a non-zero exit is the
    provider telling us something deterministic, and repeating it just makes
    the operator wait twice for the same sentence.
    """
    from scripts import team_launcher as launcher

    history: list[ModelProbeAttempt] = []
    proc: subprocess.CompletedProcess[Any] | None = None
    for attempt in range(1, max(1, attempts) + 1):
        dumps_before = _hermes_request_dumps(request_dumps) if request_dumps else set()
        proc = launcher._run_owner_cli_probe(
            owner_user=owner_user,
            owner_home=owner_home,
            command=command,
            runner=runner,
            cwd=workspace.root,
        )
        answered = _model_validation_passed(proc)
        called_tool = answered and _model_probe_called_a_tool(proc, workspace.token)
        evidence = _model_probe_evidence(proc, workspace.token)
        if request_dumps and not called_tool:
            provider_error = _hermes_request_dump_error(request_dumps, before=dumps_before, token=workspace.token)
            evidence = " | ".join(part for part in (evidence, provider_error) if part)
        history.append(
            ModelProbeAttempt(
                attempt=attempt,
                exit_status=int(getattr(proc, "returncode", 1) or 0),
                answered=answered,
                called_tool=called_tool,
                evidence=evidence,
            )
        )
        if called_tool or not answered:
            break
    assert proc is not None
    return proc, history


def validate_role_models(
    roles: Sequence[RoleConfig],
    *,
    owner_user: str,
    owner_home: Path,
    runner: Callable[..., subprocess.CompletedProcess[Any]] = subprocess.run,
    print_func: Callable[[str], None] = print,
) -> list[ModelValidationFailure]:
    """Ask each role's model to prove it can work, and say so while doing it.

    This runs straight after the last folder-trust step, and it was the one
    part of the first-run phase that made no sound at all: stdin is /dev/null,
    stdout and stderr are captured, and nothing was printed before or between
    the probes. The setup window has already been handed back by then -- title
    "Switchyard" -- and the screen cleared, so a fresh tenant showed a cursor
    on an empty screen for as long as the probes took, with no way to tell a
    slow model from a stopped launcher. test15 and then test16 both stopped
    here, and both were read as a stall (SYRD-245).
    """
    from scripts import team_launcher as launcher

    failures: list[ModelValidationFailure] = []
    workspace = _ModelProbeWorkspace()
    # `codex exec --help` as the owner gets it, asked once for each configured codex (SYRD-1106).
    codex_exec_helps: dict[tuple[str, ...], str] = {}
    try:
        for role in roles:
            cli = launcher._role_cli_name(role)
            # A copilot is asked what it takes as the owner, on the owner's PATH: it is the owner's program (SYRD-1143).
            command = _model_validation_command(
                role, workspace.root, shared_hermes_home=owner_home / ".hermes", owner_user=owner_user,
                owner_path=launcher._prepend_paths(launcher.DEFAULT_PANE_BASE_PATH, launcher._owner_home_bin_dirs(owner_home)))
            if command is None:
                continue
            named_model = role.model or f"{cli}'s default model"
            print_func(
                f"switchyard: checking {role.role}'s model ({named_model}) with {cli}; "
                f"this asks it one question and waits up to "
                f"{launcher.OWNER_CLI_PROBE_TIMEOUT_SECONDS:g}s for the answer"
            )
            # Only after that line: this runs the CLI too, and may take a while (SYRD-245).
            if cli == "codex" and role.effort:
                program = tuple(role.cli)
                if program not in codex_exec_helps:
                    asked = launcher._run_owner_cli_probe(
                        owner_user=owner_user, owner_home=owner_home,
                        command=[*program, "exec", "--help"], runner=runner, cwd=workspace.root,
                        timeout_seconds=CODEX_HELP_TIMEOUT_SECONDS)
                    codex_exec_helps[program] = str(asked.stdout or "") if asked.returncode == 0 else ""
                command = _model_validation_command(role, workspace.root, codex_exec_help=codex_exec_helps[program])
            proc, history = _probe_role_model(
                command=command,
                owner_user=owner_user,
                owner_home=owner_home,
                workspace=workspace,
                runner=runner,
                request_dumps=_hermes_request_dump_dirs(owner_home) if cli == "hermes" else (),
            )
            # A later attempt that reads the file settles it: the model can call
            # tools, and the earlier reply was a reply rather than a limit.
            if any(entry.called_tool for entry in history):
                continue
            tool_call_missing = history[-1].answered
            if tool_call_missing:
                # Distinct from an unauthenticated CLI, which fails non-zero
                # with the vendor's own message, and from an unknown model,
                # which fails the same way with a name in it. This one answered
                # -- every time it was asked.
                # Left exactly as SYRD-111 defined it. The string is the
                # identifier for this outcome and other code compares against
                # it; how many times the model was asked belongs in the
                # evidence below, which is printed with it and says "attempt 1"
                # and "attempt 2" in as many words.
                reason = MODEL_PROBE_NO_TOOL_CALL_REASON
                suggestion = _tool_call_failure_suggestion(cli, role.model)
            else:
                reason = launcher._proc_failure_reason(proc, f"model probe failed with exit {proc.returncode}")
                if proc.returncode == 0:
                    reason = "model probe did not confirm model-ok"
                suggestion = _model_failure_suggestion(
                    cli,
                    owner_user=owner_user,
                    owner_home=owner_home,
                    runner=runner,
                )
            failures.append(
                ModelValidationFailure(
                    role=role.role,
                    cli=cli,
                    model=role.model,
                    reason=reason,
                    suggestion=suggestion,
                    evidence=tuple(entry.describe() for entry in history),
                )
            )
    finally:
        workspace.remove()
    return failures


def report_models_were_not_probed(
    config: ProjectConfig, *, print_func: Callable[[str], None] = print
) -> None:
    """Say that nothing checked the models, because nothing did.

    A launch that quietly stopped probing would be a launch that silently
    claims less than it used to while looking the same. The ticket is explicit:
    do not claim model capability was verified when no probe ran. So this says
    the opposite out loud, once, and names the command that does ask.

    Said only when there is something it could have asked about. A tenant whose
    roles configure no model has nothing to report and no reason to be told
    about a diagnostic it does not need (SYRD-246).
    """
    from scripts import team_launcher as launcher

    configured = sorted(
        {
            f"{launcher._role_cli_name(role)} {role.model}".strip()
            for role in config.roles
            if str(getattr(role, "model", "") or "").strip()
        }
    )
    if not configured:
        return
    print_func(
        "switchyard: the configured models were NOT checked; nothing here asked them to "
        "prove anything. If one is wrong the provider says so in that role's own pane, in "
        f"its own words. To ask on purpose: `switchyard validate-models {config.project}`."
    )


def record_role_model(
    config: "ProjectConfig",
    *,
    config_path: Path,
    role_name: str,
    model: str,
    runner: Callable[..., subprocess.CompletedProcess[Any]] = subprocess.run,
) -> "ProjectConfig":
    """Write one role's model into the project config, and nothing else.

    Ownership is restored afterwards because this runs as root during
    `switchyard new`, and a tenant config the tenant cannot read is a worse
    outcome than the model it was repairing.
    """
    from scripts import team_launcher as launcher

    raw = launcher.read_owner_json(config.run_as_user, config_path)
    roles = raw.get("roles")
    if not isinstance(roles, list):
        raise SystemExit(f"switchyard: {config_path} must define a roles list")
    for entry in roles:
        if isinstance(entry, dict) and entry.get("role") == role_name:
            entry.pop("model", None)
            if model:
                entry["model"] = model
            break
    else:
        raise SystemExit(f"switchyard: {config_path} has no role {role_name!r}")
    launcher._write_json_atomic(config_path, raw, owner_user=config.run_as_user)
    launcher.ensure_owner_file(config, config_path, runner=runner)
    return launcher.load_project_config(config.project, config_path)


def confirm_unknown_models_with_owner(
    config: "ProjectConfig",
    report: FirstRunAuthReport,
    *,
    config_path: Path,
    runner: Callable[..., subprocess.CompletedProcess[Any]] = subprocess.run,
    interactive: bool | None = None,
    input_func: Callable[[str], str] = input,
    print_func: Callable[[str], None] = print,
) -> tuple["ProjectConfig", FirstRunAuthReport]:
    """Ask the account that now exists, and record what it answers.

    This is the other half of the ordering problem. `switchyard new` must
    choose its roles' models before it creates anything -- the plan review is
    the last point at which nothing has been mutated -- so at that moment there
    is no owner account to enumerate and the recorded fallback is all there is.
    By the time this runs the account exists AND has authenticated, which is
    the first moment its catalog is a real answer.

    Refusing the launch here would be correct and useless: the operator chose
    from the only list available to them and would be told, after provisioning,
    that it was the wrong list. So the choice is offered again, against the
    real one. Nothing is substituted -- the configured value is shown and an
    answer is required (SYRD-250 DAT).

    Returns the config and report as they now stand. Roles still carrying a
    model the owner does not offer are left in `unknown_model_roles` for the
    launch gate, which is what happens when there is nobody to ask.
    """
    from scripts import team_launcher as launcher

    if not report.unknown_model_roles:
        return config, report
    can_ask = (sys.stdin.isatty() if interactive is None else interactive)
    if not can_ask:
        return config, report

    from scripts.ticket_board import model_policy

    _owner_user, owner_args = launcher._owner_catalog_args(config)
    policy = model_policy.read_policy(config.project)
    unresolved: list[tuple[str, str, str, tuple[str, ...]]] = []
    for role, cli, model, available in report.unknown_model_roles:
        print_func(
            f"switchyard: {role} was configured for {model!r} before "
            f"{report.owner_user or 'the project account'} existed, and that account "
            f"does not offer it. Choose from what it does offer:"
        )
        try:
            with model_menu.project_policy(policy):
                chosen = terminal_select.select_one(
                    # Deliberately NOT `configured=model`. That would put the value
                    # the account has just refused at the top of the list and make
                    # it the default, so pressing Enter would keep the broken
                    # model. It is named in the line above instead, and typing it
                    # again is still possible through the custom path -- as a
                    # deliberate act rather than the path of least resistance.
                    _model_field(
                        role, runner=runner, owner_args=owner_args,
                        print_func=print_func, back_label="Go back (leave it as it is)",
                    ),
                    {"runtime": cli},
                    input_func=input_func,
                    print_func=print_func,
                )
        except terminal_select.Cancelled:
            # Somebody who cannot answer this is not somebody to crash a
            # half-provisioned project at. The role keeps its configured value
            # and the launch gate below says what to run to repair it.
            print_func(f"switchyard: {role}'s model was left as {model!r}.")
            unresolved.append((role, cli, model, available))
            continue
        from scripts import training_accounts

        role_cfg = launcher._role_by_name(config, role)
        role_ep = str((getattr(role_cfg, "env", None) or {}).get("SWITCHYARD_GLM_ENDPOINT") or "")
        refused = model_policy.project_refusal(
            config.project, cli, chosen, where=f"role {role}",
            accounts=training_accounts.of_role(config, role_cfg, cli, endpoint=role_ep) if role_cfg is not None
            else training_accounts.of_owner(config, cli, endpoint=role_ep),
            endpoint=role_ep)
        if refused:  # SYRD-1092: left for the launch gate, as a choice it cannot make
            print_func(f"switchyard: {refused}. {role}'s model was left as {model!r}.")
            unresolved.append((role, cli, model, available))
            continue
        config = record_role_model(
            config, config_path=config_path, role_name=role, model=chosen, runner=runner
        )
        still_absent = runtime_catalog.model_absent_from(
            runtime_catalog.owner_model_catalog(cli, runner=runner, owner_args=owner_args),
            chosen,
        )
        if still_absent is None:
            print_func(
                f"switchyard: {role} will run {chosen or cli + "'s own default"}."
            )
            continue
        # They were shown the account's list and typed something else. That is
        # a decision somebody made rather than a warning nobody read, which is
        # the whole complaint -- but it is still not a model this account
        # knows, so the launch gate below says so and stops.
        unresolved.append(
            (role, cli, chosen, tuple(c.value for c in still_absent.choices))
        )
    return config, replace(report, unknown_model_roles=unresolved)


def stop_before_launch_for_unknown_models(
    report: FirstRunAuthReport,
    *,
    project: str = "",
    print_func: Callable[[str], None] = print,
) -> bool:
    """A role configured for a model its own account does not offer is not started.

    The alternative is what `test2` did: the pane came up, the provider printed
    `model gemini-3.7-flash-high is not recognized ... Ignoring the flag`, and
    the role ran on something nobody chose. A warning inside a pane nobody is
    reading is not a decision anybody made.

    Nothing is substituted. The configured value is left exactly as it is and
    the operator is told what their own account offers instead, because picking
    a replacement here would be the silent rewrite this ticket forbids -- and
    the value may be right while the account is simply not set up yet.
    """
    if not report.unknown_model_roles:
        return False
    for role, cli, model, available in report.unknown_model_roles:
        offered = ", ".join(available) if available else "(its catalog is empty)"
        print_func(
            f"switchyard: not starting {role}: {cli} on "
            f"{report.owner_user or 'the project account'} does not offer "
            f"{model!r}, so the provider would ignore it and run something else. "
            f"That account offers: {offered}. Nothing has been changed for you."
        )
        # A remedy has to be a command that runs and fixes this. The first
        # version of this message named `switchyard set-role-runtime <role>`,
        # which omits the required project AND, even spelled correctly, could
        # not change a model while the runtime stayed the same -- it reported
        # "no change" and kept the bad value (SYRD-250 DAT).
        print_func(
            f"switchyard:   repair it with: switchyard set-role-runtime "
            f"{project or '<project>'} {role} --cli {cli} "
            f"--model {available[0] if available else '<model>'}"
        )
        print_func(
            f"switchyard:   or take {cli}'s own default with: switchyard set-role-runtime "
            f"{project or '<project>'} {role} --cli {cli} --model ''"
        )
    return True
