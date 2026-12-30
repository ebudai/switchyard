"""A role that had a conversation to resume, starting a fresh one instead, is told to the Director (SYRD-950).

rlg's 2026-12-01 launch started roles fresh with nothing anywhere but a line on the launching terminal and an entry in
the pane's own resume history, which only the tenant's account can read. Every start decision passes through
`role_sessions._decided`; this keeps the ones that mean a conversation the role had is not in its new pane:

* the provider's store does not hold the recorded conversation, or its provenance refuses it (`preflight_refused`);
* SYRD-638's refusal of a conversation that is not the role's (`foreign_*`);
* a resume that failed, after which the launcher starts it fresh (`resume_failed`);
* no record at all, though the role's own resume history shows a session it resumed before (its record went missing);
* a record resumed though its agy had moved to another conversation in its worktree, which the record refused and the
  launcher could not take (`agy_switch_refused`): reported though that pane resumes.

A `preflight_refused` whose conversation no turn ever began in is not reported (SYRD-1304): the provider writes a
conversation's file only with its first message, so a missing file alone proves nothing. The pane's hook keeps a mark
for such a conversation (`never_had_a_turn`); without the mark it is not known, and reported.

Not these, which are deliberate or have nothing to lose: a fresh session per ticket, an ephemeral role, a ticket
boundary's cutover, a start that asked for a fresh one, and a role's first start. Nor a first start on a runtime the
role was switched to: the session it resumed before is the one the switch kept for its return to the runtime it left
(SYRD-622's `<record>.runtime-<runtime>`), which the runtime it runs now never had to resume (SYRD-1008). The note is left in the role's own
session store (`<target>.fresh_start`, never on the pane's command line, where a session id would read as a resume);
the next fresh pane's runtime registration takes it to the board and removes it; a pane that resumes removes it
unsent. The board tells the Director once per role and conversation (`ticket_board.note_fresh_start`).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from scripts.team_launcher import RoleConfig

NOTE_SUFFIX = ".fresh_start"
#: Where the pane's hook marks a conversation no turn has begun in (`ticket-board-pane-idle-hook`, SYRD-1304).
TURNLESS_DIR = "turnless-conversations"
#: The start decisions that leave a role's conversation behind.
REPORTED_EVENTS = frozenset({"preflight_refused", "resume_failed", "agy_switch_refused"})
#: Reported though the pane resumes: it resumed a conversation its provider had left (scripts/agy_last_conversation.py).
RESUMED_STALE_EVENTS = frozenset({"agy_switch_refused"})
REPORTED_PREFIX = "foreign_"
#: History entries that show the role had a conversation of its own.
OWN_SESSION_EVENTS = frozenset({"resumed", "resume_unverified", "adopted_conversation"})
MAX_DETAIL = 500



def note_path(target: str, session_dir: Path) -> Path:
    from scripts.session_records import session_file_name

    return Path(session_dir).expanduser() / f"{session_file_name(target).removesuffix('.json')}{NOTE_SUFFIX}"


def _earlier_session(role: RoleConfig, session_dir: Path) -> str:
    from scripts.resume_history import read_resume_history

    for entry in reversed(read_resume_history(role.target, session_dir)):
        if entry.get("event") in OWN_SESSION_EVENTS and str(entry.get("session_id") or "").strip():
            return str(entry["session_id"]).strip()
    return ""


def _kept_for_another_runtime(role: RoleConfig, session_dir: Path, session_id: str) -> bool:
    """Whether `session_id` is the conversation a runtime switch kept for the role's return to a runtime it does not
    run now (SYRD-622). `set-role-runtime app --cli agy` kept app's Claude conversation and set its record aside, and
    agy's first start, finding no record, told the Director app had started fresh instead of resuming it (SYRD-1008).
    The kept record says which runtime it is for, and it is written whoever runs the switch; one that cannot be read is
    not kept."""
    from scripts.runtime_return_records import KEPT_RUNTIMES, kept_path
    from scripts.session_provenance import role_runtime
    from scripts.session_records import _session_record_at_path_for_role

    for runtime in sorted(KEPT_RUNTIMES - {role_runtime(role)}):
        try:
            record = _session_record_at_path_for_role(role, kept_path(role, session_dir, runtime))
        except ValueError:  # not UTF-8
            record = None
        if str((record or {}).get("session_id") or "").strip() == session_id:
            return True
    return False


def never_had_a_turn(session_dir: Path, session_id: str) -> bool:
    """Whether the pane's own record shows that no turn was ever begun in conversation `session_id` (SYRD-1304).

    The pane's hook marks a conversation its provider opens (`turnless-conversations/<id>` in the role's session store)
    and removes the mark at the first sign of a turn. A resume, a compaction and the start's pane-state seed leave it
    as it is. No mark means not known, which is reported: a conversation with turns, and one opened before the hooks
    kept the mark, look the same here.
    """
    if not session_id or "/" in session_id or session_id in (".", ".."):
        return False
    return (Path(session_dir).expanduser() / TURNLESS_DIR / session_id).is_file()


def noted(role: RoleConfig, session_dir: Path, event: str, session_id: str = "", detail: str = "") -> None:
    """From `_decided`: keep a start decision that leaves the role's conversation behind, for its next fresh pane."""
    if getattr(role, "ephemeral", False) or getattr(role, "fresh_session_per_ticket", False):
        return
    if event == "no_record":
        session_id = _earlier_session(role, session_dir)
        if not session_id:
            return  # a first start: nothing to lose
        if _kept_for_another_runtime(role, session_dir, session_id):
            return  # a first start on the runtime a switch chose: that session waits for its own (SYRD-1008)
        detail = f"its record of {session_id}, a session it resumed before, is gone; started a fresh one"
    elif event == "preflight_refused" and never_had_a_turn(session_dir, session_id):
        return  # SYRD-1304: nothing it held is lost, and its missing file is no sign that it was
    elif not (event in REPORTED_EVENTS or event.startswith(REPORTED_PREFIX)) or not session_id:
        return
    note = {"event": event, "session_id": session_id[:128], "detail": " ".join(detail.split())[:MAX_DETAIL]}
    path = note_path(role.target, session_dir)
    try:
        staged = path.with_name(f".{path.name}.tmp")
        staged.write_text(json.dumps(note, sort_keys=True), encoding="utf-8")
        staged.replace(path)
    except OSError:
        pass  # the start itself never depends on its report


def resuming(role: RoleConfig, session_dir: Path) -> None:
    """A pane that resumes: a note left by an earlier start of this role is not about it, and goes unsent -- unless it
    says the conversation resumed is one its provider had left, which is this resume's to report."""
    path = note_path(role.target, session_dir)
    try:
        if json.loads(path.read_text(encoding="utf-8")[:4096]).get("event") in RESUMED_STALE_EVENTS:
            return
    except (OSError, ValueError, AttributeError):
        pass
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def take(target: str, session_dir: str) -> dict[str, str] | None:
    """For the runtime registration: the note this fresh pane's start left, removed as it is read and bounded; None when
    there is none."""
    path = Path(session_dir).expanduser() / f"{''.join(ch if ch.isalnum() or ch in '.-' else '_' for ch in target)}{NOTE_SUFFIX}"
    try:
        raw = path.read_text(encoding="utf-8")[:4096]
        path.unlink(missing_ok=True)
    except OSError:
        return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    note = {key: " ".join(str(parsed.get(key) or "").split())[:limit]
            for key, limit in (("event", 64), ("session_id", 128), ("detail", MAX_DETAIL))}
    return note if note["event"] and note["session_id"] else None
