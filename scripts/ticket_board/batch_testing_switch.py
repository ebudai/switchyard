"""`ticket-board-write batch-testing`: the Director turns batch testing on, changes it or turns it off (SYRD-1223).

    ticket-board-write batch-testing on [--every N] [--run CMD] [--rerun CMD] [--check NAME=CMD]... [--pick CMD] [--dry-run]
    ticket-board-write batch-testing off [--dry-run]

It changes `batch_testing` in the board's live workflow document and nothing else in it, whether the document was made by
Switchyard or is kept by hand, and applies through the board's own validation and revision check. Each role currently
holding active work in Implementation or a review is told once, right away (past any running background command once its
turn is over and its composer is empty), and the next hand-off of each role says the new rule; nobody is restarted. `on`
keeps what is declared already and changes what it is given; an empty value takes a command out. `--dry-run` writes
nothing. Either way the answer shows the declaration before and after, and the sentence each role gets. Turning it off
keeps the record of batches, and the answer has the command that brings the same declaration back.
"""

from __future__ import annotations

import argparse
import shlex
from typing import Any

try:
    from . import batch_rule, review_trials, workflow_relays, write_client
    from .batch_detective import detective_role
except ImportError:  # pragma: no cover - `python write_cli.py` runs outside the package
    import batch_rule  # type: ignore[no-redef]
    import review_trials  # type: ignore[no-redef]
    import workflow_relays  # type: ignore[no-redef]
    import write_client  # type: ignore[no-redef]
    from batch_detective import detective_role  # type: ignore[no-redef]

COMMAND = "batch_testing"
KEY = "batch_testing"
DEFAULT_EVERY = 5
#: The commands the document holds, in the order they are shown.
LINES = ("run", "rerun", "pick")


def _check(value: str) -> dict[str, str] | None:
    if not value.strip():
        return None
    name, found, command = value.partition("=")
    if not found or not name.strip() or not command.strip():
        raise argparse.ArgumentTypeError(f"{value!r} is not NAME=COMMAND")
    return {"name": name.strip(), "run": command.strip()}


def add_write_parser(subparsers: Any) -> None:
    if not review_trials.offered():
        return
    parser = subparsers.add_parser(
        "batch-testing", help="turn testing in batches on (or change it) or off for this project: each ticket runs only the "
                              "tests it touches, and main is tested whole once for several tickets; --dry-run shows it")
    parser.add_argument("switch", choices=("on", "off"))
    parser.add_argument("--every", type=int, default=None, metavar="N",
                        help=f"tickets finished per batch, 1 to 99; default: what is declared, else {DEFAULT_EVERY}")
    parser.add_argument("--run", default=None, metavar="CMD",
                        help="the shell line that runs every test; with it a program runs the batches")
    parser.add_argument("--rerun", default=None, metavar="CMD", help="the shell line that runs one suite, its name added at the end")
    parser.add_argument("--check", dest="checks", action="append", type=_check, default=None, metavar="NAME=CMD",
                        help="another command of each batch, after --run; repeat it for each. Replaces all that are declared; "
                             "empty takes them out")
    parser.add_argument("--pick", default=None, metavar="CMD",
                        help="the shell line an implementer picks a ticket's tests with; without it the rule is said in words")
    parser.add_argument("--dry-run", action="store_true", help="show what would change and what each role would be told; write nothing")


def declared(before: dict[str, Any] | None, args: argparse.Namespace) -> dict[str, Any] | None:
    """`batch_testing` as it is to be, from what it is and what was asked; None for off."""
    if args.switch == "off":
        return None
    after = dict(before or {})
    after["every"] = args.every if args.every is not None else after.get("every", DEFAULT_EVERY)
    for key in LINES:
        value = getattr(args, key)
        if value is not None:
            after[key] = value.strip()
            if not after[key]:
                del after[key]
    if args.checks is not None:
        after["checks"] = [check for check in args.checks if check]
        if not after["checks"]:
            del after["checks"]
    return after


def told(declaration: dict[str, Any] | None) -> dict[str, str] | str:
    """What each hand-off says beside what it said before, by who gets it."""
    if declaration is None:
        return "nothing about batches: hand-offs are as they were without batch testing"
    commands = {"run": declaration.get("run"), "pick": declaration.get("pick")}
    return {
        "implementer": batch_rule.sentence(batch_rule.IMPLEMENTATION, **commands),
        "audit": batch_rule.sentence(batch_rule.REVIEW, **commands),
        "implementer, test tier full": batch_rule.sentence(batch_rule.IMPLEMENTATION, full=True, **commands),
        "audit, test tier full": batch_rule.sentence(batch_rule.REVIEW, full=True, **commands),
    }


def turn_on_command(declaration: dict[str, Any]) -> str:
    """The command that declares this again."""
    words = ["ticket-board-write", "batch-testing", "on", "--every", str(declaration.get("every", DEFAULT_EVERY))]
    for key in LINES:
        if declaration.get(key):
            words += [f"--{key}", declaration[key]]
    for check in declaration.get("checks") or []:
        words += ["--check", f"{check['name']}={check['run']}"]
    return shlex.join(words)


def run_write(client: Any, args: argparse.Namespace) -> dict[str, Any]:
    if args.switch == "off" and any(getattr(args, key) is not None for key in ("every", "checks", *LINES)):
        raise write_client.TicketBoardWriteError("batch-testing off takes no other option than --dry-run")
    client = client.pinned_to_resolved_endpoint()
    current = client.read_workflow()
    document, revision = current.get("document"), current.get("revision")
    if not isinstance(document, dict) or type(revision) is not int:
        raise write_client.TicketBoardWriteError(
            "this board runs no declared workflow, so there is nothing to declare batch testing in. Adopt one first: "
            "`switchyard adopt-workflow <project>` shows it and names the steps")
    before = document.get(KEY) if isinstance(document.get(KEY), dict) else None
    after = declared(before, args)
    updated = {key: value for key, value in document.items() if key != KEY}
    if after is not None:
        updated[KEY] = after
    answer: dict[str, Any] = {"before": before or "off", "after": after or "off", "told": told(after), "applied": False,
                              "revision": revision, "before_digest": workflow_relays.document_digest(document)}
    if after is None and before is not None:
        answer["back_on_with"] = turn_on_command(before)
    if after is None and (detective_role(document) or {}).get("active"):
        answer["detective"] = ("still on, with nothing to judge while no batches run; `switchyard detective-role "
                               f"{document.get('project') or '<project>'} disable` turns it off too")
    if after == before:
        return {**answer, "unchanged": True}
    answer["after_digest"] = workflow_relays.document_digest(updated)
    client.configure_workflow(updated, expected_revision=revision, dry_run=True, same_endpoint=True)  # refuses or passes
    if args.dry_run:
        return answer
    applied = client.configure_workflow(updated, expected_revision=revision, dry_run=False, same_endpoint=True)
    return {**answer, "applied": True, "revision_after": applied.get("revision")}
