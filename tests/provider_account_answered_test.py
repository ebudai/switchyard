#!/usr/bin/env python3
"""SYRD-1126: a turn answered on a held provider account ends the hold for every role on it, once.

On syrd (2026-12-24) Claude's weekly limit ran out, the User used a limit reset, and Claude answered again. The holds
stood until the Director cleared them by hand: a hold ended early only on its own role's next turn, which a held role
never takes, and one a fallback switch had ended kept its role off Claude until the old reset.

SYRD-735's setting: a production-built board, the real listener, gate and hook program, each hook run by the pane's own
provider process. App, Ops and the Director are Claude panes; Claude's transcripts name their account.

* A normal turn on the account, begun after the refusal: App's own hold, Ops's shared one and the hold behind a
  fallback all end with the reason; the notice waiting for App goes; the holds are not shared again, and later passes
  and turns on the account do nothing more.
* Not an answer: another account's turn; a turn begun before the refusal; one the provider refused; one ended by a
  process that is not the registered one; a turn on another model while the limit is one model family's.
* An older answer never ends a newer refusal of the same account.
* Another CLI started from a pane's shell tool (`claude -p`) announces its session through the same hook, and stands as
  the pane's until its next one. The turn it ran in still answers, a refusal still names its account and holds the role,
  and a role still shares its account's hold.
* An idle role whose hold ends with nothing waiting is told once to continue; a busy one is not.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
os.environ["TICKET_BOARD_QUOTA_HOLD_GRACE_SECONDS"] = "1"

import claude_usage_limit_hold_test as c735  # noqa: E402
import provider_quota_hold_test as rigs  # noqa: E402
from temporary_cluster import temporary_cluster  # noqa: E402
import fixture_processes  # noqa: E402

CHECKS = 0
ACCOUNT, OTHER = c735.ACCOUNT, c735.OTHER


def check(condition: object, detail: object) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


class Accounts:
    def __init__(self, rig: "rigs.Rig", tmp: Path) -> None:
        self.rig, self.tmp = rig, tmp
        # The rig's stand-in for a delivery's hooks keeps what the real hook carries across its writes.
        real_write = rig.store.write

        def carrying_write(target, state, **kwargs):
            path = rig.state_dir / (target.replace(":", "_") + ".json")
            try:
                previous = json.loads(path.read_text())
            except (OSError, ValueError):
                previous = {}
            written = real_write(target, state, **kwargs)
            record = json.loads(path.read_text())
            record.update({key: previous[key] for key in ("last_session_start", "last_checkout")
                           if key in previous and key not in record})
            path.write_text(json.dumps(record))
            return written

        rig.store.write = carrying_write
        for role in ("app", "ops", "director"):
            self.hook(role, "claude.SessionStart", "idle", {"source": "startup", "cwd": str(tmp)}, "--record-session")

    def hook(self, role: str, source: str, state: str, payload: dict, *extra: str, by: str = "", child: bool = False) -> None:
        self.rig.providers[by or role].run(
            [*([sys.executable, "-c", "import subprocess, sys; sys.exit(subprocess.run(sys.argv[1:]).returncode)"] if child
               else []), sys.executable, str(rigs.HOOK), state, "--source", source, "--target", rigs.TARGETS[role], "--state-dir",
             str(self.rig.state_dir), "--session-dir", str(self.rig.session_dir), *extra],
            json.dumps({"session_id": f"s-{role}", "hook_event_name": source.split(".")[1], **payload}),
            {"PATH": os.environ["PATH"], "HOME": str(self.tmp)})

    def other_session(self, role: str, *, child: bool) -> None:
        """A `claude -p` from the role's shell tool: its SessionStart, through the pane's hook, target and process tree."""
        self.hook(role, "claude.SessionStart", "idle", {"source": "startup", "session_id": f"other-{time.time_ns()}",
                                                        "cwd": str(self.tmp)}, "--record-session", child=child)

    def start(self, role: str, by: str = "") -> None:
        self.hook(role, "claude.UserPromptSubmit", "busy", {}, by=by)

    def answer(self, role: str, account: tuple[str, str] = ACCOUNT, by: str = "") -> None:
        log = self.tmp / f"{role}-{time.time_ns()}.jsonl"
        c735.transcript(log, f"s-{role}", account)
        self.hook(role, "claude.Stop", "idle", {"transcript_path": str(log), "stop_hook_active": False}, by=by)

    def turn(self, role: str, account: tuple[str, str] = ACCOUNT, by: str = "") -> None:
        self.start(role, by)
        self.answer(role, account, by)

    def refuse(self, role: str, account: tuple[str, str] = ACCOUNT, *, other_session: bool = False) -> None:
        log = self.tmp / f"{role}-{time.time_ns()}.jsonl"
        c735.transcript(log, f"s-{role}", account)
        self.start(role)
        if other_session:
            self.other_session(role, child=True)
        read = c735.FirstRead(log, int(time.time()) + 3600)
        self.hook(role, "claude.StopFailure", "busy", dict(c735.FIXTURE["stopfailure_payload"], session_id=f"s-{role}",
                                                           transcript_path=str(log)))
        read.before(time.monotonic())

    def holds(self) -> dict[str, tuple[str, str]]:
        """Each role's latest hold: (state, how it ended)."""
        rows = json.loads(self.rig.sql(
            "SELECT coalesce(json_object_agg(role, json_build_array(state, coalesce(end_reason, ''))), '{}') FROM "
            "(SELECT DISTINCT ON (role) role, state, end_reason FROM ticket_board.provider_quota_holds "
            "ORDER BY role, id DESC) h;"))
        return {role: tuple(value) for role, value in rows.items()}

    def count(self) -> int:
        return int(self.rig.sql("SELECT count(*) FROM ticket_board.provider_quota_holds;"))

    def claude_held(self) -> bool:
        return json.loads(self.rig.sql(
            "SELECT ticket_board.provider_target_hold_until('claude', '', clock_timestamp())::text;"))["held"]


def scenario(rig: "rigs.Rig", tmp: Path) -> None:
    a = Accounts(rig, tmp)
    held = {"app": ("held", ""), "ops": ("held", "")}
    rig.start("PGU-1", "app")
    end = time.monotonic() + 30
    while not rig.to("app", 0) and time.monotonic() < end:
        rig.passes(0.1)
    a.turn("ops")  # Ops has shown its account; so has the Director, whose pane is never held with them
    a.turn("director")
    time.sleep(0.05)
    a.start("director")  # a long turn of the Director's, begun before the refusal
    a.refuse("app")
    rig.passes(1.0)
    check(a.holds() == held, f"App's refusal holds App, and Ops on the same account: {a.holds()}")
    mark = time.monotonic()
    rig.act("PGU-1", "add_comment", text="Director: any news?")

    # What is not an answer on this account.
    a.answer("director")
    rig.passes(0.8)
    check(a.holds() == held, f"a turn begun before the refusal may have been answered before it: {a.holds()}")
    a.turn("director", OTHER)
    rig.passes(0.8)
    check(a.holds() == held, f"another account's turn says nothing of this one: {a.holds()}")
    a.turn("director", by="main")
    rig.passes(0.8)
    check(a.holds() == held, f"nor does a turn of a process that is not the registered one: {a.holds()}")
    a.refuse("director")
    rig.passes(0.8)
    now = a.holds()
    check((now["app"][0], now["ops"][0]) == ("held", "held"), f"nor a turn the provider refused: {now}")
    check(not rig.to("app", mark), "App's comment waits while its hold stands")

    # A hold behind a fallback: Main went from Claude to another provider, and is kept off Claude by this one.
    account = rig.sql("SELECT account FROM (SELECT evidence->>'account' AS account FROM ticket_board.provider_quota_holds "
                         "WHERE role = 'app' ORDER BY id DESC LIMIT 1) h;")
    until = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat()
    rig.sql("INSERT INTO ticket_board.provider_quota_holds (role, runtime, generation, pid, process_start, state, evidence, "
            "evidence_at, evidence_turn, deadline, ended_at, end_reason) SELECT 'main', 'claude', 1, 1, 1, 'ended', evidence, "
            f"evidence_at, evidence_turn, '{until}', clock_timestamp(), 'fallback_switched' FROM "
            "ticket_board.provider_quota_holds WHERE role = 'app' ORDER BY id DESC LIMIT 1;")
    check(a.claude_held(), "Main's return to Claude is barred")
    before = a.count()

    # The User used a limit reset: the Director's next turn is answered.
    a.turn("director")
    rig.passes(1.5)
    ended = ("ended", "account_answered")
    now = a.holds()
    check((now["app"], now["ops"], now["main"]) == (ended, ended, ended), f"one answered turn ends every hold on it: {now}")
    check(len(account) == 32, f"the hold keeps the account's hash, and only that: {account!r}")
    check(not a.claude_held(), "and Claude is open to Main's return")
    check(len([m for m in rig.to("app", mark) if "new comment" in m]) == 1, f"what waited for App goes, once: {rig.to('app', mark)}")
    history = rig.sql("SELECT string_agg(role || ':' || jsonb_array_length(history), ',' ORDER BY role) "
                      "FROM ticket_board.provider_quota_holds;")
    a.turn("director")
    rig.passes(1.2)
    check(a.count() == before and history == rig.sql(
        "SELECT string_agg(role || ':' || jsonb_array_length(history), ',' ORDER BY role) FROM ticket_board.provider_quota_holds;"),
        f"once: nothing is held again or ended twice: {a.holds()}")

    # Refused again after that answer: the old answer, still on the Director's pane, ends nothing.
    a.refuse("app")
    rig.passes(1.2)
    check(a.holds()["app"] == ("held", ""), f"an older answer never ends a newer refusal: {a.holds()}")

    # One model family's own limit, asked of the board directly: only that family's turn answers it.
    rig.sql("UPDATE ticket_board.provider_quota_holds SET evidence = evidence || '{\"limit\": \"seven_day_opus\"}' "
            "WHERE state = 'held';")

    def answered(model: str, on: str = "") -> str:
        return rig.sql("SET ROLE ticket_board_listener;\nSELECT ticket_board.end_provider_holds_on_account("
                       f"'{on or account}', clock_timestamp(), 'director', '{model}', '{{}}')::text;").splitlines()[-1]

    check(answered("claude-haiku-5-5") == "[]" and a.holds()["app"][0] == "held", "Haiku answers for no Opus limit")
    check(answered("claude-opus-5-6", "b" * 32) == "[]" and a.holds()["app"][0] == "held", "nor does Opus on another account")
    check('"app"' in answered("claude-opus-5-6") and a.holds()["app"] == ended, f"Opus does: {a.holds()}")


def other_sessions(rig: "rigs.Rig", tmp: Path) -> None:
    a = Accounts(rig, tmp)
    for ticket, role in (("PGU-1", "app"), ("PGU-2", "ops")):
        rig.start(ticket, role)
        end = time.monotonic() + 30
        while not rig.to(role, 0) and time.monotonic() < end:
            rig.passes(0.1)
    a.turn("director")
    a.start("ops")
    a.other_session("ops", child=False)
    a.answer("ops")
    a.refuse("app", other_session=True)
    rig.passes(0.6)
    standing = {"app": ("held", ""), "ops": ("held", "")}
    check(a.holds() == standing, f"a refusal holds its role and its account whatever session ran in those panes: {a.holds()}")
    a.hook("app", "claude.Notification.idle_prompt", "idle", {"notification_type": "idle_prompt"})
    rig.passes(0.8)
    check(a.holds() == standing, f"and still once the pane's idle prompt has replaced the failure's record: {a.holds()}")
    named = rig.sql("SELECT string_agg(length(evidence->>'account')::text, ',') FROM ticket_board.provider_quota_holds;")
    check(named == "32,32", f"both name the account: {named!r}")

    a.start("ops")  # someone types to Ops: it is working, and needs no telling
    rig.sql("DELETE FROM ticket_board.ticket_notification_queue WHERE target_role IN ('app', 'ops');")
    mark = time.monotonic()
    a.start("director")
    a.other_session("director", child=False)
    a.answer("director")
    rig.passes(1.5)
    ended = ("ended", "account_answered")
    check(a.holds() == {"app": ended, "ops": ended}, f"the Director's turn answers although it ran another CLI: {a.holds()}")
    a.turn("director")
    rig.passes(1.0)

    def told(role: str) -> list[str]:
        return [message for message in rig.to(role, mark) if "quota is back" in message]

    check(len(told("app")) == 1 and "PGU-1" in told("app")[0], f"idle App, with nothing waiting, is told once: {told('app')}")
    # Asked of the queue's own trace: a notice for a busy pane would wait, unsent, and still reach it later.
    queued = rig.sql("SELECT coalesce(string_agg(target_role, ','), '') FROM ticket_board.notification_trace "
                     "WHERE event = 'enqueue' AND detail::text LIKE '%provider_quota_continue%';")
    check(queued == "app" and told("ops") == [], f"busy Ops is not, now or later: queued for {queued!r}")

    # A session that does replace the refused one ends the hold, as before.
    a.refuse("app")
    rig.passes(0.6)
    check(a.holds()["app"] == ("held", ""), f"App is refused again: {a.holds()}")
    a.hook("app", "claude.SessionStart", "idle", {"source": "clear", "session_id": "s-app-2", "cwd": str(tmp)}, "--record-session")
    rig.passes(0.6)
    check(a.holds()["app"] == ("ended", "new_session"), f"App's new session ends its hold: {a.holds()}")


def each_guard_alone() -> None:
    """What `answered_on_account` refuses, one thing at a time: in the scenario another guard often says no as well."""
    from types import SimpleNamespace
    from scripts.ticket_board import quota_hold

    process = {"pane_pid": 42, "pane_start_time": 7}
    registration = {"runtime": "claude", "generation": 1, "pid": 42, "start_time": 7}
    whole = {"state": "idle", "source": "claude.Stop", "provider_error": None, "turn_started_at": 100.0, "turn_process": process,
             "last_session_start": {"session_id": "s-1"},
             "last_checkout": {"at": 101.0, "account": {"account": "a" * 32, "session_id": "s-1", **process}}}

    def answered(**change):
        return quota_hold.answered_on_account(SimpleNamespace(**{**whole, **change}), registration)

    check(answered() == ("a" * 32, 100.0), f"a whole turn names its account and its start: {answered()}")
    check(answered(last_session_start={"session_id": "other", "at": 200.0}) == ("a" * 32, 100.0), "whatever session showed since")
    for what, change in (("a turn still running", {"state": "busy"}),
                         ("a turn the provider refused", {"provider_error": {"error": "rate_limit"}}),
                         ("a turn another process took", {"turn_process": {"pane_pid": 42, "pane_start_time": 8}}),
                         ("a turn with no recorded start", {"turn_started_at": None}),
                         ("a turn that began after the last normal end", {"turn_started_at": 102.0}),
                         ("a record of another process", {"last_checkout": {"at": 101.0, "account": {
                             "account": "a" * 32, "session_id": "s-1", "pane_pid": 42, "pane_start_time": 8}}}),
                         ("a turn whose account nothing names", {"last_checkout": {"at": 101.0, "account": None}})):
        check(answered(**change) is None, f"{what} answers nothing: {answered(**change)}")


def run_case(name: str) -> None:
    rigs.nl.TicketBoardNotifyListener._wait_for_notification = lambda _self, _conn: False
    with temporary_cluster(prefix="s1126a", shutdown="immediate") as cluster, \
            tempfile.TemporaryDirectory(prefix="s1126a.") as raw:
        tmp = Path(raw)
        (tmp / "state").mkdir(), (tmp / "sessions").mkdir()
        rig = rigs.Rig(cluster, tmp / "state", tmp / "sessions")
        rig.gate.key_runner = lambda argv, **_k: rigs.subprocess.CompletedProcess(argv, 0, "", "")
        try:
            {"scenario": scenario, "other_sessions": other_sessions}[name](rig, tmp)
        finally:
            rig.close()


def main() -> int:
    for name in sys.argv[1:]:
        if name == "each_guard_alone":
            each_guard_alone()
        else:
            run_case(name)
        print(f"{name}: {CHECKS} checks ok")
    if sys.argv[1:]:
        return 0
    # They share nothing, so they run side by side: each its own process, board and panes.
    runs = [(name, rigs.subprocess.Popen([sys.executable, __file__, name], stdin=rigs.subprocess.DEVNULL, text=True,
                                         stdout=rigs.subprocess.PIPE, stderr=rigs.subprocess.STDOUT))
            for name in ("each_guard_alone", "scenario", "other_sessions")]
    done = [(name, run.communicate()[0], run.returncode) for name, run in runs]
    for name, said, code in done:
        print(said.strip().splitlines()[-1] if code == 0 else f"{name}: FAILED\n{said[-3000:]}")
    failed = [name for name, _said, code in done if code]
    print(f"provider_account_answered_test: {'FAILED ' + ', '.join(failed) if failed else 'ok'}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(fixture_processes.owned_main(main))  # SYRD-1270: nothing it starts outlives it
