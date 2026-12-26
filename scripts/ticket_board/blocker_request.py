"""What `set-blockers` sends to the board (SYRD-1171).

Kept apart from the command line's parser so the parser module stays within its size budget. `--clear` sends an
empty list and an empty reason, which is what removes a ticket's blockers; the board refuses it while an external
or operator blocker stands and names `release-external-blocker`, which ends that one. Without `--clear`,
`--blocked-by` and a reason are both required, as they always were.
"""

from __future__ import annotations

from typing import Any


def set_blocker_request(args: Any, parser: Any) -> dict[str, Any]:
    """The keyword arguments for `client.set_blockers`, or a refusal through `parser.error`."""
    if args.clear:
        if args.blocked_by is not None or args.blocked_reason.strip():
            parser.error("set-blockers --clear removes every blocker and its reason: give it alone, "
                         "without --blocked-by or --blocked-reason")
        return {"blocked_by": [], "blocked_reason": ""}
    if args.blocked_by is None:
        parser.error("set-blockers needs --blocked-by to set blockers, or --clear to remove them")
    if not args.blocked_reason.strip():
        parser.error("--blocked-reason (or --blocked-reason-file) is required and must not be empty; "
                     "to remove the blockers instead, give --clear alone")
    return {"blocked_by": list(args.blocked_by), "blocked_reason": args.blocked_reason}
