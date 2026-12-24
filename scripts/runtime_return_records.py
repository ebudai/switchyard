"""A role that returns to a runtime it ran before resumes the conversation it left there (SYRD-622).

Changing a role's runtime sets its record aside as `.superseded`, and the
store keeps only the last two set-asides (`.superseded`, `.superseded.1`).
Live on syrd, 2026-10-21 to 10-24: Inspector went from agy to Copilot for
SYRD-634's acceptance, and back. The switch set aside its agy record
(`ac53bccd`, filed by agy under Inspector's own worktree); Copilot's restarts
each set another aside, and by the switch back both places held Copilot
records. Nothing remembered the agy conversation. Inspector started fresh at
the next two launches, and the User resumed one by hand: Audit's (`f4e8f4e1`),
which agy's map still named for Inspector's worktree after SYRD-638's
incident. SYRD-622's map adoption rightly declined that map, and had nothing
else to go on.

So the switch keeps the record it leaves as `<record>.runtime-<runtime>`: the
conversation the role had on that runtime, replaced only by a later switch
away from the same runtime. When the role next starts on that runtime:

* wanting a resume and with no record, the kept record becomes its record, and
  the checks every record goes through -- SYRD-638's provenance, then the
  resume preflight -- decide; one they refuse is set aside as any is, and the
  kept one is gone, so it is not tried again;
* otherwise -- a record of its own already, or a fresh start asked for -- the
  kept record is dropped: the role has moved on from it on that runtime.

A change of model or effort on the same runtime leaves nothing: the role's
record stays its record, and the conversation it is in goes on with the new
model (SYRD-1086; before, it was set aside and the role started fresh without
a word, and the User resumed four of sapi's by hand). Hermes keeps each role's sessions in its own
home, and nothing is kept for it. Each decision is kept in the pane's resume
history.
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import TYPE_CHECKING

from scripts.session_records import _session_record_at_path_for_role

if TYPE_CHECKING:
    from scripts.team_launcher import ProjectConfig, RoleConfig

KEPT_SUFFIX = ".runtime-"
#: The runtimes whose conversations a launch resumes by id, and so are worth keeping.
KEPT_RUNTIMES = frozenset({"agy", "claude", "claude-sdk", "claude-glm", "codex", "copilot"})


def kept_path(role: RoleConfig, session_dir: Path, runtime: str) -> Path:
    from scripts import team_launcher as launcher

    return session_dir / f"{launcher.session_file_name(role.target)}{KEPT_SUFFIX}{runtime}"


def _record(role: RoleConfig, record: Path, account: str) -> dict | None:
    """The role's record at `record`: as root for `account`, by descriptor from its root, never through a link."""
    from scripts import owner_writes, tenant_paths

    if not account:
        return _session_record_at_path_for_role(role, record)
    try:
        raw = tenant_paths.read_file(owner_writes.owner_root(account, record), str(record))
        parsed = json.loads(raw.decode("utf-8")) if raw is not None else None
    except (tenant_paths.Refused, SystemExit, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return parsed if isinstance(parsed, dict) and str(parsed.get("target") or "") == role.target else None


def is_own_record(role: RoleConfig, session_dir: Path, *, account: str = "") -> bool:
    """Whether the role's record is a conversation of the runtime `role` runs, which its next start resumes."""
    from scripts import team_launcher as launcher
    from scripts.session_provenance import role_runtime, source_runtime

    record = _record(role, session_dir / launcher.session_file_name(role.target), account)
    return (bool(str((record or {}).get("session_id") or "").strip()) and role_runtime(role) in KEPT_RUNTIMES
            and source_runtime(record) == role_runtime(role))


def own_record_text(role: RoleConfig, session_dir: Path) -> str:
    """The role's record as it is, when its next start on the runtime it runs would resume it; '' otherwise."""
    from scripts import team_launcher as launcher

    record = _session_record_at_path_for_role(role, session_dir / launcher.session_file_name(role.target))
    return json.dumps(record) if record is not None and is_own_record(role, session_dir) else ""


def put_record_back(role: RoleConfig, session_dir: Path, text: str) -> None:
    """The record a switch found, back in place: a start its CLI exits on reads as a failed resume and sets the
    conversation aside, and it is the choice that failed, not the conversation (SYRD-1086)."""
    from scripts import team_launcher as launcher

    if text and json.loads(text).get("session_id") != launcher.session_id_for_role(role, session_dir):
        launcher._write_private_json_atomic(session_dir / launcher.session_file_name(role.target), json.loads(text))


def after_switch(config: ProjectConfig, role: RoleConfig, runtime: str) -> str:
    """What becomes of the role's conversation when it is switched to `runtime`, by id: said before it happens
    (SYRD-1086). `role` is the role as it stands before the switch."""
    from scripts import owner_writes
    from scripts import team_launcher as launcher
    from scripts.session_provenance import role_runtime

    now = role_runtime(role) or launcher._role_cli_name(role)
    if owner_writes.root_writes_for(config.run_as_user or launcher.current_user_name()):
        return (f"{role.role} keeps its recorded conversation, if it has one" if now == runtime and now in KEPT_RUNTIMES
                else f"{role.role} starts a fresh conversation")
    session_dir = launcher.role_session_dir(config, role)
    current = launcher.session_id_for_role(role, session_dir)
    if now == runtime:
        if is_own_record(role, session_dir):
            if launcher._uses_fresh_session_per_ticket(role):
                return (f"{role.role} keeps the record of its conversation, {current}; whether its next start resumes "
                        "it is its ticket's to decide, as at any start")
            resumable, why = launcher._resume_preflight_allows_attempt(role, current, session_dir=session_dir)
            if not resumable:
                return (f"{role.role} starts a fresh conversation: {current}, recorded for it, cannot be resumed "
                        f"({why.removeprefix('team-launcher: ') or 'the runtime has nothing stored for it'})")
            return f"{role.role} keeps its conversation, {current}: its next start resumes it on what was chosen"
        return f"{role.role} starts a fresh conversation" + (f"; {current} is set aside" if current else
                                                               ": none is recorded for it")
    leaves = f"; {current}, its {now} conversation, is " + (
        f"kept, and resumes if it returns to {now}" if now in KEPT_RUNTIMES and is_own_record(role, session_dir)
        else "set aside") if current else ""
    back = _session_record_at_path_for_role(role, kept_path(role, session_dir, runtime)) if runtime in KEPT_RUNTIMES else None
    earlier = str((back or {}).get("session_id") or "").strip()
    return (f"{role.role} returns to {earlier}, the conversation it left {runtime} with" if earlier
            else f"{role.role} starts a fresh conversation on {runtime}") + leaves


def keep_left_record(config: ProjectConfig, role: RoleConfig, session_dir: Path, record: Path, *,
                     account: str = "") -> None:
    """Before a runtime switch sets `record` aside, keep it as the role's conversation on the runtime it leaves.

    `role` is the role as now configured. `account`, when root writes for the owner, is whose tree it is: the
    record is then read and the copy written by descriptor from that root, never through a link (SYRD-612).
    """
    from scripts import team_launcher as launcher
    from scripts.session_provenance import role_runtime, source_runtime

    parsed = _record(role, record, account)
    if parsed is None or not str(parsed.get("session_id") or "").strip():
        return
    left = source_runtime(parsed)
    if left not in KEPT_RUNTIMES or left == role_runtime(role):
        return
    launcher._write_private_json_atomic(kept_path(role, session_dir, left), parsed, owner_user=account or None)
    if not account:
        from scripts.role_sessions import _decided

        _decided(role, session_dir, "", "kept_for_return",
                 f"team-launcher: {role.role} leaves {left} with session {parsed['session_id']}; kept to resume "
                 f"if it returns to {left} (SYRD-622)", str(parsed["session_id"]))


def settle_return_record(role: RoleConfig, session_dir: Path, *, resume: bool) -> None:
    """At a start on a runtime the role left before: its kept conversation becomes its record, or is dropped."""
    from scripts import team_launcher as launcher
    from scripts.role_sessions import _decided
    from scripts.session_provenance import role_runtime

    runtime = role_runtime(role)
    if not runtime:
        return
    kept = kept_path(role, session_dir, runtime)
    try:
        info = kept.lstat()
    except OSError:
        return
    record = _session_record_at_path_for_role(role, kept) if stat.S_ISREG(info.st_mode) else None
    session_id = str((record or {}).get("session_id") or "").strip()
    current = launcher.session_id_for_role(role, session_dir)
    if resume and not current and session_id:
        os.replace(kept, session_dir / launcher.session_file_name(role.target))
        _decided(role, session_dir, "", "adopted_return_record",
                 f"team-launcher: {role.role} returns to {runtime} with no record; resuming {session_id}, the "
                 f"session it left {runtime} with, if it is still {role.role}'s (SYRD-622)", session_id)
        return
    kept.unlink(missing_ok=True)
    why = ("it is not a record" if not session_id else f"it has its own record {current}" if current
           else "a fresh session was asked for")
    _decided(role, session_dir, "", "return_record_dropped",
             f"team-launcher: {role.role}'s kept {runtime} session {session_id or kept.name} was dropped: {why}",
             session_id)
