#!/usr/bin/env python3
"""SYRD-1008: a deliberate runtime switch is not told to the Director as a role that lost its conversation.

syrd, 2026-12-08: `switchyard set-role-runtime syrd app --cli agy --model gemini-4-neon-high`, then the same for ops.
Each switch said "<role> leaves claude with session <id>; kept to resume if it returns to claude (SYRD-622)" and agy
started fresh, as intended -- and minutes later the Director was told, for each, "<role> started a fresh conversation
at its launch instead of resuming <id> (no_record): its record of <id>, a session it resumed before, ...", naming the
Claude conversation the switch had set aside. SYRD-950's note looked back through the pane's resume history for the
last session the role resumed, and the history does not say which runtime that was.

Replayed here through the real switch step (`role_runtime._restart_worker` on a stopped role, which keeps the record it
leaves and sets it aside, as the live switch does) and the real starts (`_start_role_session`), over provider stores in
a test home shaped as each provider writes them. tmux is stood in for and refuses anything that types into a pane; no
live home, store or board is read. What the Director would be told is the note the start leaves for its pane's runtime
registration (`fresh_start_note`), which the board turns into that notice.
"""

from __future__ import annotations

import getpass
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import redirect_stderr
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

CHECKS = 0
RUNTIMES = {"agy": {"cli": ["agy"], "resume_mode": "flag", "resume_flag": "--conversation"},
            "claude": {"cli": ["claude"], "resume_mode": "flag", "resume_flag": "--resume"}}
HOOK_SOURCES = {"agy": "gemini.SessionStart", "claude": "claude.SessionStart"}
ROLE = "inspector"


def check(condition: object, detail: str) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


def sid(n: int) -> str:
    return f"{n:08d}-0000-4000-8000-000000001008"


class Tmux:
    """tmux stood in for: every session is stopped until started here; anything that types into a pane is refused."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(self, args, **_kwargs):
        args = [str(a) for a in args]
        self.calls.append(args)
        if args[:1] != ["tmux"] or args[1] in ("send-keys", "paste-buffer", "load-buffer", "set-buffer"):
            raise AssertionError(f"refused: {args}")
        if args[1] == "has-session":
            return subprocess.CompletedProcess(args, 1, "", "")
        return subprocess.CompletedProcess(args, 0, "", "")

    def started(self) -> str:
        return " ".join(call[-1] for call in self.calls if call[1:2] == ["new-session"])


class Pane:
    """One role of a pgu-shaped tenant in a test home: its runtime, its provider stores, its switch and its starts."""

    def __init__(self, work: Path) -> None:
        from scripts import team_launcher as launcher

        self.launcher = launcher
        self.work = work
        self.home = work / "home"
        self.home.mkdir()
        os.environ["HOME"] = str(self.home)
        self.raw = json.loads((ROOT / "config" / "team-launcher" / "pgu.json").read_text(encoding="utf-8"))
        self.raw["run_as_user"] = getpass.getuser()
        for role in self.raw["roles"]:
            role["workdir"] = str(work / "worktrees" / role["role"])
        layout = ROOT / "config" / "team-launcher" / self.raw["layout"]
        shutil.copy(layout, work / layout.name)
        self.shared = self.home / ".local" / "state" / "pgu-ticket-board" / "pane-sessions"
        self.state = work / "pane-state"
        self.runtime = "claude"
        self.agy_root = self.home / ".gemini" / "antigravity-cli"
        launcher.AGY_CONVERSATION_ROOT = self.agy_root  # set at import from the real HOME: never the live store
        launcher.live_command_matches_role = lambda role, runner=None: True
        launcher.RESUME_STARTUP_TIMEOUT_SECONDS = 0.3
        launcher.RESUME_STARTUP_POLL_SECONDS = 0.05

    def config(self):
        for role in self.raw["roles"]:
            if role["role"] == ROLE:
                for key in ("cli", "resume_mode", "resume_subcommand", "resume_flag", "model"):
                    role.pop(key, None)
                role.update(RUNTIMES[self.runtime])
        path = self.work / "pgu.json"
        path.write_text(json.dumps(self.raw), encoding="utf-8")
        return replace(self.launcher.load_project_config("pgu", path), session_dir=self.shared,
                       role_state_isolation=True, desktop_access={"mode": "headless"})

    def role(self):
        return next(r for r in self.config().roles if r.role == ROLE)

    def store(self) -> Path:
        path = self.launcher.role_session_dir(self.config(), self.role())
        path.mkdir(parents=True, exist_ok=True)
        return path

    def name(self) -> str:
        return self.launcher.session_file_name(self.role().target)

    def reset(self, runtime: str) -> None:
        self.runtime = runtime
        shutil.rmtree(self.store(), ignore_errors=True)
        self.store()

    def converse(self, runtime: str, session_id: str) -> None:
        """The provider's store holds this conversation, filed under the role's worktree."""
        where = self.role().workdir
        if runtime == "claude":
            path = self.launcher._claude_project_dir_for_workdir(where, home=self.home) / f"{session_id}.jsonl"
            body = json.dumps({"type": "user", "cwd": where, "sessionId": session_id})
        else:
            path = self.agy_root / "conversations" / f"{session_id}.db"
            body = "{}"
            summary = self.agy_root / "cache" / "conversation_metadata.json"
            summary.parent.mkdir(parents=True, exist_ok=True)
            data = json.loads(summary.read_text()) if summary.exists() else {"conversations": {}}
            data["conversations"][session_id] = {"summary": {"ID": session_id, "WorkspaceURIs": [f"file://{where}"]}}
            summary.write_text(json.dumps(data), encoding="utf-8")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body + "\n", encoding="utf-8")

    def recorded(self, session_id: str) -> None:
        """The pane's hook records the conversation its provider opened, as the runtime's SessionStart does."""
        self.converse(self.runtime, session_id)
        role = self.role()
        (self.store() / self.name()).write_text(json.dumps(
            {"target": role.target, "session_id": session_id, "updated_at": time.time(),
             "source": HOOK_SOURCES[self.runtime], "payload": {"cwd": role.workdir}}) + "\n", encoding="utf-8")

    def lose_record(self) -> None:
        """The role's record, and every set-aside copy of it, gone; its history and SYRD-622's kept records stay."""
        for path in self.store().iterdir():
            if path.name.startswith(self.name()) and not path.name.endswith(".resume.log") and ".runtime-" not in path.name:
                path.unlink()

    def keep(self, runtime: str, session_id: str) -> None:
        """A record SYRD-622 kept for the role's return to `runtime`, naming `session_id`."""
        role = self.role()
        (self.store() / f"{self.name()}.runtime-{runtime}").write_text(json.dumps(
            {"target": role.target, "session_id": session_id, "updated_at": time.time(),
             "source": HOOK_SOURCES[runtime], "payload": {"cwd": role.workdir}}) + "\n", encoding="utf-8")

    def switch(self, runtime: str) -> str:
        """The Director's set-role-runtime on a stopped role: the configuration changes, then the switch's own step."""
        from scripts import role_runtime

        self.runtime = runtime
        err = io.StringIO()
        with redirect_stderr(err):
            role_runtime._restart_worker(self.config(), role_name=ROLE, pane_state_dir=self.state, runner=Tmux(),
                                         print_func=lambda *_: None)
        return err.getvalue()

    def start(self) -> dict:
        """A launch that wants a resume, and the note it leaves for the Director (taken, as the registration takes it)."""
        from scripts import fresh_start_note
        from scripts.resume_history import read_resume_history

        role = self.role()
        before = len(read_resume_history(role.target, self.store()))
        tmux = Tmux()
        with redirect_stderr(io.StringIO()):
            code = self.launcher._start_role_session(role, session_dir=self.store(), pane_state_dir=self.state,
                                                     prefer_resume=True, seed_source="syrd1008.start", runner=tmux)
        events = [e.get("event") for e in read_resume_history(role.target, self.store())[before:]]
        note = fresh_start_note.take(role.target, str(self.store()))
        return {"code": code, "argv": tmux.started(), "events": events, "note": note}


def resumed(result: dict, session_id: str) -> bool:
    return result["code"] == 0 and session_id in result["argv"]


def scenario(work: Path) -> None:
    pane = Pane(work)

    # 1. The ticket: app on Claude, resuming its own conversation; switched to agy, whose first start is fresh.
    pane.reset("claude")
    pane.recorded(sid(1))
    first = pane.start()
    check(resumed(first, sid(1)) and "resumed" in first["events"] and first["note"] is None,
          f"on Claude the role resumes its own conversation: {first}")
    said = pane.switch("agy")
    check(f"leaves claude with session {sid(1)}; kept to resume if it returns to claude" in said,
          f"the switch keeps the Claude conversation for a return, and says so: {said!r}")
    fresh = pane.start()
    check(fresh["code"] == 0 and sid(1) not in fresh["argv"] and "no_record" in fresh["events"],
          f"agy starts fresh: it has no conversation of its own to resume: {fresh}")
    check(fresh["note"] is None,
          f"and the Director is not told it started fresh instead of resuming the Claude conversation the switch "
          f"kept (the ticket's 'started a fresh conversation ... instead of resuming {sid(1)} (no_record)'): "
          f"{fresh['note']}")

    # 2. Back to Claude: the kept conversation resumes, and nothing is said.
    pane.recorded(sid(2))  # agy's own conversation, as its hook records it
    pane.switch("claude")
    back = pane.start()
    check(resumed(back, sid(1)) and "adopted_return_record" in back["events"] and back["note"] is None,
          f"the return to Claude resumes the conversation the switch kept, with no notice: {back}")

    # 3. A real loss on the same runtime is still told.
    pane.reset("claude")
    pane.recorded(sid(3))
    check(resumed(pane.start(), sid(3)), "the role resumes its Claude conversation")
    pane.lose_record()
    lost = pane.start()
    check(lost["code"] == 0 and sid(3) not in lost["argv"] and lost["note"] is not None
          and lost["note"]["event"] == "no_record" and lost["note"]["session_id"] == sid(3)
          and "a session it resumed before, is gone" in lost["note"]["detail"],
          f"its record gone on the runtime it resumed it on: the Director is told, naming that session: {lost}")

    # 4. On agy after a switch, having resumed agy's own conversation, then losing it: that loss is told, and names
    #    agy's conversation -- not the Claude one still kept for a return.
    pane.reset("claude")
    pane.recorded(sid(4))
    check(resumed(pane.start(), sid(4)), "the role resumes its Claude conversation")
    pane.switch("agy")
    pane.recorded(sid(5))
    check(resumed(pane.start(), sid(5)), "on agy it resumes agy's own conversation")
    pane.lose_record()
    agy_lost = pane.start()
    check(agy_lost["note"] is not None and agy_lost["note"]["event"] == "no_record"
          and agy_lost["note"]["session_id"] == sid(5),
          f"agy's own conversation lost is told, naming it, though a Claude one is kept for a return: {agy_lost}")

    # 5. A record kept for another runtime that names some other conversation does not hide a loss.
    pane.reset("claude")
    pane.recorded(sid(6))
    check(resumed(pane.start(), sid(6)), "the role resumes its Claude conversation")
    pane.keep("agy", sid(7))
    pane.lose_record()
    other = pane.start()
    check(other["note"] is not None and other["note"]["session_id"] == sid(6),
          f"only the conversation the kept record names is the switch's: {other}")

    # 6. A kept record that cannot be read is not kept: the loss is told, and the start goes on.
    pane.reset("claude")
    pane.recorded(sid(8))
    check(resumed(pane.start(), sid(8)), "the role resumes its Claude conversation")
    (pane.store() / f"{pane.name()}.runtime-agy").write_bytes(b"\xff\xfe not a record")
    pane.lose_record()
    try:
        unreadable = pane.start()
    except Exception as exc:  # noqa: BLE001 - a start that raises is asserted against, never a pass
        unreadable = {"code": repr(exc), "note": None}
    check(unreadable["code"] == 0 and unreadable["note"] is not None and unreadable["note"]["session_id"] == sid(8),
          f"an unreadable kept record hides nothing and stops nothing: {unreadable}")

    # 7. Only another runtime's kept record is the switch's: one kept for the runtime the role runs now is a return,
    #    which the start settles itself (SYRD-622), never a reason to stay quiet about a loss.
    from scripts.fresh_start_note import _kept_for_another_runtime

    pane.reset("claude")
    pane.keep("claude", sid(9))
    pane.keep("agy", sid(10))
    check(not _kept_for_another_runtime(pane.role(), pane.store(), sid(9))
          and _kept_for_another_runtime(pane.role(), pane.store(), sid(10)),
          "a record kept for the role's own runtime does not count; one kept for another does")


def main() -> int:
    saved = os.environ.get("HOME")
    try:
        with tempfile.TemporaryDirectory(prefix="s1008.") as raw:
            scenario(Path(raw))
    finally:
        if saved is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = saved
    print(f"switch_fresh_start_note_test: {CHECKS} checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
