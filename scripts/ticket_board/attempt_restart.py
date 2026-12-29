"""An attempt that is not worth repairing is done again, from main and by a stronger model (SYRD-1262).

`ticket-board-write restart-attempt` is Audit's instead of a kick-back, and the Director's while the ticket is in
Implementation or in a review. The database decides who may, takes the ticket back and keeps the record
(`restart_attempt`); it does so with the tries of other models (SYRD-1102) on or off.

The rest is the listener's, at the ticket's next hand-over (complexity_session asks here):

* the model: the level's normal one, or that of a higher level where that was had already. It is worked out each time from
  what had run when the attempt was given up, so a provider on hold never brings the same model back: the ticket waits;
* a model is the same whatever its version, its effort or the CLI it runs in (`model_choice.tier`);
* where nothing stronger is left, or it cannot be started, the ticket goes to the Director (`restart_needs_director`);
* the old attempt's commit gets a ref of its own first, because the branch it is on is used again.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
from pathlib import Path
from typing import Any, Callable, Mapping

OPERATION = "restart_attempt"
OPERATIONS = frozenset({OPERATION})
CLI_COMMANDS = frozenset({OPERATION})
_STATUS = "ticket_board.attempt_restart_status(text)"
_COMMIT = re.compile(r"[0-9a-f]{7,64}\Z")
#: How long the hand-over waits when the stronger model's provider is on hold, or a command still runs in the pane.
WAIT_SECONDS = 60.0
#: The models of one maker, from the weakest.
_FAMILIES = (("haiku", "sonnet", "opus", "fable"), ("helium", "neon"), ("luna", "terra", "sol"))


# -- the board service -------------------------------------------------------------------------------------------

def perform(app: Any, operation: str, payload: dict[str, Any], *, caller_role: str, ticket_id: str | None = None) -> dict[str, Any]:
    """`restart_attempt`: a reason, and from Audit the two measurements every verdict of its carries."""
    from . import review_answers

    if not ticket_id:
        raise ValueError(f"{operation} acts on one ticket, named in the path")
    if set(payload) - {"reason", "problems", "review_effort"}:
        raise ValueError(f"{operation} takes a reason, and from Audit problems and review_effort")
    reason = payload.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError(f"{operation} needs a reason: what is wrong with the attempt as a whole")
    answers = None
    if not _controls(app, caller_role):
        asked = {key: payload[key] for key in ("problems", "review_effort") if key in payload}
        # It is Audit's return of the ticket, and is measured as one.
        answers = review_answers.with_commit(
            app, ticket_id, review_answers.pop(app, ticket_id, "audit_kick_back", asked, caller_role=caller_role))
    elif set(payload) - {"reason"}:
        raise ValueError("problems and review_effort are Audit's to give")
    with app._pg_connect() as conn:
        with conn.transaction():
            app._pg_set_caller_role(conn, caller_role)
            app._pg_call(conn, "SELECT ticket_board.restart_attempt(%s, %s)", (ticket_id, reason.strip()))
            review_answers.record(conn, ticket_id, answers)
    return {"ticket": app.get_ticket(ticket_id)}


def _controls(app: Any, caller_role: str) -> bool:
    """Whether the caller is the Director. The database decides again."""
    from .workflow_config import DIRECTOR_IDENTIFYING_CAPABILITIES

    cfg = app.workflow_configuration() if hasattr(app, "workflow_configuration") else None
    return any(role["name"] == caller_role and role["active"] and DIRECTOR_IDENTIFYING_CAPABILITIES <= set(role["capabilities"])
               for role in (cfg or {}).get("roles", []))


# -- the command -------------------------------------------------------------------------------------------------

def add_parsers(subparsers: Any, free_text: Callable[..., Any]) -> None:
    not_for = ("not for a list of findings: those go back with audit-kick-back, and the implementer repairs them")
    parser: argparse.ArgumentParser = subparsers.add_parser(
        "restart-attempt",
        help="Audit, instead of a kick-back, or the Director in Implementation or a review: the attempt misses the point or is "
             f"broken throughout, so it is done again from main in a new session of a stronger model; {not_for}",
        description="Give up a ticket's attempt because it is not worth repairing: it misses the point, or is broken throughout. "
                    f"This is {not_for}. The ticket goes back to its implementer in a new session, on a stronger model, which "
                    "starts from main and gets the ticket and your reason. The old commit stays reachable. A second time, and "
                    "where there is no stronger model, the ticket goes to the Director instead.")
    parser.add_argument("ticket_id")
    free_text(parser, "--reason", required=True,
              help="what is wrong with the attempt as a whole; the new session reads it before it starts")
    group = parser.add_argument_group("review measurements", "Audit gives both, as with every verdict; the Director neither")
    group.add_argument("--problems", type=int, default=None, metavar="N", help="how many problems you found that must be fixed")
    group.add_argument("--review-effort", choices=("less", "normal", "more"), default=None,
                       help="this review's effort, compared with what is usual for a ticket of this complexity level")


def run_cli_command(client: Any, args: argparse.Namespace) -> dict[str, Any]:
    return client.restart_attempt(args.ticket_id, reason=args.reason, problems=args.problems, review_effort=args.review_effort)


# -- the listener ------------------------------------------------------------------------------------------------

def _value(conn: Any, call: str, parameters: tuple[Any, ...]) -> Any:
    row = conn.execute(f"SELECT ticket_board.{call} AS answer", parameters).fetchone()
    value = (row["answer"] if isinstance(row, dict) else row[0]) if row else None
    if isinstance(value, (bytes, bytearray, memoryview)):
        value = bytes(value).decode("utf-8", errors="replace")
    return json.loads(value) if isinstance(value, str) and value[:1] in "{[" else value


def status(conn: Any, ticket_id: str) -> dict[str, Any] | None:
    """The ticket's last restart; None where there was none, and on a board from before them."""
    row = conn.execute("SELECT to_regprocedure(%s) IS NOT NULL AS present", (_STATUS,)).fetchone()
    present = row.get("present") if isinstance(row, dict) else row and row[0]
    if present is not True:
        return None
    found = _value(conn, "attempt_restart_status(%s)", (ticket_id,))
    return found if isinstance(found, dict) else None


def begins(restart: Mapping[str, Any] | None) -> bool:
    """Whether what is handed over now is the start of the new attempt."""
    return bool(restart) and not restart.get("submitted")


def was_had(restart: Mapping[str, Any], model: str) -> bool:
    from .model_choice import tier

    return bool(model) and tier(model) in {tier(one["model"]) for one in restart.get("had") or []}


def unfit(restart: Mapping[str, Any] | None, model: str) -> bool:
    """Whether what a pane runs is no model for a ticket that is done again: one that was had, one that is weaker than
    that, or one that cannot be seen. A pane may have been given it for another ticket."""
    return bool(restart) and (not model or was_had(restart, model) or any(_weaker(model, one["model"]) for one in restart.get("had") or []))


def ends(plan: Mapping[str, Any]) -> bool:
    """Whether the ticket goes to the Director when its stronger model cannot be started, and not to what the pane runs.
    Once the Director has decided, it goes on with what there is."""
    restart = plan.get("restart")
    return bool(restart) and restart["outcome"] == "again" and unfit(restart, plan["cur_model"])


def waits(plan: Mapping[str, Any], keep: str = "") -> str:
    """Why a hand-over waits now, or "": its model cannot be had at the moment, and the pane's is no model for it. A held
    provider, a saved model that could not be read this once, and a running command (`keep`) all pass."""
    restart, here = plan.get("restart"), unfit(plan.get("restart"), plan.get("cur_model") or "")
    if plan.get("config_read_error"):
        return str(plan["error"]) if here or begins(restart) else ""
    return str(plan.get("wait") or (keep if here and not plan.get("error") and not plan.get("matches") else ""))


def _weaker(model: str, than: str) -> bool:
    from .model_choice import tier

    for family in _FAMILIES:
        if tier(model) in family and tier(than) in family:
            return family.index(tier(model)) < family.index(tier(than))
    return False


def stronger(restart: Mapping[str, Any], level: int | None, resolve: Callable[[int | None], Any]) -> tuple[Any, bool]:
    """What the new attempt runs on, and whether it is a model that had no try at this ticket. `resolve` gives a level's
    normal setting. Without one that is new, the strongest there is: for a ticket the Director gives out again."""
    last = None
    for one in (level, *range((level or 0) + 1, 4)):
        last = resolve(one)
        if last.model and not was_had(restart, last.model) and not any(
                _weaker(last.model, had["model"]) for had in restart.get("had") or []):
            return last, True
    return last, False


def to_director(conn: Any, restart: Mapping[str, Any], why: str) -> bool:
    return bool(_value(conn, "restart_needs_director(%s, %s, %s)", (restart["ticket_id"], restart["number"], why)))


def _git(where: Path, *args: str) -> bool:
    try:
        return subprocess.run(["git", "-C", str(where), *args], stdin=subprocess.DEVNULL, capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def keep(session_clear: Any, conn: Any, restart: dict[str, Any]) -> None:
    """Give the old attempt's commit a ref of its own: what was submitted, or where its pane's checkout stands."""
    if restart.get("kept_ref"):
        return
    from . import commit_repos, session_context

    checkout = session_context.current_checkout(session_clear.gate(), str(restart["role"])) or {}
    commit = str(restart.get("commit_hash") or checkout.get("head") or "").strip().lower()
    if not _COMMIT.fullmatch(commit):
        return
    places = [Path(str(checkout["cwd"]))] if checkout.get("cwd") else []
    try:
        places += commit_repos.commit_git_dirs_for_project()
    except (OSError, ValueError, RuntimeError) as exc:
        session_clear.logger.warning("cannot tell the repositories of %s: %s", restart["ticket_id"], exc)
    ref = f"refs/switchyard/attempts/{restart['ticket_id']}/{restart['number']}"
    for place in places:
        if place.is_dir() and _git(place, "cat-file", "-e", f"{commit}^{{commit}}") and _git(place, "update-ref", ref, commit):
            _value(conn, "note_restart_kept(%s, %s, %s, %s)", (restart["ticket_id"], restart["number"], commit, ref))
            restart.update(kept_commit=commit, kept_ref=ref)
            return
    said = session_clear.__dict__.setdefault("_attempts_not_kept", set())
    if ref not in said:  # the hand-over comes by here every few seconds while the pane is relaunched
        said.add(ref)
        session_clear.logger.warning("the given-up attempt at %s, %s, has no ref of its own: no repository has it", restart["ticket_id"], commit)


def handoff(conn: Any, ticket_id: str, target_role: str, kind: str, message: str) -> str:
    """The hand-off of the new attempt: where to start, why, and where the old one is."""
    if kind != "transition":
        return message
    try:
        restart = status(conn, ticket_id)
    except Exception:  # the notice itself is never held back by what is said with it
        return message
    if not begins(restart) or restart.get("holder") != target_role:
        return message
    commit = restart.get("kept_commit") or restart.get("commit_hash")
    where = f"The old attempt is commit {commit}" + (f", kept as {restart['kept_ref']}" if restart.get("kept_ref") else "") if commit else \
        "The old attempt has no commit that the board knows"
    begin = (f"{ticket_id} is being done again: an earlier attempt was given up as not worth repairing. The new one was begun already, "
             "so go on with that if you find its work, and otherwise start") if restart.get("given") else (
        f"Do {ticket_id} again from the start: an earlier attempt was given up as not worth repairing. Start")
    return (f"{message.rstrip()}\n\n{begin} from the current main, not from that attempt's branch. If your worktree has uncommitted changes of it, commit them on "
            f"its branch first. {where}; you need not use any of it.\n\nWhy it was given up ({restart['by_role']}): {restart['reason']}")
