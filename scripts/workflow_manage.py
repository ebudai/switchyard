from __future__ import annotations
import argparse
import copy
import http.client
import json
import os
import subprocess
import sys
from pathlib import Path
import tempfile
import urllib.error
import urllib.request

if __name__ == "__main__":
    # Run by filename, only scripts/ is on the path and every import below
    # fails (SYRD-253). The release root is what the `switchyard` entry point
    # puts there too.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.ticket_board.workflow_config import validate
from scripts.ticket_board.write_client import TicketBoardWriteClient
from scripts.workflow_launcher import (
    board_unit_role_account_gap,
    prepare_role,
    projection_files,
)


def atomic(path: Path, content: str, *, owner_user: str = "") -> None:
    """Replace `path` whole. As root for `owner_user`, by descriptor from the owner's root, the owner's file with the
    mode it had (0600 when new, as `mkstemp` made it): never through a link at it or above it (SYRD-612)."""
    from scripts import owner_writes

    if owner_writes.root_writes_for(owner_user):
        owner_writes.write_owner_file(owner_user, path, content)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix="." + path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(content)
        if path.exists():
            os.chmod(name, path.stat().st_mode & 0o777)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def prior_text(path: Path, owner_user: str = "") -> str | None:
    """What is at `path` now, or None: as root for `owner_user`, read by descriptor -- a link at it or above it
    refused, never read through -- and otherwise read as before (SYRD-612)."""
    from scripts import owner_writes

    if owner_writes.root_writes_for(owner_user):
        raw = owner_writes.read_owner_bytes(owner_user, path)
        return None if raw is None else raw.decode("utf-8")
    return path.read_text() if path.exists() else None


def remove(path: Path, owner_user: str = "") -> None:
    """Take away what is at `path`: as root for `owner_user`, the entry, by descriptor; otherwise as before."""
    from scripts import owner_writes

    if owner_writes.root_writes_for(owner_user):
        owner_writes.remove_root_record(owner_user, path)
    else:
        path.unlink(missing_ok=True)


def apply_files(files: dict[Path, str], *, owner_user: str = "") -> None:
    prior = {p: prior_text(p, owner_user) for p in files}
    try:
        for path, content in files.items():
            atomic(path, content, owner_user=owner_user)
    except Exception:
        for path, content in prior.items():
            if content is None:
                remove(path, owner_user)
            else:
                atomic(path, content, owner_user=owner_user)
        raise


def undeclared(parser: argparse.ArgumentParser) -> str:
    """The refusal for a board that runs no declared workflow, naming the step that gives it one (SYRD-860).

    A tenant provisioned before `switchyard new` declared one keeps its workflow as table rows; every composer
    needs a document to compose onto."""
    project = getattr(parser, "switchyard_project", "") or "<project>"
    return (f"this board has no declared workflow, so there is nothing to compose onto: adopt one first. "
            f"`switchyard adopt-workflow {project}` shows the document composed from the project's plan, "
            f"`pkexec switchyard adopt-workflow {project} --apply` records it, "
            f"`pkexec switchyard migrate-workflow {project} --apply` hands it to the Director, and "
            f"`switchyard finish-upgrade {project}`, run from the Director's pane, installs it on the board")


def _role_named(current: dict, name: str, parser: argparse.ArgumentParser) -> dict:
    document = current.get("document")
    if not document:
        parser.error(undeclared(parser))
    for role in document["roles"]:
        if role.get("name") == name:
            return role
    known = ", ".join(sorted(r.get("name", "") for r in document["roles"]))
    parser.error(f"unknown role: {name} (configured roles: {known})")


def _requested_prompt(args, parser: argparse.ArgumentParser) -> str:
    if args.prompt is not None and args.prompt_file is not None:
        parser.error("give --prompt or --prompt-file, not both")
    if args.prompt is not None:
        text = args.prompt
    elif args.prompt_file is not None:
        text = (
            sys.stdin.read()
            if str(args.prompt_file) == "-"
            else args.prompt_file.read_text(encoding="utf-8")
        )
    else:
        parser.error("set-role-prompt requires --prompt or --prompt-file")
    if not text.strip():
        parser.error("onboarding prompt is empty; use clear-role-prompt to remove one")
    return text


def _document_with_role_prompt(current: dict, args, parser: argparse.ArgumentParser) -> dict:
    if not args.role:
        parser.error(f"{args.operation} requires --role")
    document = copy.deepcopy(current["document"]) if current.get("document") else None
    if document is None:
        parser.error(undeclared(parser))
    _role_named({"document": document}, args.role, parser)
    for role in document["roles"]:
        if role.get("name") != args.role:
            continue
        if args.operation == "clear-role-prompt":
            # Absent, not empty: the schema treats an empty prompt as invalid so that
            # "set" and "clear" cannot be confused when the document is read back.
            role.pop("onboarding_prompt", None)
        else:
            role["onboarding_prompt"] = _requested_prompt(args, parser)
    return validate(document)


def _document_with_design_stage(current: dict, parser: argparse.ArgumentParser) -> dict:
    from scripts.ticket_board.design_stage import designer_unreachable, with_design_stage

    if not current.get("document"):
        parser.error(undeclared(parser))
    try:
        document = with_design_stage(current["document"])
    except ValueError as exc:
        parser.error(str(exc))
    if designer_unreachable(document):
        print(
            "workflow: the designer has no pane, so the board cannot notify or remind it; the design "
            "stage is declared silent and the Director tells the designer when work is waiting.",
            file=sys.stderr,
        )
    return document


def _document_with_router(current: dict, args: argparse.Namespace, parser: argparse.ArgumentParser) -> dict:
    """SYRD-599: the tenant's own document with Router turned on or off."""
    from scripts.ticket_board.router_setup import with_router, without_router

    if not current.get("document"):
        parser.error(undeclared(parser))
    try:
        if args.operation == "disable-router":
            if args.model or args.effort:
                parser.error("--model and --effort choose Router's when it is enabled")
            return without_router(current["document"])
        if not args.runtime:
            parser.error("enable-router requires --runtime")
        return with_router(current["document"], runtime=args.runtime, template_role=args.template_role)
    except ValueError as exc:
        parser.error(str(exc))


def _document_with_detective(current: dict, args: argparse.Namespace, parser: argparse.ArgumentParser) -> dict:
    """SYRD-1231: the tenant's own document with the Detective turned on or off."""
    from scripts.ticket_board.detective_setup import DETECTIVE_DEFAULT_RUNTIME, with_detective, without_detective

    if not current.get("document"):
        parser.error(undeclared(parser))
    try:
        if args.operation == "disable-detective":
            if args.runtime or args.model or args.effort:
                parser.error("--runtime, --model and --effort choose the Detective's when it is enabled")
            return without_detective(current["document"])
        args.runtime = args.runtime or DETECTIVE_DEFAULT_RUNTIME
        return with_detective(current["document"], runtime=args.runtime, template_role=args.template_role)
    except ValueError as exc:
        parser.error(str(exc))


def _with_router_settings(files: dict, args: argparse.Namespace, parser: argparse.ArgumentParser) -> dict:
    """SYRD-779: Router's launcher entry with Router's own model and effort -- those named, else Haiku 5.5 at high on
    claude, else none, so the runtime's own default applies -- never the template role's. SYRD-1231: the Detective's likewise,
    Sonnet 5.6 at high on claude."""
    from scripts.ticket_board.batch_detective import ROLE as DETECTIVE_ROLE
    from scripts.ticket_board.detective_setup import detective_launcher_settings
    from scripts.ticket_board.router_role import ROUTER_ROLE
    from scripts.ticket_board.router_setup import router_launcher_settings
    from scripts.ticket_board.runtime_catalog import runtime_takes_effort

    if args.effort and not runtime_takes_effort(args.runtime):
        parser.error(f"--effort: {args.runtime} takes no effort level")
    try:
        role_name, defaults = (DETECTIVE_ROLE, detective_launcher_settings) if args.operation == "enable-detective" \
            else (ROUTER_ROLE, router_launcher_settings)
        settings = defaults(args.runtime, model=args.model or "", effort=args.effort or "")
    except ValueError as exc:
        parser.error(str(exc))
    payload = json.loads(files[args.config])
    entry = next((role for role in payload.get("roles", []) if role.get("role") == role_name), None)
    if entry is None:
        parser.error(f"{args.config} has no projected {role_name} role")
    for key, value in settings.items():
        entry.pop(key, None)
        if value:
            entry[key] = value
    return {**files, args.config: json.dumps(payload, indent=2, sort_keys=True) + "\n"}


def _with_optional_role_settings(
    files: dict,
    args: argparse.Namespace,
    parser: argparse.ArgumentParser,
    *,
    role_name: str,
    resolve_settings=None,
    error_prefix: str = "",
) -> dict:
    """SYRD-1030, SYRD-1062: apply `workflow_launcher.role_entry_settings` to a newly enabled or re-enabled optional
    role (Librarian, Researcher, Designer, or Planner) so it never inherits a model or effort from a template or
    retired entry running another CLI."""
    from scripts.workflow_launcher import _tenant_json, role_entry_settings

    before = _tenant_json(Path(args.config), "") or {}
    payload = json.loads(files[args.config])
    entry = next((role for role in payload.get("roles", []) if role.get("role") == role_name), None)
    if entry is None:
        parser.error(f"{args.config} has no projected {role_name} role")
    spec = next((r for r in (payload.get("workflow") or {}).get("roles", []) if r.get("name") == role_name), {})
    retired_roles = before.get("retired_workflow_roles") or {}
    template_name = spec.get("template_role")
    template = next((r for r in before.get("roles", []) if r.get("role") == template_name), None)
    if template is None and template_name:
        template = retired_roles.get(template_name)
    retired_entry = retired_roles.get(role_name)
    try:
        settings = (
            resolve_settings(retired_entry, template)
            if resolve_settings is not None
            else role_entry_settings(args.runtime, retired=retired_entry, template=template)
        )
    except ValueError as exc:
        parser.error(f"{error_prefix}{exc}")
    if not settings:
        return files
    for key, value in settings.items():
        entry.pop(key, None)
        if value:
            entry[key] = value
    return {**files, args.config: json.dumps(payload, indent=2, sort_keys=True) + "\n"}


def _with_researcher_settings(files: dict, args: argparse.Namespace, parser: argparse.ArgumentParser) -> dict:
    """SYRD-889/1034/1062: a new Researcher's launcher entry with its own model (named, or Gemini Neon Low on agy),
    or its template's only when the template runs the same CLI."""
    from scripts.research_onboarding import researcher_entry_settings
    from scripts.ticket_board.research_stage import RESEARCHER_ROLE

    return _with_optional_role_settings(
        files, args, parser, role_name=RESEARCHER_ROLE, error_prefix="--model: ",
        resolve_settings=lambda retired, template: researcher_entry_settings(
            args.runtime, model=args.model or "", retired=retired, template=template),
    )


def _with_planner_settings(files: dict, args: argparse.Namespace, parser: argparse.ArgumentParser) -> dict:
    """SYRD-1030/1062: a dedicated Planner's launcher entry with its own model and effort, or its template's only when
    the template runs the same CLI."""
    from scripts.plan_onboarding import planner_entry_settings
    from scripts.ticket_board.plan_gate import PLANNER_ROLE

    return _with_optional_role_settings(
        files, args, parser, role_name=PLANNER_ROLE,
        resolve_settings=lambda retired, template: planner_entry_settings(
            args.runtime, model=args.model or "", effort=args.effort or "", retired=retired, template=template),
    )


def _document_with_designer_implementation(current: dict, args: argparse.Namespace,
                                           parser: argparse.ArgumentParser) -> dict:
    """SYRD-678: the tenant's own document with its designer also an Implementation owner."""
    from scripts.ticket_board.designer_implementation import with_designer_implementation

    if not current.get("document"):
        parser.error(undeclared(parser))
    try:
        return with_designer_implementation(current["document"], routing_flag=args.routing_flag)
    except ValueError as exc:
        parser.error(str(exc))


def _document_with_documentation_gate(current: dict, args: argparse.Namespace, parser: argparse.ArgumentParser) -> dict:
    """SYRD-624: the tenant's own document with the documentation gate on (Librarian or Director) or off."""
    from scripts.ticket_board.documentation_gate import (
        free_visible_slot, with_documentation_gate, without_documentation_gate)

    if not current.get("document"):
        parser.error(undeclared(parser))
    try:
        if args.operation == "disable-documentation-gate":
            return without_documentation_gate(current["document"])
        librarian = {"runtime": args.runtime, "template_role": args.template_role} if args.runtime else None
        if args.template_role and not args.runtime:
            parser.error("--template-role chooses the Librarian's model, so it needs --runtime for the Librarian")
        if librarian is not None:
            # The window's next free display slot, or the background when all six are taken (SYRD-781).
            librarian["slot"] = free_visible_slot(current["document"])
            print(f"workflow: the Librarian takes display slot {librarian['slot']}; it appears in the project "
                  "window once the window is relaunched (as add-role --relayout's new slots do)"
                  if librarian["slot"] is not None else
                  "workflow: all six display slots are taken, so the Librarian runs in the background; "
                  "`switchyard attach <project> librarian` shows it", file=sys.stderr)
        return with_documentation_gate(current["document"], librarian=librarian)
    except ValueError as exc:
        parser.error(str(exc))


def _document_with_research_stage(current: dict, args: argparse.Namespace, parser: argparse.ArgumentParser) -> dict:
    """SYRD-842: the tenant's own document with the research stage on (an existing role, or a new Researcher) or off."""
    from scripts.ticket_board.documentation_gate import free_visible_slot
    from scripts.ticket_board.research_stage import (
        DEFAULT_DIRECTORY, RESEARCHER_DEFAULT_RUNTIME, with_research_stage, without_research_stage)

    if not current.get("document"):
        parser.error(undeclared(parser))
    try:
        if args.operation == "disable-research-stage":
            if args.role or args.runtime or args.template_role or args.research_directory or args.model:
                parser.error("disable-research-stage takes no --role, --runtime, --template-role, --model or "
                             "--research-directory")
            return without_research_stage(current["document"])
        if args.role and (args.runtime or args.model):
            parser.error("enable-research-stage takes --role <an existing role>, or a new Researcher's --runtime "
                         "and --model, not both")
        if args.template_role and not args.runtime:
            parser.error("--template-role chooses the launcher entry a new Researcher on a runtime you name starts "
                         "from, so it needs --runtime")
        researcher = None
        if not args.role:
            # A new Researcher. Without --runtime, the default one: agy on Gemini Neon (Low) (SYRD-1034).
            args.runtime = args.runtime or RESEARCHER_DEFAULT_RUNTIME
            if args.model:
                from scripts.ticket_board.runtime_catalog import retired_model_refusal

                refusal = retired_model_refusal(args.runtime, args.model)
                if refusal:
                    parser.error(f"--model: {refusal}")
            researcher = {"runtime": args.runtime, "template_role": args.template_role,
                          # The window's next free display slot, or the background when all six are taken.
                          "slot": free_visible_slot(current["document"])}
            print(f"workflow: the Researcher takes display slot {researcher['slot']}; it appears in the project "
                  "window once the window is relaunched (as add-role --relayout's new slots do)"
                  if researcher["slot"] is not None else
                  "workflow: all six display slots are taken, so the Researcher runs in the background; "
                  "`switchyard attach <project> researcher` shows it", file=sys.stderr)
        return with_research_stage(current["document"], role=args.role or None, researcher=researcher,
                                   directory=args.research_directory or DEFAULT_DIRECTORY)
    except ValueError as exc:
        parser.error(str(exc))


def _document_with_plan_gate(current: dict, args: argparse.Namespace, parser: argparse.ArgumentParser) -> dict:
    """SYRD-843, SYRD-1030: the tenant's own document with the plan gate on (an existing owner, a new Designer, or a
    dedicated Planner) or off."""
    from scripts.ticket_board.documentation_gate import free_visible_slot
    from scripts.ticket_board.plan_gate import (DEFAULT_DECISION_LOG, DEFAULT_FILE, DEFAULT_MAX_LINES, PLANNER_ROLE,
                                                with_plan_gate, without_plan_gate)

    if not current.get("document"):
        parser.error(undeclared(parser))
    try:
        if args.operation == "disable-plan-gate":
            if (args.owner or args.runtime or args.model or args.effort or args.template_role
                    or args.plan_file or args.decision_log or args.max_lines):
                parser.error("disable-plan-gate takes no owner, runtime, model, effort or plan settings")
            return without_plan_gate(current["document"])
        owner_arg = (args.owner or "").strip().lower()
        if owner_arg == PLANNER_ROLE and args.runtime:
            if args.model:
                from scripts.ticket_board.runtime_catalog import retired_model_refusal

                refusal = retired_model_refusal(args.runtime, args.model)
                if refusal:
                    parser.error(f"--model: {refusal}")
            if args.effort:
                from scripts.ticket_board.runtime_catalog import runtime_takes_effort

                if not runtime_takes_effort(args.runtime):
                    parser.error(f"--effort: {args.runtime} takes no effort level")
            planner = {"runtime": args.runtime, "template_role": args.template_role,
                       "slot": free_visible_slot(current["document"])}
            print(f"workflow: the Planner takes display slot {planner['slot']}; it appears in the project window "
                  "once the window is relaunched" if planner["slot"] is not None else
                  "workflow: all six display slots are taken, so the Planner runs in the background; "
                  f"`switchyard attach <project> {PLANNER_ROLE}` shows it", file=sys.stderr)
            return with_plan_gate(current["document"], planner=planner,
                                  plan_file=args.plan_file or DEFAULT_FILE,
                                  decision_log=args.decision_log or DEFAULT_DECISION_LOG,
                                  max_lines=args.max_lines or DEFAULT_MAX_LINES)
        if owner_arg == PLANNER_ROLE and not args.runtime:
            active_planner = any(r.get("name") == PLANNER_ROLE and r.get("active")
                                 for r in current["document"].get("roles") or [])
            if not active_planner:
                parser.error(f"enable-plan-gate --owner {PLANNER_ROLE} needs --runtime <cli> to declare a Planner")
        if bool(owner_arg) == bool(args.runtime):
            parser.error("enable-plan-gate needs --owner <an existing role>, --runtime <cli> for a new Designer, "
                         f"or --owner {PLANNER_ROLE} --runtime <cli> for a Planner")
        if args.template_role and not args.runtime:
            parser.error("--template-role chooses a new Designer's or Planner's model, so it needs --runtime")
        if args.model or args.effort:
            parser.error(f"--model and --effort are for --owner {PLANNER_ROLE} --runtime <cli>")
        designer = None
        if args.runtime:
            designer = {"runtime": args.runtime, "template_role": args.template_role,
                        "slot": free_visible_slot(current["document"])}
            print(f"workflow: the Designer takes display slot {designer['slot']}; it appears in the project window "
                  "once the window is relaunched" if designer["slot"] is not None else
                  "workflow: all six display slots are taken, so the Designer runs in the background; "
                  "`switchyard attach <project> designer` shows it", file=sys.stderr)
        return with_plan_gate(current["document"], owner=owner_arg or None, designer=designer,
                              plan_file=args.plan_file or DEFAULT_FILE, decision_log=args.decision_log or DEFAULT_DECISION_LOG,
                              max_lines=args.max_lines or DEFAULT_MAX_LINES)
    except ValueError as exc:
        parser.error(str(exc))


def _document_with_publisher(current: dict, args: argparse.Namespace, parser: argparse.ArgumentParser) -> dict:
    """SYRD-625: the tenant's own document with the Publisher's publication stage after Audit, or without it."""
    from scripts.ticket_board.publisher_stage import with_publisher, without_publisher

    if not current.get("document"):
        parser.error(undeclared(parser))
    try:
        if args.operation == "disable-publisher":
            return without_publisher(current["document"])
        return with_publisher(current["document"])
    except ValueError as exc:
        parser.error(str(exc))


def _project_dir_for(config_path: Path, document: dict) -> Path | None:
    """Where this tenant's project lives, from the artifact the projection already knows."""
    project = document.get("project")
    if not project:
        return None
    artifact_path = config_path.parent.parent / f"{project}.project.json"
    try:
        repository = json.loads(artifact_path.read_text())["project"]["repository"]
    except (OSError, json.JSONDecodeError, KeyError, TypeError):
        return None
    return Path(repository)


def _hand_projection_to_tenant(config_path: Path, *extra: Path) -> None:
    """Give the projection back to the tenant when this write ran privileged.

    `switchyard upgrade` re-executes as root, so a migration applied from there would
    otherwise leave root-owned controls the tenant cannot rewrite. Provisioning already
    has the handover; this reuses it rather than inventing a second one, and names any
    extra paths -- the rollback journal -- that its fixed projection set does not cover.
    It is a no-op for an ordinary unprivileged write, where the files are the tenant's.
    """
    if os.geteuid() != 0:
        return
    from scripts import team_launcher as launcher
    from scripts.workflow_launcher import assign_projection_owner

    raw = json.loads(config_path.read_text())
    project = raw.get("project")
    if not project:
        return
    config = launcher.load_project_config(project, config_path)
    assign_projection_owner(config, config_path, runner=subprocess.run)
    # The rollback journal is part of the tenant's recovery path, so it must be theirs
    # too. assign_projection_owner enumerates a fixed projection set and deliberately
    # does not sweep the directory, so the journal has to be named explicitly.
    for path in extra:
        if path.exists():
            launcher.ensure_owner_file(config, path, runner=subprocess.run)


def _report_roles_root_lacks(config_path: Path, previous: dict | None, desired: dict) -> list[str]:
    """Name the operator's step when this write added roles (SYRD-562).

    Upgrade and recovery read root's own record of the declared workflow, not
    the board's, and the tenant cannot write it. A role added here is therefore
    absent from root's record until an operator reviews it; say which, and the
    exact preview that adds only that role.
    """
    held = {r.get("name") for r in (previous or {}).get("roles") or []}
    added = [r["name"] for r in desired.get("roles") or [] if r.get("name") and r["name"] not in held]
    if previous is None or not added:
        return []
    slug = _project_slug(config_path)
    print(
        f"workflow: added role(s) {', '.join(added)}. Root's record of {slug}'s declared workflow, "
        "which upgrade and recovery read, does not have them until an operator reviews and records "
        "them; the preview of each: "
        + "; ".join(f"`pkexec switchyard adopt-workflow {slug} --add-role {name}`" for name in added),
        file=sys.stderr,
    )
    return added


PHASE_ONE_BOARD_REQUIRED = "board predates the phase-one schema"


def _board_predates_phase_one(board_url: str, cfg: dict, expected_revision: int) -> bool:
    """Whether the running board rejects the phase-one schema.

    Asked with a dry run, so nothing is written to a board that cannot accept it. Only a
    schema rejection counts: any other failure is a real error and must surface.
    """
    try:
        TicketBoardWriteClient(board_url=board_url).configure_workflow(
            cfg, expected_revision=expected_revision, dry_run=True
        )
    except Exception as exc:
        message = str(exc).lower()
        return (
            "unknown workflow configuration field" in message
            or "unknown role field" in message
        )
    return False


def assert_projection_writable(files: dict[Path, str]) -> None:
    """Refuse before the board write if any projected file cannot be replaced.

    The board commits first, so a projection that fails afterwards leaves the
    board ahead of the files. Everything the projection writes must therefore be
    tenant-owned; anything root installs -- the generated systemd unit -- is
    deliberately not part of it.
    """
    for path in files:
        parent = path.parent
        while not parent.exists():
            parent = parent.parent
        if not os.access(parent, os.W_OK) or (
            path.exists() and not os.access(path, os.W_OK)
        ):
            # A provision finished by resume-provision left it root's; the remedy is one narrow step (SYRD-676).
            raise PermissionError(
                f"projection path is not writable: {path}. If root owns it, an operator gives the projection "
                f"back with `sudo switchyard upgrade {_project_slug(next(iter(files)))} --only workflow-projection`; "
                "nothing was written"
            )


def _project_slug(config_path: Path) -> str:
    try:
        return str(json.loads(config_path.read_text()).get("project") or "").strip() or "<project>"
    except (OSError, ValueError):
        return "<project>"


def _pending_board_unit_roles(config_path: Path) -> list[str]:
    """Roles the generated board unit cannot resolve yet, if this is a generated project."""
    plan_path = config_path.parent / "plan.json"
    try:
        plan = json.loads(plan_path.read_text())
    except (OSError, ValueError):
        return []
    return board_unit_role_account_gap(plan, config_path.parent)


def _reconcile_projection(config_path: Path, document: dict) -> bool:
    """Rewrite the projection when it does not match the board's document.

    configure_workflow commits before the projection is written, so a failure between
    the two leaves the board ahead of the files. The migration is idempotent on the
    board, which would otherwise mean a retry reported success while the stale
    projection stayed on disk.
    """
    try:
        files = projection_files(config_path, document)
    except Exception:
        return False
    stale = {
        path: content
        for path, content in files.items()
        if not path.exists() or path.read_text() != content
    }
    if not stale:
        return False
    apply_files(stale)
    _hand_projection_to_tenant(config_path)
    return True


def _out_of_step(files: dict[Path, str]) -> bool:
    """Whether any projected file does not already read as this write would leave it."""
    for path, content in files.items():
        try:
            if path.read_text() != content:
                return True
        except (OSError, UnicodeDecodeError):
            return True
    return False


def _files_only_journal(provision_dir: Path, revision: int) -> Path:
    """A journal name for a write that keeps the board's revision (SYRD-1084).

    `workflow-before-<revision>.json` is the next change's name while the revision
    stands, so a write that only brings the files into step takes another one,
    and never one already taken.
    """
    path = provision_dir / f"workflow-before-{revision}-files.json"
    count = 1
    while path.exists():
        count += 1
        path = provision_dir / f"workflow-before-{revision}-files-{count}.json"
    return path


def _migrate_director_onboarding(config_path: Path, cfg: dict) -> dict:
    """Fill a configured director's missing onboarding before the document is written.

    Runs on every path that persists a document -- apply, rollback/recovery, and the
    role-prompt operations -- so a tenant is migrated by ordinary use rather than by a
    manual per-tenant step. It is idempotent and only ever fills a gap, and it reports
    when it changes something so an automatic configuration change is not silent.
    """
    from scripts import team_launcher as launcher

    project_dir = _project_dir_for(config_path, cfg)
    if project_dir is None:
        return cfg
    cfg, outcome = launcher.seed_director_onboarding(cfg, project_dir)
    if outcome.seeded:
        print(
            f"workflow: seeded the director's onboarding prompt from {project_dir}; "
            "it had none stored. Change it with `switchyard role-prompt set director`.",
            file=sys.stderr,
        )
    return cfg


# Every operation that writes the tenant's projection, rollback journal or onboarding.
TENANT_WRITES = frozenset({
    "apply", "rollback", "set-role-prompt", "clear-role-prompt", "migrate-director-onboarding",
    "add-design-stage", "enable-router", "disable-router",
    "enable-detective", "disable-detective",  # SYRD-1231
    "enable-documentation-gate", "disable-documentation-gate",  # SYRD-624
    "enable-publisher", "disable-publisher",  # SYRD-625
    "enable-designer-implementation",  # SYRD-678
    "enable-research-stage", "disable-research-stage",  # SYRD-842
    "enable-plan-gate", "disable-plan-gate",  # SYRD-843
})


def refuse_root_write(operation: str) -> None:
    """Root does not make the Director's workflow writes (SYRD-623).

    Each reads and writes the tenant's provision directory by path, and some do
    so before the board -- which would refuse root -- is asked. This CLI has no
    trusted record of whose tree that is, so it refuses before any of it, even
    for a dry run, rather than learn the owner from the tenant's own config.
    """
    if operation not in TENANT_WRITES or os.geteuid() != 0:
        return
    raise SystemExit(
        f"ticket-board-workflow: {operation} writes the tenant's workflow projection and rollback "
        "journal, so root does not run it. Run the same command from the project's registered "
        "Director session, unprivileged, not under sudo or pkexec; the onboarding migration is "
        "`switchyard finish-upgrade <project>` there."
    )


def _named_project(config: Path | None) -> str:
    """The project a launcher config belongs to, from its name (`<project>.json`): never opened here, since as root a
    tenant's file is read only by descriptor (SYRD-611)."""
    return Path(config).stem if config else ""


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "operation",
        choices=[
            "show",
            "validate",
            "apply",
            "rollback",
            "prepare-role",
            "show-role-prompt",
            "set-role-prompt",
            "clear-role-prompt",
            "migrate-director-onboarding",
            "add-design-stage",
            "enable-router",
            "disable-router",
            "enable-detective",
            "disable-detective",
            "enable-documentation-gate",
            "disable-documentation-gate",
            "enable-publisher",
            "disable-publisher",
            "enable-designer-implementation",
            "enable-research-stage",
            "disable-research-stage",
            "enable-plan-gate",
            "disable-plan-gate",
        ],
    )
    parser.add_argument("--document", type=Path)
    parser.add_argument(
        "--rollback-document",
        type=Path,
        help="reviewed baseline policy required for first activation",
    )
    parser.add_argument(
        "--config", type=Path, help="existing/generated launcher config"
    )
    parser.add_argument(
        "--board-url",
        default=os.environ.get("TICKET_BOARD_URL", "http://127.0.0.1:8770"),
    )
    parser.add_argument("--expected-revision", type=int)
    parser.add_argument(
        "--socket",
        help="write only over this board socket, never falling back to TCP. The board "
        "then decides the caller's role from the connecting process, not from a header",
    )
    parser.add_argument(
        "--caller-role",
        help="the role this process runs as; required by the client, and on --socket the "
        "board checks it against the process rather than trusting it",
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--journal", type=Path, help="saved apply journal (required for rollback)"
    )
    parser.add_argument("--role")
    parser.add_argument("--runtime", help="enable-router: the agent CLI Router runs on; enable-detective: the Detective's "
                                          "(default claude); enable-documentation-gate: "
                                          "the agent CLI the Librarian runs on (without it the Director decides)")
    parser.add_argument("--template-role", help="enable-router: the role whose launcher entry Router starts from "
                                                "(never its model or effort); enable-documentation-gate / "
                                                "enable-research-stage / enable-plan-gate: the role whose launcher "
                                                "entry the new role starts from (its model and effort only when it "
                                                "runs the same CLI)")
    parser.add_argument("--model", help="enable-router: Router's model; default claude-haiku-5-5 on claude, the "
                                        "runtime's own default on any other. enable-research-stage: a new "
                                        "Researcher's model; default gemini-4-neon-low on agy, the template "
                                        "role's when it runs the same CLI, else the runtime's own default")
    parser.add_argument("--effort", help="enable-router: Router's effort; default high on claude, the runtime's "
                                         "own default on any other. enable-detective: the Detective's model and "
                                         "effort; default claude-sonnet-5-6 at high on claude")
    parser.add_argument("--research-directory", help="enable-research-stage: the repository directory findings files "
                                                     "go in (default docs/research)")
    parser.add_argument("--owner", help="enable-plan-gate: the existing role that owns the plan, or `planner` with --runtime")
    parser.add_argument("--plan-file", help="enable-plan-gate: the plan file (default docs/implementation-plan.md)")
    parser.add_argument("--decision-log", help="enable-plan-gate: the decision log (default docs/decision-log.md)")
    parser.add_argument("--max-lines", type=int, help="enable-plan-gate: the plan's size limit (default 1500 lines)")
    parser.add_argument("--routing-flag", help="enable-designer-implementation: a gate flag Router requires before it "
                                               "gives the designer a ticket (design work only)")
    parser.add_argument("--prompt", help="onboarding prompt text for set-role-prompt")
    parser.add_argument(
        "--prompt-file",
        type=Path,
        help="read the onboarding prompt from a file, or from stdin when given as -",
    )
    args = parser.parse_args(argv)
    parser.switchyard_project = _named_project(args.config)  # for the refusals that name the adopt step
    refuse_root_write(args.operation)
    if args.operation == "prepare-role":
        if not args.config or not args.role:
            parser.error("prepare-role requires --config and --role")
        if args.dry_run:
            print(
                f"Would prepare only {args.role} worktree/hooks/trust from {args.config}; no session started"
            )
        else:
            prepare_role(args.config, args.role)
        return 0
    if args.operation == "validate":
        if not args.document:
            parser.error("validate requires --document")
        from scripts.ticket_board.provider_fallback import refuse_retired_role_fallbacks

        cfg = validate(json.loads(args.document.read_text()))
        refuse_retired_role_fallbacks(cfg)
        files = projection_files(args.config, cfg) if args.config else {}
        print(
            json.dumps(
                {
                    "valid": True,
                    "roles": len(cfg["roles"]),
                    "stages": len(cfg["stages"]),
                    "files": [str(p) for p in files],
                },
                indent=2,
            )
        )
        return 0
    board_root = (
        args.board_url.rstrip("/").removesuffix("/api/tickets").removesuffix("/api")
    )
    workflow_url = board_root + "/api/workflow"
    try:
        with urllib.request.urlopen(workflow_url) as response:
            current = json.load(response)
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as exc:
        raise SystemExit(f"workflow: cannot reach {workflow_url}: {exc}") from None
    if args.operation == "show":
        print(json.dumps(current, indent=2))
        return 0
    if args.operation == "show-role-prompt":
        if not args.role:
            parser.error("show-role-prompt requires --role")
        role = _role_named(current, args.role, parser)
        print(
            json.dumps(
                {
                    "role": args.role,
                    "revision": current["revision"],
                    "onboarding_prompt": role.get("onboarding_prompt"),
                    "onboarding": role.get("onboarding"),
                },
                indent=2,
            )
        )
        return 0
    if not args.config:
        parser.error(f"{args.operation} requires --config")
    if args.operation == "rollback":
        if not args.journal:
            parser.error("rollback requires --journal")
        saved = json.loads(args.journal.read_text())
        cfg = saved["previous"]["document"]
        if cfg is None:
            raise ValueError(
                "initial activation cannot revert to implicit legacy policy; apply a reviewed legacy-equivalent document"
            )
        # Keep later identities for attribution without granting them activity.
        names = {r["name"] for r in cfg["roles"]}
        for role in current["document"]["roles"]:
            if role["name"] not in names:
                cfg["roles"].append({**role, "active": False, "slot": None})
        files = {
            Path(p): content
            for p, content in saved["previous_files"].items()
            if content is not None
        }
        # Persist the rollback document too, including retained historical identities.
        files.update(projection_files(args.config, cfg))
    elif args.operation == "migrate-director-onboarding":
        # The same migration the apply tail performs, exposed so upgrade and recovery can
        # invoke it deliberately. Short-circuits when there is nothing to fill, so
        # running it repeatedly costs no revision and no journal. Also moves any stored
        # retired fallback models (e.g. Hydrogen -> Helium, SYRD-1034) in the board's
        # workflow document.
        from scripts import team_launcher as launcher
        from scripts.ticket_board.provider_fallback import migrate_retired_fallbacks

        if not current.get("document"):
            print(json.dumps({"migrated": False, "reason": "no active workflow configuration"}))
            return 0
        candidate = copy.deepcopy(current["document"])
        candidate, fallback_moves = migrate_retired_fallbacks(candidate)
        project_dir = _project_dir_for(args.config, candidate)
        if project_dir is None and not fallback_moves:
            print(json.dumps({"migrated": False, "reason": "project directory could not be resolved"}))
            return 0
        outcome_changed = False
        if project_dir is not None:
            candidate, outcome = launcher.seed_director_onboarding(candidate, project_dir)
            outcome_changed = outcome.changed
        if not outcome_changed and not fallback_moves:
            # The board is migrated, but a previous run may have committed the board
            # change and then failed to write the projection. Retrying must repair that
            # rather than report success over a stale projection.
            reconciled = _reconcile_projection(args.config, current["document"])
            print(
                json.dumps(
                    {
                        "migrated": False,
                        "reason": "already migrated",
                        "projection_reconciled": reconciled,
                    }
                )
            )
            return 0
        # A tenant whose director already had its own onboarding still needs the marker
        # persisted. Short-circuiting on "nothing seeded" would drop it, and a later
        # clear would then look like a legacy gap and be refilled.
        cfg = validate(candidate)
        for role_name, rt, old, new in fallback_moves:
            verb = "would move" if args.dry_run else "moved"
            proj = str(cfg.get("project") or args.config.stem)
            print(f"switchyard: {verb} {proj}'s {role_name} fallback ({rt}) from {old}, a retired model, to {new}",
                  file=sys.stderr)
        # Preflight against the board that is actually running. A pre-phase-one release
        # rejects the new fields, and there is no write we can make it accept: the
        # correct next step is to deploy phase one, not to fail the upgrade that would
        # have told the operator to do so.
        if _board_predates_phase_one(args.board_url, cfg, current["revision"]):
            print(
                json.dumps(
                    {
                        "migrated": False,
                        "reason": PHASE_ONE_BOARD_REQUIRED,
                        "action_required": (
                            "deploy the phase-one board release, then rerun switchyard "
                            "upgrade to migrate this tenant"
                        ),
                    }
                )
            )
            return 0
        files = projection_files(args.config, cfg)
    elif args.operation in {"set-role-prompt", "clear-role-prompt"}:
        # The whole document is rewritten, but the director edits one field through a
        # command rather than hand-editing generated JSON. Everything below -- schema
        # validation, the writability precheck, optimistic concurrency on
        # expected_revision, the rollback journal and the atomic projection write -- is
        # the same path `apply` takes, so this cannot drift from it.
        cfg = _document_with_role_prompt(current, args, parser)
        files = projection_files(args.config, cfg)
    elif args.operation == "add-design-stage":
        # The same path as set-role-prompt: the director adds a reviewed shape by
        # command, and everything below (board dry-run, expected revision, journal,
        # projection) is apply's own (SYRD-567).
        cfg = _document_with_design_stage(current, parser)
        files = projection_files(args.config, cfg)
    elif args.operation in {"enable-router", "disable-router"}:
        # The same path again: a reviewed shape, applied as apply applies (SYRD-599).
        cfg = _document_with_router(current, args, parser)
        files = projection_files(args.config, cfg)
    elif args.operation in {"enable-detective", "disable-detective"}:
        cfg = _document_with_detective(current, args, parser)  # SYRD-1231: the same path
        files = projection_files(args.config, cfg)
    elif args.operation in {"enable-documentation-gate", "disable-documentation-gate"}:
        # And again for the documentation gate (SYRD-624).
        cfg = _document_with_documentation_gate(current, args, parser)
        files = projection_files(args.config, cfg)
    elif args.operation in {"enable-publisher", "disable-publisher"}:
        # And for the Publisher's publication stage (SYRD-625).
        cfg = _document_with_publisher(current, args, parser)
        files = projection_files(args.config, cfg)
    elif args.operation in {"enable-research-stage", "disable-research-stage"}:
        # And for the research stage (SYRD-842).
        cfg = _document_with_research_stage(current, args, parser)
        files = projection_files(args.config, cfg)
    elif args.operation in {"enable-plan-gate", "disable-plan-gate"}:
        # And for the plan gate (SYRD-843).
        cfg = _document_with_plan_gate(current, args, parser)
        files = projection_files(args.config, cfg)
    elif args.operation == "enable-designer-implementation":
        # And for the designer as an Implementation owner (SYRD-678).
        cfg = _document_with_designer_implementation(current, args, parser)
        files = projection_files(args.config, cfg)
    else:
        if not args.document:
            parser.error("apply requires --document")
        from scripts.ticket_board.provider_fallback import refuse_retired_role_fallbacks

        cfg = validate(json.loads(args.document.read_text()))
        refuse_retired_role_fallbacks(cfg, existing=current.get("document"))
        files = projection_files(args.config, cfg)
    rollback_baseline = current
    if args.operation == "apply" and current["document"] is None:
        if not args.rollback_document:
            parser.error(
                "first activation requires --rollback-document for a validated explicit baseline"
            )
        from scripts.ticket_board.provider_fallback import refuse_retired_role_fallbacks

        baseline = validate(json.loads(args.rollback_document.read_text()))
        refuse_retired_role_fallbacks(baseline)
        projection_files(args.config, baseline)
        rollback_baseline = {**current, "document": baseline}
    cfg = _migrate_director_onboarding(args.config, cfg)
    files = projection_files(args.config, cfg)
    if args.operation == "migrate-director-onboarding" and fallback_moves:
        from scripts.role_model_selection import FALLBACKS_MOVED_KEY, _now

        payload = json.loads(files[args.config])
        prior_log = payload.get(FALLBACKS_MOVED_KEY)
        log = list(prior_log) if isinstance(prior_log, list) else []
        when = _now()
        for role_name, rt, old, new in fallback_moves:
            log.append({"role": role_name, "runtime": rt, "from": old, "to": new, "at": when})
        payload[FALLBACKS_MOVED_KEY] = log
        files = {**files, args.config: json.dumps(payload, indent=2, sort_keys=True) + "\n"}
    if args.operation in {"enable-router", "enable-detective"}:
        files = _with_router_settings(files, args, parser)
    if args.operation == "enable-documentation-gate" and args.runtime:
        from scripts.ticket_board.documentation_gate import LIBRARIAN_ROLE

        files = _with_optional_role_settings(files, args, parser, role_name=LIBRARIAN_ROLE)
    if args.operation == "enable-research-stage" and not args.role:
        files = _with_researcher_settings(files, args, parser)
    if args.operation == "enable-plan-gate" and args.runtime:
        if (args.owner or "").strip().lower() == "planner":
            files = _with_planner_settings(files, args, parser)
        else:
            from scripts.ticket_board.plan_gate import DESIGNER_ROLE

            files = _with_optional_role_settings(files, args, parser, role_name=DESIGNER_ROLE)
    # SYRD-1092: a role this change creates, or gives another runtime or model, is a new choice -- checked on the
    # configuration as it would be written, whichever operation composed it.
    from scripts import project_commercial

    refused = project_commercial.projected_refusals(
        _project_slug(args.config), args.config.read_text(encoding="utf-8") if args.config.is_file() else "",
        files.get(args.config, ""))
    if refused:
        parser.error("; ".join(refused))
    expected = (
        args.expected_revision
        if args.expected_revision is not None
        else current["revision"]
    )
    client = TicketBoardWriteClient(board_url=args.board_url)
    if args.socket:
        # An explicit socket path disables the client's TCP fallback, so this
        # write is authorized by the process that makes it or not at all.
        client = TicketBoardWriteClient(
            board_url=args.board_url,
            socket_path=args.socket,
            **({"caller_role": args.caller_role} if args.caller_role else {}),
        )
    if getattr(client, "caller_role", None) is not None and not str(client.caller_role).strip():
        # Even a dry run is the board's own check, asked as a role: outside a role pane there is none, and the write
        # client's ValueError ended the command in a traceback (SYRD-860).
        parser.error(
            f"{args.operation} asks the board as the Director: run it from the Director's pane "
            "(TICKET_BOARD_CALLER_ROLE is not set here)"
        )
    if rollback_baseline is not current:
        client.configure_workflow(
            rollback_baseline["document"], expected_revision=expected, dry_run=True
        )
    preview = client.configure_workflow(cfg, expected_revision=expected, dry_run=True)
    # The board keeps its revision for a document it already holds. With the files in
    # step too there is nothing to write, and no journal to leave under the name the
    # next change wants (SYRD-1084).
    board_unchanged = preview["revision"] == expected
    changed = not board_unchanged or _out_of_step(files)
    if not args.dry_run:
        # After the board's own dry run, which needs no write access, and before anything is written (SYRD-676).
        assert_projection_writable(files)
    if args.dry_run:
        print(
            json.dumps(
                {
                    "expected_revision": expected,
                    "changed": changed,
                    "document": cfg,
                    "projection": {str(p): json.loads(v) for p, v in files.items()},
                },
                indent=2,
            )
        )
        return 0
    if not changed:
        print(
            f"workflow: nothing to change: the board already holds this document at revision {expected} "
            "and the project's files match it, so nothing was written and there is no journal.",
            file=sys.stderr,
        )
        print(
            json.dumps(
                {
                    "revision": expected,
                    "changed": False,
                    "journal": None,
                    "files": [],
                    "role_account_refresh_required": [],
                    "sessions_started": False,
                },
                indent=2,
            )
        )
        return 0
    # Every operation that persists a document writes a journal, so every one of them
    # may name it. The default is keyed on the expected revision, which collides when
    # two writes are prepared against the same revision.
    if args.journal and args.operation != "rollback":
        journal = args.journal
    elif board_unchanged:
        journal = _files_only_journal(args.config.parent, expected)
    else:
        journal = args.config.parent / f"workflow-before-{expected}.json"
    if journal.exists():
        saved = json.loads(journal.read_text())
        if saved.get("desired") != cfg:
            raise ValueError(
                f"preserve existing journal {journal}; select a fresh --journal path"
            )
    else:
        atomic(
            journal,
            json.dumps(
                {
                    "previous": rollback_baseline,
                    "desired": cfg,
                    "previous_files": {
                        str(p): p.read_text() if p.exists() else None for p in files
                    },
                },
                indent=2,
            )
            + "\n",
        )
    # Before the board write and before the fallible projection: on a
    # board-success/projection-failure the journal is the tenant's recovery evidence, and
    # handing it over afterwards would leave it root-owned exactly when it is needed.
    _hand_projection_to_tenant(args.config, journal)
    result = client.configure_workflow(cfg, expected_revision=expected)
    try:
        apply_files(files)
        _hand_projection_to_tenant(args.config, journal)
    except Exception as exc:
        raise RuntimeError(
            f'board revision {result["revision"]} applied; local projection pending. Preserve {journal} and rerun apply with the same document: {exc}'
        ) from exc
    _report_roles_root_lacks(args.config, current.get("document"), cfg)
    if args.operation == "enable-detective":  # SYRD-1231: this command writes the workflow and starts nothing
        slug = _project_slug(args.config)
        print(f"workflow: the Detective is on, but has no session yet. Start it with `switchyard start {slug}`: the other "
              "roles keep their sessions, and the project's window may reopen. Until it runs, the Director is handed the batches.", file=sys.stderr)
    # Kept as a compatibility report field for old journals. Project-account
    # runtimes return no pending roles: applying PostgreSQL workflow data is the
    # complete unprivileged role-definition operation (SYRD-69).
    pending_roles = _pending_board_unit_roles(args.config)
    if pending_roles:
        print(
            f"workflow: {', '.join(pending_roles)} now run as their own Unix accounts, but the "
            f"board unit still carries the previous table. An operator must run "
            f"`switchyard upgrade {_project_slug(args.config)}` to regenerate and install it "
            "before those roles can write to the board.",
            file=sys.stderr,
        )
    print(
        json.dumps(
            {
                "revision": result["revision"],
                "changed": True,
                "journal": str(journal),
                "files": [str(p) for p in files],
                "role_account_refresh_required": pending_roles,
                "sessions_started": False,
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    # Without this, running the file did nothing and exited 0 -- a migration
    # that reported success having never written anything (SYRD-253).
    raise SystemExit(main())
