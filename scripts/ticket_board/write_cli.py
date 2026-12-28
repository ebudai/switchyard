"""The `ticket-board-write` command line: its parser, free text and dispatch.

`write_client` owns the client, its endpoint resolution and every request it
sends; this module owns only turning argv into one client call and printing the
answer. Everything it takes from the client module is read through that module
at call time, so a caller that patches `write_client` is still observed here.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

try:
    from . import autonomous_mode_ops, blocker_request, board_stall, documentation_gate, read_client, stage_cli, test_tier, workflow_relays, write_client, write_payload
except ImportError:  # pragma: no cover - `python write_client.py` runs outside the package
    import autonomous_mode_ops, blocker_request, board_stall, documentation_gate, read_client, stage_cli, test_tier, workflow_relays, write_client, write_payload  # type: ignore[no-redef]

#: SYRD-624: all a Librarian may write. The board refuses anything else regardless.
LIBRARIAN_COMMANDS = frozenset({"documentation_sign_off", "documentation_no_change", "documentation_kick_back",
                                "add_comment", "verify_caller"})


def _add_user_acceptance_relay(client: Any, *, apply: bool, expected_revision: int | None) -> dict[str, Any]:
    """Preview, or apply, the one transition that lets the Director relay the User's acceptance (SYRD-535).

    Read-only by default: the live document and revision, the transition that
    would be added and nothing else, the digests before and after, and the
    board's own validation of the result as a dry run. `--apply` takes the
    revision the preview showed, so what is applied is what was reviewed; the
    board refuses it if the workflow has moved since.
    """
    # One endpoint for the read, the dry run and the apply, resolved once.
    client = client.pinned_to_resolved_endpoint()
    current = client.read_workflow()
    document, revision = current.get("document"), current.get("revision")
    if not isinstance(document, dict) or type(revision) is not int:
        raise write_client.TicketBoardWriteError("this board runs no declared workflow, so there is nothing to add a relay to")
    result: dict[str, Any] = {
        "endpoint": client.workflow_endpoint,
        "revision": revision,
        "before_digest": workflow_relays.document_digest(document),
        "rejection": workflow_relays.rejection_relay_finding(document),
        "applied": False,
    }
    updated, relay, reason = workflow_relays.with_user_acceptance_relay(document)
    result["reason"] = reason
    result["added"] = relay
    if updated is None:
        return result
    result["after_digest"] = workflow_relays.document_digest(updated)
    if apply:
        if expected_revision != revision:
            raise write_client.TicketBoardWriteError(
                f"the workflow is at revision {revision}, not the {expected_revision} you reviewed; preview it again"
            )
    validated = client.configure_workflow(updated, expected_revision=revision, dry_run=True, same_endpoint=True)
    result["validated"] = bool(validated.get("dry_run"))
    if not apply:
        result["apply_with"] = f"ticket-board-write add-user-acceptance-relay --apply --expected-revision {revision}"
        return result
    applied = client.configure_workflow(updated, expected_revision=revision, dry_run=False, same_endpoint=True)
    result.update(applied=True, revision_after=applied.get("revision"))
    return result


def _set_board_stall_threshold(client: Any, *, seconds: int | None, apply: bool,
                               expected_revision: int | None) -> dict[str, Any]:
    """Preview, or apply, this project's board stall threshold: `seconds`, or None for the default (SYRD-724).

    The declared workflow's `board_stall`, and nothing else in it. Read-only by default: the live revision, the
    threshold declared before and after, the digests, and the board's own validation as a dry run. `--apply` takes
    the revision the preview showed and is refused if the workflow moved since. Only the Director applies a workflow.
    """
    client = client.pinned_to_resolved_endpoint()
    current = client.read_workflow()
    document, revision = current.get("document"), current.get("revision")
    if not isinstance(document, dict) or type(revision) is not int:
        raise write_client.TicketBoardWriteError("this board runs no declared workflow, so it has no board stall "
                                                 "threshold to set; the listener's setting applies")
    key = board_stall.DECLARED_KEY
    updated = {k: v for k, v in document.items() if k != key}
    if seconds is not None:
        updated[key] = {"threshold_seconds": seconds}
    result: dict[str, Any] = {
        "endpoint": client.workflow_endpoint, "revision": revision,
        "before": (document.get(key) or {}).get("threshold_seconds") or "default",
        "after": seconds if seconds is not None else "default",
        "default": "the listener's setting: 1800 seconds unless the host sets TICKET_BOARD_BOARD_STALL_SECONDS",
        "before_digest": workflow_relays.document_digest(document), "applied": False,
    }
    if updated == document:
        return {**result, "unchanged": True}
    result["after_digest"] = workflow_relays.document_digest(updated)
    if apply and expected_revision != revision:
        raise write_client.TicketBoardWriteError(
            f"the workflow is at revision {revision}, not the {expected_revision} you reviewed; preview it again")
    client.configure_workflow(updated, expected_revision=revision, dry_run=True, same_endpoint=True)  # refuses or passes
    if not apply:
        value = "--default" if seconds is None else f"--seconds {seconds}"
        return {**result, "apply_with": f"ticket-board-write set-board-stall-threshold {value} --apply "
                                        f"--expected-revision {revision}"}
    applied = client.configure_workflow(updated, expected_revision=revision, dry_run=False, same_endpoint=True)
    return {**result, "applied": True, "revision_after": applied.get("revision")}


def not_connected_for_reports(environ: Any) -> str:
    """The refusal a pane with no report credential sees, naming the one narrow step (SYRD-548).

    Never a full upgrade: connecting a tenant for reports writes its report link and credentials, and root's
    record of its report parent (SYRD-721), and nothing else, so the remedy must not cost it every other pending
    upgrade phase.
    """
    project = str(environ.get("TICKET_BOARD_PROJECT") or "").strip() or "<project>"
    return (
        f"file-report: {project} is not connected to an upstream board for reports: this pane has no report "
        "credential (TICKET_BOARD_TENANT_REPORT_TOKEN_FILE is unset). An operator connects it to its report parent "
        f"with one narrow step that runs no other upgrade phase: `sudo switchyard upgrade {project} --only "
        "upstream-report --upstream-report-board <slug>` (the parent's project; with none named, the parent root already "
        "recorded, or the host's declared report board). It verifies the parent's chain, records it, and issues a "
        "credential for each ancestor; the next launch of each pane carries the link: `switchyard restart-role "
        f"{project} <role>` relaunches one (the Director's own from its pane, through a successor). Nothing was filed."
    )


def file_report_command(args: Any, client: Any, environ: Any) -> dict[str, Any] | None:
    """Preview a report to another project's board, or submit exactly the previewed report (SYRD-602).

    Returns the board's response for a submission, None for a preview (printed here). Nothing is
    written anywhere until `--submit-upstream --expect <digest>` names this report's own digest.
    """
    from . import report_confirmation as rc
    from . import report_fanout

    if args.to.strip():  # SYRD-721: one named ancestor, or all of them, under one confirmation
        return report_fanout.file_report_to(args, client, environ)
    if not (args.report_token.strip() or args.report_token_file.strip()) or not args.report_board_url.strip():
        raise write_client.TicketBoardWriteError(not_connected_for_reports(environ))
    if not args.origin_project.strip():
        raise write_client.TicketBoardWriteError("file-report requires --origin-project or TICKET_BOARD_REPORT_ORIGIN_PROJECT")
    if args.expect and not args.submit_upstream:
        raise write_client.TicketBoardWriteError("file-report: --expect only confirms a submission; add "
                                                 "--submit-upstream, or leave both off to preview. Nothing was filed.")
    client.require_report_credential()  # missing, unreadable or empty: refused now, not at submission (SYRD-602)
    identity = client.report_destination()
    destination = rc.destination_identity(identity)
    own = str(environ.get("TICKET_BOARD_PROJECT") or "").strip()
    if own and destination["project"] == own:
        raise write_client.TicketBoardWriteError(
            f"file-report: the report board is {own}'s own board; a report crosses to another project. Work for "
            f"{own} is created with ticket-board-write create-ticket. Nothing was filed.")
    requested = "backlog" if args.defer else ""
    digest = rc.report_digest(destination=destination, source_project=args.origin_project, title=args.title,
                              body=args.body, requested_stage=requested, external_source_ref=args.external_source_ref)
    if not args.submit_upstream:
        print(rc.preview_text(destination=destination, project_name=str(identity.get("project_name") or destination["project"]),
                              board_url=args.report_board_url, source_project=args.origin_project,
                              caller_role=args.caller_role, title=args.title, body=args.body, requested_stage=requested,
                              external_source_ref=args.external_source_ref, attachments=[], digest=digest,
                              resubmit=f"--submit-upstream --expect {digest}"))
        return None
    if not args.expect:
        raise write_client.TicketBoardWriteError("file-report --submit-upstream needs --expect <digest> from this "
                                                 "report's preview. Nothing was filed.")
    if args.expect.strip() != digest:
        raise write_client.TicketBoardWriteError(
            f"file-report: this is not the report that was previewed: its title, body, state, source or "
            f"destination changed (its digest is now {digest}). Preview it again. Nothing was filed.")
    response = client.file_report(title=args.title, body=args.body, origin_project=args.origin_project,
                                  external_source_ref=args.external_source_ref, requested_stage=requested,
                                  confirmation=digest)
    # SYRD-721: filed exactly as before, and remembered, so filing the same report to all ancestors later skips it.
    report_fanout.keep_single_receipt(environ, project=args.origin_project, group=report_fanout.report_group(
        source_project=args.origin_project, title=args.title, body=args.body, requested_stage=requested,
        external_source_ref=args.external_source_ref), title=args.title,
        destination={**destination, "project_name": identity.get("project_name")}, board_url=args.report_board_url,
        credential_file=args.report_token_file, digest=digest, response=response)
    if response.get("replayed"):
        print(f"file-report: this exact report was already filed as {_ticket_from_response(response).get('id')}; "
              "nothing new was created.", file=sys.stderr)
    return response


def report_follow_up_command(args: Any, client: Any, environ: Any) -> dict[str, Any] | None:
    """Preview a follow-up on a report this project filed upstream, or send exactly the previewed one (SYRD-677).

    The project is the one this project's report credential is bound to, never an argument. Returns the board's
    response for a submission, None for a preview (printed here). Nothing is sent until `--submit-upstream
    --expect <digest>` names this follow-up's own digest.
    """
    from . import report_confirmation as rc
    from . import report_follow_up as rf

    if args.to.strip() or args.group.strip():  # SYRD-721: one filed destination, or each, under one confirmation
        if not args.to.strip():
            raise write_client.TicketBoardWriteError("report-follow-up --group needs --to all or --to <project>. "
                                                     "Nothing was sent.")
        from . import report_fanout

        return report_fanout.report_follow_up_to(args, client, environ)
    if not args.ticket:
        raise write_client.TicketBoardWriteError("report-follow-up needs --ticket <ID>, or --group <rg> with --to. "
                                                 "Nothing was sent.")
    if not (args.report_token.strip() or args.report_token_file.strip()) or not args.report_board_url.strip():
        raise write_client.TicketBoardWriteError(not_connected_for_reports(environ))
    if args.expect and not args.submit_upstream:
        raise write_client.TicketBoardWriteError("report-follow-up: --expect only confirms a submission; add "
                                                 "--submit-upstream, or leave both off to preview. Nothing was sent.")
    project = rf.named_project(client.require_report_credential())
    if not project:
        raise write_client.TicketBoardWriteError(
            "report-follow-up: this project's report credential is the upstream board's shared token, which files "
            "reports but cannot follow one up. An operator gives it the credential bound to this project: `sudo "
            "switchyard upgrade <project> --only upstream-report`. Nothing was sent.")
    destination = rc.destination_identity(client.report_destination())
    try:
        ticket = rf.read_report(write_client._normalize_api_url(args.report_board_url), args.ticket,
                                timeout=client.timeout)
    except LookupError as exc:
        raise write_client.TicketBoardWriteError(str(exc)) from exc
    origin = str(ticket.get("origin_project") or "").strip()
    if origin != project:
        raise write_client.TicketBoardWriteError(
            f"report-follow-up: {ticket['id']} was {'filed from ' + origin if origin else 'not filed as a report'}; "
            f"a follow-up is only for a report {project} filed. Nothing was sent.")
    source_ref = str(ticket.get("external_source_ref") or "").strip()
    digest = rf.follow_up_digest(destination=destination, ticket_id=str(ticket["id"]), origin_project=project,
                                 external_source_ref=source_ref, kind=args.kind, text=args.text)
    if not args.submit_upstream:
        print(rf.preview_text(destination=destination, board_url=args.report_board_url, ticket=ticket,
                              origin_project=project, kind=args.kind, text=args.text, digest=digest,
                              resubmit=f"--submit-upstream --expect {digest}"))
        return None
    if not args.expect:
        raise write_client.TicketBoardWriteError("report-follow-up --submit-upstream needs --expect <digest> from "
                                                 "this follow-up's preview. Nothing was sent.")
    if args.expect.strip() != digest:
        raise write_client.TicketBoardWriteError(
            f"report-follow-up: this is not the follow-up that was previewed: its ticket, kind, text, destination "
            f"or the report's source changed (its digest is now {digest}). Preview it again. Nothing was sent.")
    response = client._post_report({"ticket_id": str(ticket["id"]), "kind": args.kind, "text": args.text,
                                    "confirmation": digest}, action="report_follow_up")
    if response.get("replayed"):
        print(f"report-follow-up: this exact follow-up was already added to {ticket['id']}; nothing new was sent.",
              file=sys.stderr)
    return response


def _records_report_request(response: dict[str, Any]) -> bool:
    """Whether the board wrote a report's Backlog request on the ticket it created (SYRD-548)."""
    ticket = response.get("ticket") if isinstance(response, dict) else None
    comments = ticket.get("comments") if isinstance(ticket, dict) else None
    return any(
        isinstance(c, dict) and c.get("who") == "ticket_board_service" and "requested Backlog" in str(c.get("text", ""))
        for c in comments or []
    )


def _ticket_from_response(response: dict[str, Any]) -> dict[str, Any]:
    ticket = response.get("ticket")
    if not isinstance(ticket, dict):
        raise write_client.TicketBoardWriteError("ticket board response did not include ticket")
    return ticket


#: Free-text fields carry prose -- comment bodies, reasons, ticket bodies,
#: implementation notes. Prose in this project routinely contains backticks
#: (`function_name()`), dollar signs, quotes and newlines, and passing it as a
#: shell argument means the author's shell gets a vote on what reaches the
#: board. On SYRD-195 it took one: a review comment was posted with its
#: operative phrase missing, because the shell had executed the backticked
#: phrase instead of passing it (SYRD-196).
#:
#: So every free-text option gains two companions that cannot be interpreted:
#: `--<name>-file PATH` reads the bytes from a file, and `--<name> -` reads
#: them from standard input. The direct `--<name> VALUE` form is unchanged, so
#: nothing that works today stops working.
#:
#: Content is preserved exactly. No stripping, no newline normalisation, no
#: shell, no `eval`: the bytes in the file are the bytes the board stores.
FREE_TEXT_STDIN = "-"


def add_free_text_argument(parser, flag, *, required=False, default="", help=None):
    """Register `--flag`, `--flag-file`, and the resolution rule for both.

    `required` is enforced after parsing rather than by argparse, because either
    form may satisfy it and argparse can only require one option at a time.
    """
    dest = flag.lstrip("-").replace("-", "_")
    direct_help = help or f"{dest.replace('_', ' ')} text"
    parser.add_argument(
        flag,
        dest=dest,
        default=None,
        help=f"{direct_help}. Use {FREE_TEXT_STDIN} to read it from standard input.",
    )
    parser.add_argument(
        f"{flag}-file",
        dest=f"{dest}_file",
        default=None,
        metavar="PATH",
        help=(
            f"read {dest.replace('_', ' ')} from PATH ({FREE_TEXT_STDIN} for standard input), "
            "so backticks, dollar signs, quotes, newlines and leading dashes reach "
            "the board literally"
        ),
    )
    existing = list(getattr(parser, "_free_text_fields", ()))
    existing.append((flag, dest, required, default))
    parser._free_text_fields = existing
    parser.set_defaults(_free_text_fields=existing)


def _read_text_stream(stream, parser, flag):
    data = stream.buffer.read() if hasattr(stream, "buffer") else stream.read()
    if isinstance(data, bytes):
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError as exc:
            parser.error(f"{flag}: standard input is not valid UTF-8 ({exc})")
    return data


def _read_free_text(source, parser, flag):
    import sys as _sys

    if source == FREE_TEXT_STDIN:
        if _sys.stdin is None:
            parser.error(f"{flag}: asked to read standard input, but there is none")
        if _sys.stdin.isatty():
            # Reading a terminal here would hang with no output, which reads as
            # the command having silently stopped.
            parser.error(
                f"{flag}: standard input is a terminal; redirect a file or a heredoc into it"
            )
        return _read_text_stream(_sys.stdin, parser, flag)
    try:
        with open(source, "rb") as handle:
            return handle.read().decode("utf-8")
    except FileNotFoundError:
        parser.error(f"{flag}: no such file: {source}")
    except IsADirectoryError:
        parser.error(f"{flag}: is a directory: {source}")
    except PermissionError:
        parser.error(f"{flag}: cannot read: {source}")
    except UnicodeDecodeError as exc:
        parser.error(f"{flag}: {source} is not valid UTF-8 ({exc})")


def resolve_free_text_arguments(args, parser):
    """Turn --flag / --flag-file into the single value the dispatch already reads.

    Resolved onto the same attribute the direct flag would have set, so every
    call site downstream is untouched.
    """
    for flag, dest, required, default in getattr(args, "_free_text_fields", ()):
        direct = getattr(args, dest, None)
        path = getattr(args, f"{dest}_file", None)
        if direct is not None and path is not None:
            parser.error(f"{flag} and {flag}-file are mutually exclusive; give one")
        if path is not None:
            text = _read_free_text(path, parser, flag)
        elif direct is not None:
            text = _read_free_text(direct, parser, flag) if direct == FREE_TEXT_STDIN else direct
        else:
            text = default
        if required and not text.strip():
            parser.error(f"{flag} (or {flag}-file) is required and must not be empty")
        setattr(args, dest, text)
    return args


def _build_parser() -> argparse.ArgumentParser:
    caller_default = write_client.default_caller_role()
    caller_default_display = caller_default or "unset"
    parser = argparse.ArgumentParser(description="Write tickets through the board action API.")
    parser.add_argument(
        "--board-url",
        default=None,
        help=(
            "Board root or /api/tickets URL. Supplying it is authoritative: the write "
            "goes there or fails, and never falls back to a socket belonging to "
            "another project (SYRD-198). Default: TICKET_BOARD_URL."
        ),
    )
    parser.add_argument(
        "--socket",
        dest="socket_path",
        default=None,
        help=(
            "Unix-domain board socket for local pane writes. Defaults to TICKET_BOARD_SOCKET "
            "(or legacy PGU_TICKET_BOARD_SOCKET), "
            f"or {write_client.DEFAULT_BOARD_SOCKET} when it exists and --board-url is the default."
        ),
    )
    parser.add_argument(
        "--caller-role",
        default=caller_default,
        help=(
            "Value for X-Ticket-Board-Caller-Role "
            "(required unless TICKET_BOARD_CALLER_ROLE or legacy PGU_TICKET_BOARD_CALLER_ROLE is set; "
            f"currently {caller_default_display})"
        ),
    )
    parser.add_argument(
        "--report-token",
        default=write_client.DEFAULT_REPORT_TOKEN,
        help="Tenant report token for file-report. Default: TICKET_BOARD_TENANT_REPORT_TOKEN or TICKET_BOARD_REPORT_TOKEN.",
    )
    parser.add_argument(
        "--report-token-file",
        default=write_client.DEFAULT_REPORT_TOKEN_FILE,
        help=(
            "EnvironmentFile-style file containing TICKET_BOARD_TENANT_REPORT_TOKEN for file-report. "
            "Default: TICKET_BOARD_TENANT_REPORT_TOKEN_FILE or TICKET_BOARD_REPORT_TOKEN_FILE."
        ),
    )
    parser.add_argument(
        "--report-board-url",
        default=write_client.DEFAULT_REPORT_BOARD_URL,
        help="Target board URL for file-report. Default: TICKET_BOARD_REPORT_URL or PGU_TICKET_BOARD_REPORT_URL; falls back to --board-url.",
    )
    parser.add_argument(
        "--write-token",
        default=write_client.DEFAULT_WRITE_TOKEN,
        help="HTTP write token for TCP board action routes. Default: TICKET_BOARD_WRITE_TOKEN or legacy PGU_TICKET_BOARD_WRITE_TOKEN.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser(
        "verify-caller",
        help="ask the board which role this process is, over the local socket; changes nothing",
    )
    workflow_action = subparsers.add_parser("workflow-action", epilog=write_payload.WORKFLOW_ACTION_EPILOG,
                                            formatter_class=argparse.RawDescriptionHelpFormatter)
    workflow_action.add_argument("ticket_id")
    workflow_action.add_argument("action")
    add_free_text_argument(workflow_action, "--payload-json", default="{}", help="the payload, a JSON object")
    for field in write_payload.PAYLOAD_TEXT_FIELDS:  # one prose field, outside the JSON (SYRD-817)
        add_free_text_argument(workflow_action, f"--{field}", default=None, help=f"the payload's {field!r} field")
    stage_cli.review_answers.add_final_argument(workflow_action)
    relay = subparsers.add_parser(
        "add-user-acceptance-relay",
        help=(
            "preview (default) or apply the one transition that lets the Director relay the User's "
            "acceptance, copied from the User's own sign-off; changes nothing else"
        ),
    )
    relay.add_argument("--apply", action="store_true", help="apply it; requires --expected-revision from the preview")
    relay.add_argument("--expected-revision", type=int, default=None, help="the revision the preview showed")
    stall = subparsers.add_parser(
        "set-board-stall-threshold",
        help="Director: preview (default) or apply how long runnable work may go without durable progress before the "
             "board stall alert, for this project only; nothing else changes (SYRD-724)")
    stall_value = stall.add_mutually_exclusive_group(required=True)
    stall_value.add_argument("--seconds", type=int, help="whole seconds, 300 (5 minutes) to 86400 (24 hours): longer "
                                                         "than the project's normal validation phase, never unbounded")
    stall_value.add_argument("--default", action="store_true", help="remove this project's own value: the default "
                                                                     "applies again")
    stall.add_argument("--apply", action="store_true", help="apply it; requires --expected-revision from the preview")
    stall.add_argument("--expected-revision", type=int, default=None, help="the revision the preview showed")
    workflow_flags = subparsers.add_parser("set-workflow-flags")
    workflow_flags.add_argument("ticket_id")
    add_free_text_argument(workflow_flags, "--patch-json", required=True, help="the flags to set, a JSON object")
    test_tier.add_parser(subparsers, add_free_text_argument)  # SYRD-836
    stage_cli.add_research_parsers(subparsers, add_free_text_argument)  # SYRD-842
    stage_cli.add_plan_parsers(subparsers, add_free_text_argument); stage_cli.add_director_parsers(subparsers, add_free_text_argument)  # SYRD-843, SYRD-1082, SYRD-1102
    autonomous_mode_ops.add_write_parsers(subparsers, add_free_text_argument)  # SYRD-1038

    create = subparsers.add_parser("create-ticket")
    create.add_argument("--title", required=True)
    add_free_text_argument(create, "--body", required=True)
    create.add_argument("--assignee", default=None, help="omit to let the board place the ticket")
    create.add_argument("--state", default=None, help="omit to let the board place the ticket: the Router, where one runs (SYRD-941)")
    create.add_argument("--parent-id", default="")
    create.add_argument("--draft", action="store_true")
    create.add_argument("--screenshot")
    create.add_argument("--blocked-by", action="append", default=[])
    add_free_text_argument(create, "--blocked-reason", default="")
    add_free_text_argument(create, "--implementation", default="")
    add_free_text_argument(create, "--audit-prompt", default="")
    add_free_text_argument(create, "--comment-text", default="")
    create.add_argument("--needs-inspection", action="store_true")
    create.add_argument("--needs-audit", action=argparse.BooleanOptionalAction, default=True)
    create.add_argument("--needs-user-signoff", action="store_true")
    test_tier.add_create_arguments(create, add_free_text_argument)  # SYRD-836
    stage_cli.add_create_arguments(create, add_free_text_argument)  # SYRD-842

    file_bug = subparsers.add_parser("file-bug")
    file_bug.add_argument("--title", required=True)
    add_free_text_argument(file_bug, "--body", required=True)
    file_bug.add_argument("--source-ticket-id", required=True)
    file_bug.add_argument("--assignee", default="unassigned")
    file_bug.add_argument("--needs-audit", action=argparse.BooleanOptionalAction, default=True)

    file_report = subparsers.add_parser("file-report")
    file_report.add_argument("--title", required=True)
    add_free_text_argument(file_report, "--body", required=True)
    file_report.add_argument("--origin-project", default=write_client.DEFAULT_REPORT_ORIGIN_PROJECT)
    file_report.add_argument("--external-source-ref", default="")
    # SYRD-602: without these, a preview that files nothing; with both, exactly the previewed report.
    file_report.add_argument("--submit-upstream", action="store_true",
                             help="file the report on the other project's board; needs --expect")
    file_report.add_argument("--expect", default="", help="the digest this report's preview printed")
    # SYRD-721: a member of this project's report ancestry (ticket-board-read report-ancestors), or all of them.
    file_report.add_argument("--to", default="", metavar="PROJECT|all",
                             help="file to this one report ancestor, or to each (all), nearest first, after one "
                                  "confirmation of the whole set; default: the immediate report parent")
    file_report.add_argument(
        "--defer",
        action="store_true",
        help=(
            "ask for the report to land in Backlog (deferred) rather than Triage. A request: the "
            "board's report-intake policy decides, and the request is written on the ticket (SYRD-548)"
        ),
    )
    # SYRD-677: a follow-up on a report this project filed: previewed, then exactly that one, once.
    follow_up = subparsers.add_parser("report-follow-up")
    follow_up.add_argument("--ticket", default="", help="the upstream report this project filed")
    follow_up.add_argument("--group", default="", help="a report group file-report printed: follow up its tickets")
    follow_up.add_argument("--to", default="", metavar="PROJECT|all",
                           help="the ancestor whose ticket to follow up, or all the group's tickets (SYRD-721)")
    follow_up.add_argument("--kind", choices=["comment", "correction", "withdrawal_request", "supersession"],
                           default="comment", help="what it is; a withdrawal or supersession is a request to the "
                                                   "upstream Director, not a change")
    add_free_text_argument(follow_up, "--text", required=True)
    follow_up.add_argument("--submit-upstream", action="store_true",
                           help="send the follow-up to the other project's board; needs --expect")
    follow_up.add_argument("--expect", default="", help="the digest this follow-up's preview printed")
    report_intake = subparsers.add_parser(
        "set-report-intake",
        help="Director: where tenant reports that ask for Backlog land -- backlog, or triage (the default) (SYRD-548)",
    )
    report_intake.add_argument("--backlog-requests", required=True, choices=("backlog", "triage"))
    add_free_text_argument(report_intake, "--reason", required=True, help="why this board takes reports this way")

    route = subparsers.add_parser("route")
    route.add_argument("ticket_id")
    route.add_argument("--state", required=True)
    # SYRD-599: where a workflow runs Router, omitting the owner routes through it;
    # naming one is the Director's direct route. Elsewhere the board decides as before.
    route.add_argument("--assignee", default=None)
    stage_cli.review_answers.add_final_argument(route)

    reassign = subparsers.add_parser("reassign")
    reassign.add_argument("ticket_id")
    reassign.add_argument("--assignee", required=True)
    add_free_text_argument(reassign, "--reason", required=True)

    # SYRD-599: Router's two writes. The revision is the one its single read returned.
    router_assign = subparsers.add_parser("router-assign")
    router_assign.add_argument("ticket_id")
    router_assign.add_argument("--assignee", required=True)
    router_assign.add_argument("--revision", required=True); stage_cli.ticket_complexity.add_router_arguments(router_assign, add_free_text_argument); stage_cli.ticket_size.add_router_arguments(router_assign, add_free_text_argument)

    router_return = subparsers.add_parser("router-return")
    router_return.add_argument("ticket_id")
    add_free_text_argument(router_return, "--reason", required=True)
    router_return.add_argument("--revision", required=True)

    # SYRD-624: the documentation stage's three decisions, and the Director's gate for it.
    doc_sign = subparsers.add_parser(
        "documentation-sign-off", help="sign off documentation with your commit on top of the submitted candidate")
    doc_sign.add_argument("ticket_id")
    doc_sign.add_argument("--commit", dest="commit_hash", required=True,
                          help="the documentation commit; its sole parent is the submitted candidate")
    doc_sign.add_argument("--ref", default=None,
                          help="where it is published; defaults to the ticket's documentation ref, which is the only "
                               "one the board accepts")
    add_free_text_argument(doc_sign, "--note", default="", help="an optional note kept after the board's record")
    doc_none = subparsers.add_parser(
        "documentation-no-change", help="approve with no documentation change; the candidate stays as submitted")
    doc_none.add_argument("ticket_id")
    add_free_text_argument(doc_none, "--reason", required=True,
                           help="why nothing a person reads needs to change")
    doc_kick = subparsers.add_parser(
        "documentation-kick-back", help="return the ticket to its implementer with concrete documentation findings")
    doc_kick.add_argument("ticket_id")
    add_free_text_argument(doc_kick, "--reason", required=True, help="the findings")
    require_doc = subparsers.add_parser(
        "require-documentation", help="Director: turn a ticket's documentation gate on (or off with --off)")
    require_doc.add_argument("ticket_id")
    require_doc.add_argument("--off", action="store_true", help="turn the gate off instead")

    request_publication = subparsers.add_parser("request-publication")
    request_publication.add_argument("ticket_id")
    request_publication.add_argument("--ref", required=True)
    request_publication.add_argument("--commit", required=True)
    request_publication.add_argument("--bundle", required=True)

    resolve_publication = subparsers.add_parser("resolve-publication")
    resolve_publication.add_argument("ticket_id")
    resolve_publication.add_argument("--request-id", required=True, type=int)
    resolve_publication.add_argument("--outcome", required=True, choices=("published", "rejected"))
    add_free_text_argument(resolve_publication, "--reason", default="")

    director_edit = subparsers.add_parser("director-edit")
    director_edit.add_argument("ticket_id")
    director_edit.add_argument("--set", action="append", default=[], metavar="FIELD=VALUE")
    add_free_text_argument(director_edit, "--reason", required=True)

    force_move = subparsers.add_parser("force-move")
    force_move.add_argument("ticket_id")
    force_move.add_argument("--state", required=True)
    force_move.add_argument("--assignee", required=True)
    force_move.add_argument("--suppress-notification", action="store_true")

    override_move = subparsers.add_parser("override-move")
    override_move.add_argument("ticket_id")
    override_move.add_argument("--state", required=True)
    override_move.add_argument("--assignee", required=True)
    override_move.add_argument("--no-notify", action="store_true")

    for name in ("start-work", "inspector-sign-off", "user-sign-off", "release-draft", "defer"):
        sub = subparsers.add_parser(name)
        sub.add_argument("ticket_id")

    start_task = subparsers.add_parser("start-task")
    start_task.add_argument("ticket_id")
    add_free_text_argument(start_task, "--text", default="")

    complete_task = subparsers.add_parser("complete-task")
    complete_task.add_argument("ticket_id")
    add_free_text_argument(complete_task, "--text", required=True)

    audit_sign = subparsers.add_parser("audit-sign-off")
    audit_sign.add_argument("ticket_id")
    add_free_text_argument(audit_sign, "--text", required=True); stage_cli.ticket_complexity.add_audit_arguments(audit_sign, add_free_text_argument, allow_raise=False); stage_cli.review_answers.add_verdict_arguments(audit_sign)

    submit = subparsers.add_parser("submit-to-audit")
    submit.add_argument("ticket_id")
    submit.add_argument("--commit-hash", default="")

    submit_no_commit = subparsers.add_parser("submit-to-audit-without-commit")
    submit_no_commit.add_argument("ticket_id")
    add_free_text_argument(submit_no_commit, "--reason", required=True)

    submit_inspection = subparsers.add_parser("submit-to-inspection")
    submit_inspection.add_argument("ticket_id")
    submit_inspection.add_argument("--commit-hash", default="")

    implementer_kick = subparsers.add_parser("implementer-kick-back")
    implementer_kick.add_argument("ticket_id")
    add_free_text_argument(implementer_kick, "--reason", required=True)

    request_exempt = subparsers.add_parser("request-commit-exempt")
    request_exempt.add_argument("ticket_id")
    add_free_text_argument(request_exempt, "--reason", required=True)

    recover_stalled = subparsers.add_parser(
        "recover-stalled-ticket",
        help="take the transition a stalled ticket's owner did not take, to its next required gate",
    )
    recover_stalled.add_argument("ticket_id")
    add_free_text_argument(recover_stalled, "--reason", required=True, help="why the recovery is being made")
    request_dependency = subparsers.add_parser(
        "request-dependency",
        help="record why this work is waiting and hand it to the role it waits on, in one action",
    )
    request_dependency.add_argument("ticket_id")
    request_dependency.add_argument("--role", required=True, help="the role this work waits on")
    add_free_text_argument(request_dependency, "--reason", required=True, help="what they have to do, in their words")
    snooze = subparsers.add_parser(
        "snooze-reminders",
        help="defer the named tickets' optional reminders until a deadline; previews unless --apply (SYRD-537)",
    )
    snooze.add_argument("--ticket", action="append", required=True, dest="tickets", help="a ticket to snooze; repeat")
    snooze.add_argument("--until", required=True, help="deadline, ISO 8601 with an offset, e.g. 2026-10-03T07:00:00-04:00")
    add_free_text_argument(snooze, "--reason", required=True, help="why these reminders can wait")
    snooze.add_argument("--apply", action="store_true", help="create the snooze; without it nothing is written")
    extend_lease = subparsers.add_parser(
        "extend-lease", help="move a live execution lease's deadline by 1 to 240 minutes, with a reason (SYRD-616)")
    extend_lease.add_argument("lease", type=int, help="the lease number, from ticket-board-read leases")
    extend_lease.add_argument("--minutes", type=int, required=True, help="how much longer it may run")
    add_free_text_argument(extend_lease, "--reason", required=True, help="why it may run on")
    interrupt_lease = subparsers.add_parser(
        "interrupt-lease", help="interrupt only a live execution lease's process group, with a reason (SYRD-616)")
    interrupt_lease.add_argument("lease", type=int, help="the lease number, from ticket-board-read leases")
    add_free_text_argument(interrupt_lease, "--reason", required=True, help="why it is stopped; the role is told")
    cohort_quota = subparsers.add_parser(
        "set-cohort-quota", help="limit a provider cohort's held tickets; 0 is exhausted, with a reason (SYRD-628)")
    cohort_quota.add_argument("runtime", help="the cohort's runtime, from ticket-board-read cohorts")
    cohort_quota.add_argument("--ceiling", type=int, required=True, help="how many tickets it may hold at once")
    cohort_quota.add_argument("--expires-minutes", type=int, help="end the limit by itself after this long")
    add_free_text_argument(cohort_quota, "--reason", required=True, help="why, e.g. the provider's usage")
    clear_quota = subparsers.add_parser(
        "clear-cohort-quota", help="remove the Director's quota record for a provider cohort (SYRD-628)")
    clear_quota.add_argument("runtime", help="the cohort's runtime")
    add_free_text_argument(clear_quota, "--reason", required=True, help="why the limit is over")
    clear_hold = subparsers.add_parser(
        "clear-provider-hold", help="end a role's provider quota hold at once, with a reason (SYRD-644)")
    clear_hold.add_argument("role", help="the held role, from ticket-board-read holds")
    add_free_text_argument(clear_hold, "--reason", required=True, help="why it should try again now")
    for name, verb, why in (("hold-provider-account", "hold every role on a provider account: a suspected safety refusal",
                             "what was seen"),
                            ("clear-provider-account-hold", "end a provider account's safety hold, once it is confirmed safe",
                             "who confirmed the account is safe, and how")):
        account = subparsers.add_parser(name, help=f"{verb} (SYRD-672; the Director or the User)")
        account.add_argument("runtime", choices=("claude", "claude-sdk", "claude-glm", "codex", "agy", "hermes", "copilot"), help="the account's CLI")
        add_free_text_argument(account, "--reason", required=True, help=why)
    pause_help = ("pause all work in this project, or change its mode (the Director or the User): drain -- no notice "
                  "is typed into any role pane but the Director's, a turn on unfinished work finishes, and a turn still "
                  "running two minutes after its role handed in, or a scheduled prompt, is interrupted; stop -- that, and "
                  "each busy role's running turn is interrupted, then the role is told once to record where it is. Undo with resume-work")
    pause = subparsers.add_parser("pause-work", help=pause_help, description=pause_help)  # SYRD-756
    pause.add_argument("--mode", required=True, choices=("drain", "stop"), help="drain, or stop now")
    add_free_text_argument(pause, "--reason", required=True, help="why work is paused")
    resume_help = ("end the pause, whichever mode; each role a stop or a drain interrupted, and each role holding "
                   "active work, is told once that work resumed. A reason is optional (SYRD-768)")
    resume = subparsers.add_parser("resume-work", help=resume_help, description=resume_help)
    add_free_text_argument(resume, "--reason", help="why work resumes now, if you want it recorded")
    reopen = subparsers.add_parser("reopen-project", help="clear the project's completed flag, which only the User sets, from its board page; its empty-board notices re-arm (SYRD-924)")
    add_free_text_argument(reopen, "--reason", required=True, help="why the project is not complete after all")
    subparsers.add_parser(
        "claim-next",
        help="under a pull policy, claim your own next ready ticket; held work is returned instead (SYRD-539)",
    )
    clear_snooze = subparsers.add_parser(
        "clear-reminder-snooze",
        help="end a reminder snooze early, for named tickets or the whole batch; previews unless --apply",
    )
    clear_snooze.add_argument("--batch", required=True, type=int)
    clear_snooze.add_argument("--ticket", action="append", default=[], dest="tickets", help="only this ticket; repeat")
    add_free_text_argument(clear_snooze, "--reason", required=True, help="why ordinary reminders resume now")
    clear_snooze.add_argument("--apply", action="store_true", help="clear it; without it nothing is written")
    uat = subparsers.add_parser(
        "uat-instructions", aliases=["set-uat-instructions"],
        help="Director: the User's UAT steps for a ticket -- what to do, what they should see, what to choose (SYRD-629)",
    )
    uat.add_argument("ticket_id")
    add_free_text_argument(uat, "--do-this", help="the exact command or UI action the User performs")
    add_free_text_argument(uat, "--you-should-see", help="the concrete result that means it worked")
    add_free_text_argument(uat, "--then-choose", help="what to choose then (default: Accept, or Send to Director)")
    uat.add_argument("--reconfirm", action="store_true",
                     help="restamp the current steps, unchanged, for the ticket as it is now")
    await_user = subparsers.add_parser(
        "await-user", help="Director: record that a ticket waits on the User, in a stage the workflow's user_waits "
                           "lists; work otherwise reaches the User in User Review (SYRD-662)",
    )
    await_user.add_argument("ticket_id")
    add_free_text_argument(await_user, "--reason", required=True, help="why only the User can act or decide next")
    add_free_text_argument(await_user, "--request", required=True, help="the action or decision asked of the User")
    notify = subparsers.add_parser(
        "notify-user", help="Director: an ad hoc phone notification to the User through the host bridge; previews "
                            "unless --confirm names the previewed digest. Check status with `ticket-board-read user-notices` (SYRD-714/1018)",
    )
    add_free_text_argument(notify, "--title", required=True, help="a short title (80 characters)")
    add_free_text_argument(notify, "--message", required=True, help="the message (300 characters)")
    notify.add_argument("--ticket", default="", help="a ticket of this board for the bridge to link")
    notify.add_argument("--urgent", action="store_true", help="ask for priority delivery (needs --reason; the host "
                                                              "operator decides whether it breaks quiet hours)")
    add_free_text_argument(notify, "--reason", help="why it is urgent")
    notify.add_argument("--confirm", default="", help="the digest of the preview to send")
    audit_return = subparsers.add_parser(
        "set-audit-return", help="Director: record where Audit's kick-back returns a ticket in review, when the board has "
                                 "no valid record of who produced its revision; moves nothing (SYRD-673)",
    )
    audit_return.add_argument("ticket_id")
    audit_return.add_argument("--stage", required=True, help="the stage it returns to: one that produces work")
    audit_return.add_argument("--assignee", required=True, help="the active role, an owner of that stage, it returns to")
    add_free_text_argument(audit_return, "--reason", required=True, help="why the return goes there")
    fresh_context = subparsers.add_parser(
        "force-fresh-context",
        help="Director: start a ticket in a fresh conversation: at a package boundary, before its hand-off (SYRD-626), "
             "or a review parked on a saved conversation its reviewer cannot restore (SYRD-873)",
    )
    fresh_context.add_argument("ticket_id")
    add_free_text_argument(fresh_context, "--reason", required=True, help="why this ticket starts fresh")
    size_exception = subparsers.add_parser(
        "approve-size-exception",
        help="Director: approve one open size finding at its measured size; previews unless --apply (SYRD-541)",
    )
    size_exception.add_argument("ticket_id")
    size_exception.add_argument("--path", required=True, help="the file the finding is about")
    add_free_text_argument(size_exception, "--rationale", required=True, help="why this growth is justified")
    size_exception.add_argument("--standing", action="store_true",
                                help="the file's allowance on later tickets too, not this ticket only")
    size_exception.add_argument("--apply", action="store_true", help="record it; without it nothing is written")
    withdraw = subparsers.add_parser(
        "withdraw-signoff",
        help="control role: withdraw one named sign-off that is given, with a reason; never raises one (SYRD-598)",
    )
    withdraw.add_argument("ticket_id")
    withdraw.add_argument("--signoff", required=True, help="the sign-off to withdraw, e.g. audit_signoff")
    add_free_text_argument(withdraw, "--reason", required=True, help="why it no longer stands")
    measure_size = subparsers.add_parser(
        "measure-size",
        help="Director: measure an integration commit for a ticket before pushing main; moves nothing (SYRD-541)",
    )
    measure_size.add_argument("ticket_id")
    measure_size.add_argument("--commit", required=True, help="the integration commit, published where the board sees it")
    enable_size = subparsers.add_parser(
        "enable-size-review",
        help="Director: turn the size review on, recording the baseline inventory; previews unless --apply",
    )
    enable_size.add_argument("--baseline", default="", help="baseline commit (default: the board's main)")
    enable_size.add_argument("--carried-file", default="",
                             help="JSON list of reviewed exceptions to carry forward (path, ceiling, "
                                  "reviewed_commit, reviewed_base, rationale, approved_by)")
    enable_size.add_argument("--apply", action="store_true", help="enable it; without it nothing is written")
    release_external = subparsers.add_parser(
        "release-external-blocker",
        help="end a wait on another board's work, explicitly and with why (SYRD-270)",
    )
    release_external.add_argument("ticket_id")
    release_external.add_argument("--ref", required=True, help="the external blocker, as project:PREFIX-N or operator:<name>")
    add_free_text_argument(release_external, "--reason", required=True, help="what happened that ends the wait")
    release_external.add_argument(
        "--commit",
        default="",
        help="a commit this board must itself recognise before the wait may end",
    )
    await_role = subparsers.add_parser("await-role")
    await_role.add_argument("ticket_id")
    await_role.add_argument("--role", required=True)

    clear_awaiting = subparsers.add_parser("clear-awaiting-role")
    clear_awaiting.add_argument("ticket_id")

    audit_kick = subparsers.add_parser(
        "audit-kick-back", help="return the ticket to the substantive origin of the work under review: the stage and owner that "
                                "produced it (SYRD-673), never the Librarian's documentation layer (SYRD-719). The default for "
                                "every finding that is not documentation-only: code, tests, configuration, executable examples, "
                                "embedded CLI help, security, or a mix. Refused, moving nothing, while the board has no valid "
                                "record of that origin: the Director's set-audit-return")
    audit_kick.add_argument("ticket_id")
    add_free_text_argument(audit_kick, "--reason", required=True)
    audit_kick.add_argument(
        "--target-assignee",
        default="",
        help="optional confirmation: under a declared workflow Audit's kick-back returns the ticket to the owner that produced its revision, so this must name that owner; to hand it to someone else, the Director reassigns after the kick-back",
    ); stage_cli.ticket_complexity.add_audit_arguments(audit_kick, add_free_text_argument, allow_raise=True); stage_cli.review_answers.add_verdict_arguments(audit_kick)

    audit_docs = subparsers.add_parser(
        "audit-documentation-kick-back", help="return a documentation-only finding to the Documentation stage and owner the "
                                              "ticket passed, on the candidate you audited (SYRD-719). Only for prose a person "
                                              "reads that the Librarian may change; embedded help, executable examples or "
                                              "configuration, tests, code, security and mixed findings are substantive: use "
                                              "audit-kick-back. Refused, moving nothing, unless the ticket passed an active "
                                              "Documentation stage with the revision under review")
    audit_docs.add_argument("ticket_id"); stage_cli.review_answers.add_verdict_arguments(audit_docs)
    add_free_text_argument(audit_docs, "--reason", required=True, help="the documentation-only findings")
    audit_docs.add_argument("--target-assignee", default="",
                            help="optional confirmation: must name the Documentation owner the ticket passed")

    dat_sign = subparsers.add_parser("director-dat-sign-off")
    dat_sign.add_argument("ticket_id")
    add_free_text_argument(dat_sign, "--text", default="")

    dat_kick = subparsers.add_parser("director-dat-kick-back")
    dat_kick.add_argument("ticket_id")
    add_free_text_argument(dat_kick, "--reason", required=True)
    dat_kick.add_argument(
        "--target-assignee",
        default="",
        help="optional confirmation: under a declared workflow a kick-back returns the ticket to its recorded implementer, so this must name that implementer; to hand it to someone else, the Director reassigns after the kick-back",
    )

    for name in ("user-reopen", "cancel"):
        sub = subparsers.add_parser(name)
        sub.add_argument("ticket_id")
        add_free_text_argument(sub, "--reason", required=True)

    inspector_kick = subparsers.add_parser("inspector-kick-back")
    inspector_kick.add_argument("ticket_id")
    add_free_text_argument(inspector_kick, "--recommendations", required=True)
    inspector_kick.add_argument(
        "--target-assignee",
        default="",
        help="optional confirmation: under a declared workflow a kick-back returns the ticket to its recorded implementer, so this must name that implementer; to hand it to someone else, the Director reassigns after the kick-back",
    )

    done = subparsers.add_parser("mark-done")
    done.add_argument("ticket_id")
    done.add_argument("--commit-hash", default="")

    manual = subparsers.add_parser("set-manually-controlled")
    manual.add_argument("ticket_id")
    manual.add_argument("--value", action=argparse.BooleanOptionalAction, default=True)

    blockers = subparsers.add_parser("set-blockers")
    blockers.add_argument("ticket_id")
    blockers.add_argument(
        "--blocked-by",
        action="append",
        help=(
            "a ticket on this board (PREFIX-N), work on another board as project:PREFIX-N, or a person as "
            "operator:<name>; those two never resolve by themselves and stay until release-external-blocker"
        ),
    )
    add_free_text_argument(blockers, "--blocked-reason")
    blockers.add_argument("--clear", action="store_true", help="remove every blocker and the reason, given alone; refused while an external blocker stands")
    explain = subparsers.add_parser(
        "set-blocked-reason", help="the owner of a ticket in implementation, from its own pane: replace or clear the "
                                   "ticket's blocker explanation, and nothing else; a note, never a wait (SYRD-723)")
    explain.add_argument("ticket_id")
    add_free_text_argument(explain, "--blocked-reason", help="why the work cannot proceed, as you now know it")
    explain.add_argument("--clear", action="store_true", help="empty it; refused while a blocker stands")
    review = subparsers.add_parser(
        "request-blocker-review", help="the owner of a ticket in implementation, from its own pane: ask the Director "
                                       "to review one standing external blocker, with why it is ready; it releases "
                                       "nothing, and only the Director releases, keeps or replaces it (SYRD-726)")
    review.add_argument("ticket_id")
    review.add_argument("--ref", required=True, help="the standing blocker, as project:PREFIX-N or operator:<name>")
    restore = subparsers.add_parser(
        "restore-reopened", help="the Director: put back the closed disposition a mistaken reopen took away -- stage, "
                                 "owner, commit and sign-offs, as recorded at the reopen -- while nothing has happened "
                                 "since (SYRD-746)")
    restore.add_argument("ticket_id")
    add_free_text_argument(restore, "--reason", required=True, help="what the reopen mistook, and how it was checked")
    add_free_text_argument(review, "--reason", required=True,
                           help="why it is ready for the Director's review, with the evidence and where it is recorded")

    comment = subparsers.add_parser("add-comment")
    comment.add_argument("ticket_id")
    add_free_text_argument(comment, "--text", required=True)
    comment.add_argument("--urgent", action="store_true")

    edit_fields = subparsers.add_parser("edit-fields")
    edit_fields.add_argument("ticket_id")
    add_free_text_argument(edit_fields, "--json", required=True, help="the fields edit_fields may change, a JSON object")

    merge = subparsers.add_parser("merge")
    merge.add_argument("ticket_id")
    merge.add_argument("--target-id", required=True)

    dismiss_notification = subparsers.add_parser("dismiss-notification")
    dismiss_notification.add_argument("notification_id", type=int, nargs="?")
    dismiss_notification.add_argument("--ticket-id", default="")
    dismiss_notification.add_argument("--target-role", default="")
    dismiss_notification.add_argument("--kind", default="transition")
    add_free_text_argument(dismiss_notification, "--reason", default="")
    return parser


def main(argv: list[str] | None = None) -> int:
    try:
        parser = _build_parser()
        args = parser.parse_args(argv)
        write_payload.one_standard_input(args, parser)
        resolve_free_text_arguments(args, parser)
        command = args.command.replace("-", "_")
        if command not in {"file_report", "report_follow_up"} and not args.caller_role.strip():
            raise write_client.TicketBoardWriteError(
                "ticket board caller role required; pass --caller-role or set TICKET_BOARD_CALLER_ROLE"
            )
        # SYRD-599: Router is offered its two writes and nothing else. The board refuses the rest
        # regardless; this only says so before asking it.
        if args.caller_role.strip().lower() == "router" and command not in {"router_assign", "router_return"}:
            raise write_client.TicketBoardWriteError(
                "router may use only router-assign and router-return; leave everything else to the Director"
            )
        if args.caller_role.strip().lower() == documentation_gate.LIBRARIAN_ROLE and command not in LIBRARIAN_COMMANDS:
            raise write_client.TicketBoardWriteError(
                "the Librarian may use only documentation-sign-off, documentation-no-change, "
                "documentation-kick-back and add-comment; leave everything else to the Director"
            )
        resolved_url, resolved_socket = write_client.resolve_endpoint(args.board_url, args.socket_path)
        args.board_url, args.socket_path = resolved_url, resolved_socket
        # The CLI knows what was SUPPLIED; the client cannot. Saying "no socket"
        # out loud is what stops the library rediscovering one (SYRD-198).
        socket_disabled = resolved_socket is None
        client = write_client.TicketBoardWriteClient(
            args.board_url,
            args.caller_role,
            socket_path=args.socket_path,
            socket_disabled=socket_disabled,
            report_token=args.report_token,
            write_token=args.write_token,
            report_board_url=args.report_board_url,
            report_token_file=args.report_token_file,
        )
        if command == "verify_caller":
            response = client.verify_caller()
        elif command == "create_ticket":
            stage_cli.check_create(args)  # SYRD-842: a research ticket's brief, whole, before anything is created
            response = client.create_ticket(
                title=args.title,
                body=args.body,
                screenshot=args.screenshot,
                assignee=args.assignee,
                state="draft" if args.draft else args.state or ("analysis" if args.research else None),  # SYRD-941: research waits on start-research
                parent_id=args.parent_id,
                blocked_by=args.blocked_by,
                blocked_reason=args.blocked_reason,
                implementation=args.implementation,
                audit_prompt=args.audit_prompt,
                needs_inspection=args.needs_inspection,
                needs_audit=args.needs_audit,
                needs_user_signoff=args.needs_user_signoff,
                comment_text=args.comment_text,
                **test_tier.create_fields(args), **stage_cli.ticket_complexity.create_fields(args),
            )
            response = stage_cli.after_create(client, args, response)
        elif command == "file_bug":
            response = client.file_bug(
                title=args.title,
                body=args.body,
                source_ticket_id=args.source_ticket_id,
                assignee=args.assignee,
                needs_audit=args.needs_audit,
            )
        elif command == "file_report":
            response = file_report_command(args, client, os.environ)
            if response is None:  # a preview: printed, and nothing filed
                return 0
            if "destinations" in response:  # SYRD-721: each destination's outcome
                print(json.dumps(response))
                return 0
            if args.defer and not _records_report_request(response):
                print(
                    "file-report: the report was filed, but this board did not record the Backlog request; "
                    "it predates SYRD-548. It is in Triage like any report.",
                    file=sys.stderr,
                )
        elif command == "report_follow_up":
            response = report_follow_up_command(args, client, os.environ)
            if response is None:  # a preview: printed, and nothing sent
                return 0
        elif command == "set_report_intake":
            response = client.set_report_intake(backlog_requests=args.backlog_requests, reason=args.reason)
        elif command == "route":
            response = client.route(args.ticket_id, state=args.state, assignee=args.assignee, missed_problems=args.missed_problems)
        elif command == "reassign":
            response = client.reassign(args.ticket_id, assignee=args.assignee, reason=args.reason)
        elif command == "router_assign":
            response = client.router_assign(args.ticket_id, assignee=args.assignee, revision=args.revision, complexity=args.complexity, complexity_reason=args.complexity_reason, size=args.size, size_reason=args.size_reason)
        elif command == "router_return":
            response = client.router_return(args.ticket_id, reason=args.reason, revision=args.revision)
        elif command == "director_edit":
            patch: dict[str, Any] = {}
            for assignment in args.set:
                if "=" not in assignment:
                    raise SystemExit(f"--set expects FIELD=VALUE, got {assignment!r}")
                key, _, raw = assignment.partition("=")
                key = key.strip()
                # Typed the way the field is: a gate is a boolean and a title is
                # not, and the database refuses a value of the wrong shape
                # rather than coercing it.
                if raw in ("true", "false"):
                    patch[key] = raw == "true"
                else:
                    patch[key] = raw
            response = client.director_edit(
                args.ticket_id, patch=patch, reason=args.reason
            )
        elif command == "request_publication":
            response = client.request_publication(
                args.ticket_id, ref=args.ref, commit=args.commit, bundle=args.bundle
            )
        elif command == "resolve_publication":
            response = client.resolve_publication(
                args.ticket_id,
                request_id=args.request_id,
                outcome=args.outcome,
                detail=args.reason,
            )
        elif command == "force_move":
            response = client.force_move(
                args.ticket_id,
                state=args.state,
                assignee=args.assignee,
                suppress_notification=args.suppress_notification,
            )
        elif command == "override_move":
            response = client.override_move(
                args.ticket_id,
                state=args.state,
                assignee=args.assignee,
                notify=not args.no_notify,
            )
        elif command == "workflow_action":
            response = client.workflow_action(args.ticket_id, args.action, write_payload.workflow_payload(args))
        elif command == "add_user_acceptance_relay":
            if args.apply and args.expected_revision is None:
                raise write_client.TicketBoardWriteError("--apply needs --expected-revision, from the preview")
            response = _add_user_acceptance_relay(client, apply=args.apply, expected_revision=args.expected_revision)
        elif command == "set_board_stall_threshold":
            if args.apply and args.expected_revision is None:
                raise write_client.TicketBoardWriteError("--apply needs --expected-revision, from the preview")
            response = _set_board_stall_threshold(client, seconds=args.seconds,
                                                  apply=args.apply, expected_revision=args.expected_revision)
        elif command == "set_workflow_flags":
            patch = write_payload.json_object(args.patch_json, "--patch-json")
            response = client.set_workflow_flags(args.ticket_id, patch)
        elif command in {"documentation_sign_off", "documentation_no_change", "documentation_kick_back"}:
            response = stage_cli.documentation_decision(client, args, command)
        elif command in stage_cli.RESEARCH_COMMANDS:  # SYRD-842
            response = stage_cli.research_command(client, args, command)
        elif command in stage_cli.PLAN_COMMANDS:  # SYRD-843
            response = stage_cli.plan_command(client, args, command)
        elif command in stage_cli.DIRECTOR_COMMANDS:  # SYRD-1082, SYRD-1102
            response = stage_cli.director_command(client, args, command)
        elif command == "set_test_tier":
            response = client.set_workflow_flags(args.ticket_id, test_tier.set_patch(args))
        elif command == "require_documentation":
            response = client.set_workflow_flags(args.ticket_id, {documentation_gate.GATE: not args.off})
        elif command == "submit_to_audit":
            response = client.submit_to_audit(args.ticket_id, commit_hash=args.commit_hash)
        elif command == "submit_to_audit_without_commit":
            response = client.submit_to_audit_without_commit(args.ticket_id, reason=args.reason)
        elif command == "submit_to_inspection":
            response = client.submit_to_inspection(args.ticket_id, commit_hash=args.commit_hash)
        elif command == "implementer_kick_back":
            response = client.implementer_kick_back(args.ticket_id, reason=args.reason)
        elif command == "request_commit_exempt":
            response = client.request_commit_exempt(args.ticket_id, reason=args.reason)
        elif command == "start_task":
            response = client.start_task(args.ticket_id, text=args.text)
        elif command == "complete_task":
            response = client.complete_task(args.ticket_id, text=args.text)
        elif command == "recover_stalled_ticket":
            response = client.recover_stalled_ticket(args.ticket_id, reason=args.reason)
        elif command == "release_external_blocker":
            response = client.release_external_blocker(
                args.ticket_id, ref=args.ref, reason=args.reason, commit=args.commit
            )
        elif command == "claim_next":
            response = client.claim_next()
        elif command == "set_cohort_quota":
            response = client.set_cohort_quota(args.runtime, ceiling=args.ceiling, reason=args.reason,
                                               expires_minutes=args.expires_minutes)
        elif command == "clear_cohort_quota":
            response = client.clear_cohort_quota(args.runtime, reason=args.reason)
        elif command == "clear_provider_hold":
            response = client.clear_provider_hold(args.role, reason=args.reason)
        elif command in ("hold_provider_account", "clear_provider_account_hold"):
            response = getattr(client, command)(args.runtime, reason=args.reason)
        elif command == "pause_work":
            response = client.pause_work(args.mode, reason=args.reason)
        elif command == "resume_work":
            response = client.resume_work(reason=args.reason or "")
        elif command in autonomous_mode_ops.CLI_COMMANDS:
            response = autonomous_mode_ops.dispatch_write(client, args, command)
        elif command == "reopen_project":
            response = client.reopen_project(reason=args.reason)
        elif command == "extend_lease":
            response = client.extend_lease(args.lease, minutes=args.minutes, reason=args.reason)
        elif command == "interrupt_lease":
            response = client.interrupt_lease(args.lease, reason=args.reason)
        elif command == "snooze_reminders":
            response = client.snooze_reminders(args.tickets, until=args.until, reason=args.reason, apply=args.apply)
        elif command == "clear_reminder_snooze":
            response = client.clear_reminder_snooze(
                args.batch, tickets=args.tickets, reason=args.reason, apply=args.apply
            )
        elif command == "approve_size_exception":
            response = client.approve_size_exception(
                args.ticket_id, path=args.path, rationale=args.rationale, standing=args.standing, apply=args.apply
            )
        elif command == "force_fresh_context":
            response = client.force_fresh_context(args.ticket_id, reason=args.reason)
        elif command in {"uat_instructions", "set_uat_instructions"}:
            if args.reconfirm and any((args.do_this, args.you_should_see, args.then_choose)):
                parser.error("uat-instructions: --reconfirm keeps the current steps; give either --reconfirm or new steps")
            response = client.set_uat_instructions(args.ticket_id, do_this=args.do_this or "",
                                                   you_should_see=args.you_should_see or "",
                                                   then_choose=args.then_choose or "", reconfirm=args.reconfirm)
        elif command == "await_user":
            response = client.await_user(args.ticket_id, reason=args.reason, request=args.request)
        elif command == "notify_user":
            response = client.notify_user({"title": args.title, "message": args.message, "ticket": args.ticket.upper(),
                                           "urgent": args.urgent, "reason": args.reason or "", "confirm": args.confirm})
        elif command == "set_audit_return":
            response = client.set_audit_return(args.ticket_id, stage=args.stage, assignee=args.assignee, reason=args.reason)
        elif command == "withdraw_signoff":
            response = client.withdraw_signoff(args.ticket_id, signoff=args.signoff, reason=args.reason)
        elif command == "measure_size":
            response = client.measure_size(args.ticket_id, commit=args.commit)
        elif command == "enable_size_review":
            carried = json.loads(Path(args.carried_file).read_text(encoding="utf-8")) if args.carried_file else []
            response = client.enable_size_review(baseline=args.baseline, carried=carried, apply=args.apply)
        elif command == "request_dependency":
            response = client.request_dependency(
                args.ticket_id, role=args.role, reason=args.reason
            )
        elif command == "await_role":
            response = client.await_role(args.ticket_id, role=args.role)
        elif command == "clear_awaiting_role":
            response = client.clear_awaiting_role(args.ticket_id)
        elif command == "audit_sign_off":
            response = client.audit_sign_off(args.ticket_id, text=args.text, **stage_cli.review_answers.verdict_fields(args), needed_complexity=args.needed_complexity, needed_complexity_reason=str(getattr(args, "needed_complexity_reason", "") or ""))
        elif command in {"audit_kick_back", "audit_documentation_kick_back"}:
            response = client.audit_kick_back(args.ticket_id, reason=args.reason, **stage_cli.review_answers.verdict_fields(args), target_assignee=args.target_assignee, needed_complexity=getattr(args, "needed_complexity", None), needed_complexity_reason=str(getattr(args, "needed_complexity_reason", "") or ""), raise_complexity=bool(getattr(args, "raise_complexity", False)), raise_complexity_reason=str(getattr(args, "raise_complexity_reason", "") or ""), action=command)
        elif command == "director_dat_sign_off":
            response = client.director_dat_sign_off(args.ticket_id, text=args.text)
        elif command == "director_dat_kick_back":
            response = client.director_dat_kick_back(args.ticket_id, reason=args.reason, target_assignee=args.target_assignee)
        elif command in {"user_reopen", "cancel"}:
            response = getattr(client, command)(args.ticket_id, reason=args.reason)
        elif command == "inspector_kick_back":
            response = client.inspector_kick_back(
                args.ticket_id,
                recommendations=args.recommendations,
                target_assignee=args.target_assignee,
            )
        elif command == "mark_done":
            response = client.mark_done(args.ticket_id, commit_hash=args.commit_hash)
        elif command == "set_manually_controlled":
            response = client.set_manually_controlled(args.ticket_id, args.value)
        elif command == "set_blockers":
            response = client.set_blockers(args.ticket_id, **blocker_request.set_blocker_request(args, parser))
        elif command == "set_blocked_reason":
            if args.clear == bool(args.blocked_reason.strip()):
                parser.error("set-blocked-reason: give --blocked-reason with the new text, or --clear")
            response = client.set_blocked_reason(args.ticket_id, args.blocked_reason)
        elif command == "request_blocker_review":
            response = client.request_blocker_review(args.ticket_id, args.ref, args.reason)
        elif command == "restore_reopened":
            response = client.restore_reopened(args.ticket_id, reason=args.reason)
        elif command == "add_comment":
            response = client.add_comment(args.ticket_id, text=args.text, urgent=args.urgent)
        elif command == "edit_fields":
            response = client.edit_fields(args.ticket_id, write_payload.json_object(args.json, "edit-fields --json"))
        elif command == "merge":
            response = client.merge(args.ticket_id, target_id=args.target_id)
        elif command == "dismiss_notification":
            response = client.dismiss_notification(
                args.notification_id,
                ticket_id=args.ticket_id,
                target_role=args.target_role,
                kind=args.kind,
                reason=args.reason,
            )
        else:
            response = getattr(client, command)(args.ticket_id)
    except json.JSONDecodeError as exc:
        print(f"invalid JSON: {exc}", file=sys.stderr)
        return 1
    except write_client.TicketBoardWriteError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if isinstance(response, dict) and response.get("work_pause_notice"): print(str(response["work_pause_notice"]), file=sys.stderr)
    if command in {"merge", "dismiss_notification", "verify_caller", "add_user_acceptance_relay", "set_board_stall_threshold",
                   "snooze_reminders", "clear_reminder_snooze", "claim_next", "approve_size_exception",
                   "enable_size_review", "measure_size", "set_report_intake", "force_fresh_context",
                   "uat_instructions", "extend_lease", "interrupt_lease", "set_cohort_quota", "clear_cohort_quota",
                   "clear_provider_hold", "await_user", "set_audit_return", "report_follow_up", "notify_user",
                   "set_blocked_reason", "request_blocker_review", "hold_provider_account", "restore_reopened",
                   "clear_provider_account_hold", "pause_work", "resume_work", "reopen_project",
                   "set_complexity_config", "autonomous_mode", "set_autonomous_mode", *stage_cli.DIRECTOR_COMMANDS}:
        print(json.dumps(response))
    else:
        print(json.dumps(stage_cli.warned(command, _ticket_from_response(response))))
    return 0
