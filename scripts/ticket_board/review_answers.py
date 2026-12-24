"""The review measurements a verdict carries (SYRD-1082).

Every verdict of Audit's answers two short questions: how many problems must be fixed, and whether the review took
less, normal or more effort than usual for a ticket of this level. The Director says how many problems Audit missed
when it returns a ticket from Final Sign-Off. The board keeps them, with the commit the verdict was about, apart from
the ticket: they are in no document, comment or notice.

The commit's base on main is kept too, so that a kick-back that was only for a rebase can be told from other rounds,
and counts against nobody (SYRD-1137).
"""

from __future__ import annotations

import argparse
from typing import Any, Callable

#: Audit's verdicts, each of which carries both answers.
VERDICTS = frozenset({"audit_sign_off", "audit_kick_back", "audit_documentation_kick_back"})
EFFORTS = ("less", "normal", "more")
_MOST = 999


def _count(value: Any, name: str) -> int:
    if type(value) is not int or not 0 <= value <= _MOST:
        raise ValueError(f"{name} is a whole number from 0 to {_MOST}, not {value!r}")
    return value


def add_verdict_arguments(parser: argparse.ArgumentParser) -> None:
    group = parser.add_argument_group("review measurements", "how much review tickets need; every verdict gives both")
    group.add_argument("--problems", type=int, required=True, metavar="N",
                       help="how many problems you found that must be fixed; 0 for none. A parent main has left behind is "
                            "not one: the Publisher, where it runs, moves an approved change onto the new main itself")
    group.add_argument("--review-effort", choices=EFFORTS, required=True,
                       help="this review's effort, compared with what is usual for a ticket of this complexity level")


def verdict_fields(args: argparse.Namespace) -> dict[str, Any]:
    return {"problems": args.problems, "review_effort": args.review_effort}


def add_final_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--missed-problems", type=int, default=None, metavar="N",
                        help="returning a ticket from Final Sign-Off: how many problems Audit missed; 0 for none")


def _closes_from(cfg: dict[str, Any], state: str) -> bool:
    """Whether `state` is Final Sign-Off: the review stage a ticket is closed from, and not Audit's."""
    kind = next((s.get("kind") for s in cfg.get("stages", []) if s["name"] == state), None)
    actions = {t["action"] for t in cfg.get("transitions", []) if t["from"] == state}
    return kind == "review" and "mark_done" in actions and "audit_sign_off" not in actions


def _is_final_return(app: Any, ticket: Callable[[], dict[str, Any]], action: str, target: str) -> bool:
    """Whether `action` takes the ticket from Final Sign-Off to an implementer; `target` tells a route's moves apart."""
    cfg = app.workflow_configuration() if hasattr(app, "workflow_configuration") else None
    if not cfg:
        return False
    work = {s["name"] for s in cfg["stages"] if s.get("kind") == "implementation"}
    leaves = {t["from"] for t in cfg["transitions"]
              if t["action"] == action and t["to"] in work and target in ("", t["to"]) and _closes_from(cfg, t["from"])}
    return bool(leaves) and ticket()["state"] in leaves


def pop(app: Any, ticket_id: str, action: str, payload: dict[str, Any], *, caller_role: str) -> dict[str, Any] | None:
    """Take this verdict's answers out of its payload, or refuse the verdict before anything runs."""
    problems, effort = payload.pop("problems", None), payload.pop("review_effort", None)
    missed = payload.pop("missed_problems", None)
    if action in VERDICTS:
        if missed is not None:
            raise ValueError("missed_problems is the Director's, on a return from Final Sign-Off")
        if problems is None or effort is None:
            raise ValueError(
                f"{action} needs both review measurements: problems (--problems N, how many problems must be fixed; 0 for "
                "none) and review_effort (--review-effort less|normal|more, compared with what is usual for a ticket "
                "of this complexity level)")
        if effort not in EFFORTS:
            raise ValueError(f"review_effort is one of {', '.join(EFFORTS)}, not {effort!r}")
        return {"action": action, "problems": _count(problems, "problems"), "effort": effort, "missed": None}
    if problems is not None or effort is not None:
        raise ValueError(f"{action} is not a verdict of Audit's: it takes no problems or review_effort")
    if not _is_final_return(app, lambda: app.get_ticket(ticket_id), action, str(payload.get("target") or "")):
        if missed is not None:
            raise ValueError("missed_problems goes with a return from Final Sign-Off, and this is not one")
        return None
    if missed is None:
        if caller_role == "user":  # the board page's own return asks nothing new
            return None
        raise ValueError(f"{action} returns a ticket from Final Sign-Off: say how many problems Audit missed "
                         "(--missed-problems N, or missed_problems in the payload; 0 for none)")
    return {"action": action, "problems": None, "effort": None, "missed": _count(missed, "missed_problems")}


def _base(app: Any, commit: str) -> str | None:
    """The commit's base on main, or None: a cache that cannot say never holds up a verdict."""
    from . import file_size_policy as policy, size_review

    try:
        reader = size_review._reader(app)
        return policy.merge_base(reader, size_review._main_commit(reader), policy.resolve(reader, commit))
    except (policy.ScanError, OSError, ValueError):
        return None


def with_commit(app: Any, ticket_id: str, answers: dict[str, Any] | None) -> dict[str, Any] | None:
    """The answers, and what they are about. Before the move: a move may change the ticket's commit."""
    if answers is None:
        return None
    commit = str(app.get_ticket(ticket_id).get("commit_hash") or "").strip()
    return {**answers, "commit": commit, "base": _base(app, commit) if commit and answers["missed"] is None else None}


def record(conn: Any, ticket_id: str, answers: dict[str, Any] | None) -> None:
    """In the verdict's own transaction, as its caller. A board without the migration has nowhere to keep them."""
    if answers is None:
        return
    signature = "ticket_board.record_review_answers(text,text,integer,text,integer,text,text)"
    row = conn.execute("SELECT to_regprocedure(%s) IS NOT NULL AS present", (signature,)).fetchone()
    if not (row["present"] if isinstance(row, dict) else row[0]):
        return
    conn.execute("SELECT ticket_board.record_review_answers(%s, %s, %s, %s, %s, %s, %s)",
                 (ticket_id, answers["action"], answers["problems"], answers["effort"], answers["missed"],
                  answers["commit"], answers["base"]))
