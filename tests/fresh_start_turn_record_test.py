#!/usr/bin/env python3
"""SYRD-1304: a conversation no turn ever began in is nothing lost, and the restart says what its start did.

The provider writes a conversation's file only with its first message, so a refused resume whose file is missing says
nothing about whether anything was lost. The pane's hook keeps the answer: a mark on each conversation its provider
opens, removed at the first sign of a turn. Here the real hook is run as each runtime runs it, and then:
* `noted` says nothing of a refused resume only while that mark stands, so a resume, a compaction, a `claude -p` from
  the role's shell and a conversation the hook never saw opened are all reported;
* `start_outcome` says what the start that came up did, from the launcher's own decision for it: resumed, or fresh.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests"), str(ROOT / "scripts")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

CHECKS = 0


def check(condition: object, detail: str) -> None:
    global CHECKS
    CHECKS += 1
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")


def sid(n: int) -> str:
    return f"{n:08d}-0000-4000-8000-000000001304"


HOOK = ROOT / "scripts" / "ticket-board-pane-idle-hook"


class Pane:
    """One role's pane: its hook run as the provider runs it, against its own state and session store."""

    def __init__(self, base: Path, role: str, *, target: str = "", session_dir: Path | None = None) -> None:
        self.role = SimpleNamespace(role=role, target=target or f"pgu-{role}:0.0", ephemeral=False,
                                    fresh_session_per_ticket=False)
        self.home = base
        self.state = base / "pane-state"
        self.session_dir = session_dir or base / "sessions" / "roles" / role
        self.session_dir.mkdir(parents=True, exist_ok=True)

    def hook(self, state: str, source: str, session: str, *, started: str = "", resumed: str = "",
             explicit: bool = False) -> None:
        """`started` is the SessionStart's source; `resumed` the session the launcher resumed (its pane environment);
        `explicit` passes `--session-id`, as a claude-sdk pane does on every call."""
        env = {"PATH": os.environ["PATH"], "HOME": str(self.home), "TICKET_BOARD_CALLER_ROLE": self.role.role,
               "TICKET_BOARD_URL": "http://127.0.0.1:9"}
        if resumed:
            env["TICKET_BOARD_PANE_SESSION_ID"] = resumed
        argv = [sys.executable, "-B", str(HOOK), state, "--source", source, "--target", self.role.target,
                "--state-dir", str(self.state), "--session-dir", str(self.session_dir), "--stdin-timeout", "5"]
        if source.endswith(("SessionStart", "sessionStart", "on_session_start")):
            argv.append("--record-session")
        if explicit:
            argv += ["--session-id", session]
        payload = {"session_id": session, **({"source": started} if started else {})}
        subprocess.run(argv, input=json.dumps(payload), env=env, capture_output=True, text=True, timeout=60, check=True)

    def opens(self, session: str, source: str = "claude.SessionStart", started: str = "startup", **how: object) -> None:
        self.hook("idle", source, session, started=started, **how)

    def reported(self, session: str, event: str = "preflight_refused") -> bool:
        from scripts import fresh_start_note as note

        path = note.note_path(self.role.target, self.session_dir)
        path.unlink(missing_ok=True)
        note.noted(self.role, self.session_dir, event, session, "team-launcher: not present")
        return path.exists() and json.loads(path.read_text())["session_id"] == session


def main() -> int:
    from scripts import fresh_start_note as note
    from scripts import role_restart
    from scripts.resume_history import append_resume_history, resume_history_path

    target = "pgu-turnless:0.0"
    role = SimpleNamespace(role="turnless", target=target, ephemeral=False, fresh_session_per_ticket=False)
    with tempfile.TemporaryDirectory(prefix="s1304.") as raw:
        base = Path(raw)
        session_dir = base / "history"
        session_dir.mkdir()

        def pane(name: str) -> Pane:
            return Pane(base / name, name)

        # The ticket's case: opened, and no turn since.
        quiet = pane("quiet")
        quiet.opens(sid(1))
        check(quiet.reported(sid(1)) is False,
              "SYRD-1304: a conversation its provider opened, with no turn since, is nothing lost: not reported")
        check(quiet.reported(sid(1), "resume_failed") and quiet.reported(sid(1), "agy_switch_refused"),
              "a failed resume, and a conversation agy left, are reported whatever the turns")
        for how, label in ((("claude.SessionStart", "compact"), "compacted"), (("claude.SessionStart", "resume"), "resumed")):
            quiet.opens(sid(1), how[0], how[1])
            check(quiet.reported(sid(1)) is False, f"still no turn after it was {label}: not reported")
        quiet.hook("idle", "claude.Notification.idle_prompt", sid(1))
        check(quiet.reported(sid(1)) is False, "an idle prompt is no turn: still not reported")
        quiet.opens(sid(2))  # a `claude -p` from a shell in the pane: a foreign session, never this pane's
        check(quiet.reported(sid(1)) is False and quiet.reported(sid(2)) is True,
              "another process's SessionStart changes nothing for the pane's conversation, and is not marked itself")

        # Audit's cases: a conversation that had a turn stays one that had a turn.
        busy = pane("busy")
        busy.opens(sid(1))
        busy.hook("busy", "claude.UserPromptSubmit", sid(1))
        check(busy.reported(sid(1)) is True, "a turn began: reported")
        busy.hook("idle", "claude.Stop", sid(1))
        busy.opens(sid(1), started="resume", resumed=sid(1))  # a restart that resumed it, and nothing said since
        check(busy.reported(sid(1)) is True, "resumed and then idle: still reported")
        busy.opens(sid(1), started="compact", resumed=sid(1))
        check(busy.reported(sid(1)) is True, "compacted: still reported")
        busy.opens(sid(2))
        check(busy.reported(sid(1)) is True, "after a `claude -p` took the pane record's latest SessionStart: reported")

        # Not known is not "no turn".
        check(pane("unseen").reported(sid(3)) is True, "a conversation the hook never saw opened is reported")
        for label, ident in (("an id with a slash", f"../{note.TURNLESS_DIR}/{sid(1)}"), ("a dot", ".")):
            check(note.never_had_a_turn(quiet.session_dir, ident) is False, f"{label} names no conversation")
        old = pane("old")
        old.opens(sid(4), "gemini.SessionStart", "", resumed=sid(4))  # agy names no source, resumed or not
        check(old.reported(sid(4)) is True, "one the launcher resumed is not marked as just opened")
        for record in old.session_dir.glob("*.json"):
            record.unlink()  # the launcher clears the pane's session record before a fresh start
        old.opens(sid(4), "gemini.SessionStart", "")
        check(old.reported(sid(4)) is True, "nor is one already claimed as opened, seen again")
        late = pane("copilot")
        late.opens(sid(5), "copilot.sessionStart", "new")
        check(late.reported(sid(5)) is True, "Copilot's sessionStart comes with its first prompt: never marked")

        # Every runtime's turn, and every other sign of one, removes the mark.
        signs = (("busy", "codex.UserPromptSubmit"), ("busy", "gemini.PreInvocation"), ("busy", "hermes.pre_llm_call"),
                 ("busy", "claude-sdk.UserPromptSubmit"), ("busy", "claude-glm.UserPromptSubmit"),
                 ("busy", "copilot.userPromptSubmitted"), ("blocked", "claude.Notification.permission_prompt"),
                 ("idle", "claude.Stop"), ("idle", "claude.StopFailure"), ("idle", "gemini.PostInvocation"),
                 ("idle", "copilot.agentStop"), ("idle", "hermes.post_llm_call"))
        for n, (state, source) in enumerate(signs):
            one = pane(f"sign{n}")
            one.opens(sid(10 + n))
            check(one.reported(sid(10 + n)) is False, f"{source}: opened and not yet used")
            one.hook(state, source, sid(10 + n))
            check(one.reported(sid(10 + n)) is True, f"{source} is a sign of a turn: reported")

        # A turn counts for the pane's recorded conversation and for the one it names, whichever the hook can tell.
        moved = pane("moved")
        moved.opens(sid(30))
        moved.opens(sid(31), explicit=True)  # a second conversation opened in the pane: both unused
        check(moved.reported(sid(30)) is False and moved.reported(sid(31)) is False, "neither has had a turn")
        moved.hook("busy", "gemini.PreInvocation", sid(30))  # back to the first, with no SessionStart (agy's /resume)
        check(moved.reported(sid(30)) is True, "the conversation the turn names has had one")
        check(moved.reported(sid(31)) is True,
              "and the recorded one is not held to be unused when a turn ran in its pane")
        unnamed = pane("unnamed")
        unnamed.opens(sid(32))
        unnamed.hook("busy", "gemini.PreInvocation", "")
        check(unnamed.reported(sid(32)) is True, "a turn that names no conversation is the recorded one's")

        # A claude-sdk pane passes the session id on every call: only its environment says a session was resumed.
        sdk = pane("sdk")
        sdk.opens(sid(40), "claude-sdk.SessionStart", "startup", explicit=True)
        check(sdk.reported(sid(40)) is False, "a claude-sdk conversation just opened, with no turn: not reported")
        sdk.opens(sid(41), "claude-sdk.SessionStart", "clear", explicit=True, resumed=sid(40))
        check(sdk.reported(sid(41)) is False, "the one a /clear opened in a resumed pane, unused: not reported")
        sdk.hook("busy", "claude-sdk.UserPromptSubmit", sid(41), explicit=True, resumed=sid(40))
        check(sdk.reported(sid(41)) is True, "and once it took a turn: reported")

        # The restart's last line: what the start that came up did, from the launcher's decision for it.
        before = time.time() - 100
        history = resume_history_path(target, session_dir)

        def decide(event: str, conversation: str, at: float) -> None:
            append_resume_history(history, {"by": "launcher", "time": at, "event": event, "session_id": conversation})

        decide("preflight_refused", sid(2), before - 50)  # an earlier start, not this restart's
        check(role_restart.start_outcome(role, session_dir, sid(2), before) == "no start decision was recorded for it",
              "a start that wrote no decision since the restart began is not guessed at")
        decide("preflight_refused", sid(2), before + 1)
        decide("fresh_started", "", before + 2)
        check(role_restart.start_outcome(role, session_dir, sid(2), before)
              == f"it started a fresh conversation; {sid(2)} was not resumed",
              "a fresh start names the conversation it did not resume")
        check(role_restart.start_outcome(role, session_dir, "none recorded", before)
              == "it started a fresh conversation",
              "a fresh start with no conversation recorded names none")
        decide("resumed", sid(3), before + 3)
        check(role_restart.start_outcome(role, session_dir, sid(3), before) == f"it resumed its recorded conversation ({sid(3)})",
              "a resumed start says so, with the conversation it resumed")
        decide("resume_unverified", sid(3), before + 4)
        check(role_restart.start_outcome(role, session_dir, sid(3), before)
              == f"it resumed its recorded conversation ({sid(3)}), which was not verified as running",
              "a resume not yet verified says it is not verified")
        # The last decision of this restart is the one it says, even after an earlier one of it resumed.
        later_dir = base / "later"
        later_dir.mkdir()
        later_history = resume_history_path(target, later_dir)
        append_resume_history(later_history, {"by": "launcher", "time": before + 1, "event": "resumed", "session_id": sid(4)})
        append_resume_history(later_history, {"by": "launcher", "time": before + 2, "event": "fresh_started",
                                              "session_id": ""})
        check(role_restart.start_outcome(role, later_dir, sid(4), before) == f"it started a fresh conversation; {sid(4)} was not resumed",
              "a start that resumed, then started fresh within the restart, says what it ended with")

    print(f"fresh_start_turn_record_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
