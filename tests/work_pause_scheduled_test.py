#!/usr/bin/env python3
"""SYRD-1193: a prompt a role scheduled for itself, during a stop or a drain.

The pane hook records where its turn can be looked up, the listener reads Claude Code's transcript there, a stop or a
drain ends that turn and no typed one, and a scheduled command Claude Code puts back in the composer is cleared. The
real CLI is in `claude_scheduled_prompt_pause_test.py`; the pause itself is in `work_pause_test.py`.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "scripts"), str(ROOT)]
CHECKS = 0


def check(condition: object, detail: object) -> None:
    global CHECKS
    CHECKS += 1
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")


def scheduled_cases(root: Path) -> None:
    """SYRD-1193: a scheduled prompt's turn is named only by the transcript. The hook records where to read it, the
    listener reads it, and a stop or a drain ends that turn and no typed one."""
    sys.path[:0] = [str(root), str(root / "tests")]
    from scripts.ticket_board import work_pause
    from scripts.ticket_board.pane_state import PaneHookStateStore

    def line(prompt_id: str, origin: str, when: float, kind: str = "user") -> str:
        stamp = datetime.fromtimestamp(when, timezone.utc).isoformat().replace("+00:00", "Z")
        return json.dumps({"type": kind, "promptId": prompt_id, "turnOrigin": origin, "timestamp": stamp}) + "\n"

    with tempfile.TemporaryDirectory(prefix="syrd1193-mark.") as scratch:
        scratch = Path(scratch)
        hook = [sys.executable, "-B", str(root / "scripts" / "ticket-board-pane-idle-hook")]
        where = ["--target", "pgu-main:0.0", "--state-dir", str(scratch / "state"), "--session-dir", str(scratch / "sessions")]
        transcript = scratch / "transcript.jsonl"
        store = PaneHookStateStore(scratch / "state")

        def fire(source: str, payload: dict, state: str = "busy") -> object:
            subprocess.run([*hook, state, "--source", source, *where], input=json.dumps(payload), check=True, timeout=30,
                           env={"PATH": "/usr/bin:/bin", "HOME": str(scratch)}, capture_output=True, text=True)
            return store.read("pgu-main:0.0")

        asked = {"prompt": "check the build", "prompt_id": "p-1", "transcript_path": str(transcript)}
        read = fire("claude.UserPromptSubmit", asked)
        named = {"id": "p-1", "transcript": str(transcript)}
        check(read.turn_prompt == named and read.source == "claude.UserPromptSubmit", f"the hook names the prompt: {read}")
        check(fire("claude.PermissionRequest", {}, "blocked").turn_prompt == named, "a later write of the turn keeps it")
        store.write("pgu-main:0.0", "busy", source="listener.something")
        check(store.read("pgu-main:0.0").turn_prompt == named, "the listener's own write keeps it too")
        check(fire("codex.UserPromptSubmit", asked).turn_prompt is None, "another turn does not carry an old one over")
        sdk = fire("claude-sdk.background.UserPromptSubmit", {"transcript_path": str(transcript)})
        check(sdk.turn_prompt == {"id": None, "transcript": str(transcript)} and sdk.state == "busy"
              and sdk.source == "claude-sdk.background.UserPromptSubmit", f"a claude-sdk turn of its own: {sdk}")

        turn = time.time()

        def at(prompt_id: str | None, path: Path = transcript, listener: object = None) -> float | None:
            state = SimpleNamespace(turn_started_at=turn, turn_prompt={"id": prompt_id, "transcript": str(path)})
            return work_pause.scheduled_at(listener or SimpleNamespace(), state)

        def near(found: float | None, when: float) -> bool:
            return found is not None and abs(found - when) < 0.01

        listener = SimpleNamespace()
        transcript.write_text(line("p-0", "scheduled", turn - 100), encoding="utf-8")
        check(at("p-1", listener=listener) is None, "not written yet: it counts as typed")
        with transcript.open("a", encoding="utf-8") as handle:
            handle.write(line("p-1", "scheduled", turn + 1, kind="queue-operation") + '{"turnOrigin": "p-1\n'
                         + line("p-1", "scheduled", turn + 0.1))
        check(near(at("p-1", listener=listener), turn + 0.1), "then it is read, past a half-written line and another kind")
        transcript.write_text("", encoding="utf-8")
        check(near(at("p-1", listener=listener), turn + 0.1), "and remembered: the turn's mark does not change")
        transcript.write_text(line("p-1", "human", turn) + line("p-2", "scheduled", turn), encoding="utf-8")
        check(at("p-1") is None, "a typed turn is not a scheduled one, whatever follows it")
        check(near(at("p-2"), turn), "the named prompt's mark is the one read")
        transcript.write_text(json.dumps({**json.loads(line("p-9", "scheduled", turn)), "message": "about p-1"}) + "\n"
                              + line("p-1", "human", turn), encoding="utf-8")
        check(at("p-1") is None, "another turn's record that only mentions the id says nothing")
        # No prompt id (claude-sdk): the newest turn's mark, if it is this turn's.
        transcript.write_text(line("a", "scheduled", turn - 0.5), encoding="utf-8")
        check(near(at(None), turn - 0.5), "claude-sdk: the newest mark, written just before the hook ran")
        transcript.write_text(line("a", "scheduled", turn - 0.5) + line("b", "task-notification", turn), encoding="utf-8")
        check(at(None) is None, "claude-sdk: the news of a command that ended is not scheduled")
        transcript.write_text(line("a", "scheduled", turn - 60), encoding="utf-8")
        check(at(None) is None, "claude-sdk: an earlier turn's mark says nothing about this one")
        check(at("p-1", scratch / "gone") is None, "no transcript: typed")
        os.mkfifo(scratch / "fifo")
        check(at("p-1", scratch / "fifo") is None, "a pipe in its place is not waited on: typed")
        check(work_pause.scheduled_at(SimpleNamespace(), SimpleNamespace(turn_started_at=turn, turn_prompt=None)) is None,
              "a record with no prompt: typed")

        # What Claude Code puts back in the composer: a fired prompt, whole, which the fire's record may cut short.
        from scripts.ticket_board import delivery_proof

        def records(*entries: dict) -> None:
            transcript.write_text("".join(json.dumps(entry) + "\n" for entry in entries), encoding="utf-8")

        def fire_record(prompt: str) -> dict:
            return {"type": "system", "subtype": "scheduled_task_fire", "prompt": prompt}

        def queued(text: str) -> dict:
            return {"type": "queue-operation", "operation": "enqueue", "content": text}

        long = "/loop check\n> as quoted\n" + " ".join(f"word{n:03d}" for n in range(100))
        cut = " ".join(long.split())[:200]
        mark = json.loads(line("p-1", "scheduled", turn))
        records(queued("/look"), fire_record("/look"), queued(long), fire_record(cut), queued("/mine now"),
                queued("/look at my own thing"), mark)
        check(work_pause._fired_prompts(str(transcript)) == ["/look", long],
              f"the fired prompts, whole, and none a person queued: {work_pause._fired_prompts(str(transcript))}")
        records(queued(long[:150] + "\ud83d is another"), fire_record(long[:150] + "\udc00"), mark)
        check(len(work_pause._fired_prompts(str(transcript))) == 1, "a start cut in the middle of a character still matches")
        records(queued("/look"), fire_record("/look"), queued(long), fire_record(cut), mark,
                json.loads(line("p-2", "human", turn)))
        composer: list[str | None] = [None]
        read = delivery_proof.read_composer
        delivery_proof.read_composer = lambda _gate, _target: composer[0]
        try:
            def put_back(shown: str | None, prompt_id: str = "p-1") -> bool:
                composer[0] = shown
                state = SimpleNamespace(turn_started_at=turn, turn_prompt={"id": prompt_id, "transcript": str(transcript)})
                return work_pause._put_back(SimpleNamespace(), None, "t", state)

            check(put_back("/look"), "a command put back")
            check(put_back(long.replace("> ", "")), "a long one, its quoting `>` read away")
            check(put_back(long[-150:]), "or one the composer shows only the end of")
            check(not put_back("/look and my own words"), "a person's words after it: left")
            check(not put_back("half typed by me"), "a person's own text: left")
            check(not put_back("") and not put_back(None), "an empty composer, or one not read: nothing to clear")
            check(not put_back("/look", "p-2"), "a person's turn: its put-back prompt stays")
        finally:
            delivery_proof.read_composer = read

        # The pause's decision. `began` is the stop's or the drain's start.
        began = 1000.0
        transcript.write_text(line("old", "scheduled", began - 5) + line("new", "scheduled", began + 5)
                              + line("typed", "human", began + 5), encoding="utf-8")
        ended: list[tuple] = []
        told: list[str] = []
        row: dict = {}
        real = {name: getattr(work_pause, name) for name in ("_interrupt", "_row", "_report_background", "_tell", "_settle")}
        work_pause._interrupt = lambda *a: ended.append(a[-2:]) or 1
        work_pause._row = lambda *a: row
        work_pause._report_background = lambda *a: told.append("background")
        work_pause._tell = lambda *a: told.append("notice")
        settling: list[str] = []
        work_pause._settle = lambda *a: settling.append(a[5])
        gap, work_pause.KEY_GAP_SECONDS = work_pause.KEY_GAP_SECONDS, 0
        try:
            def run(mode: str, turn_at: float, prompt_id: str, source: str = "claude.UserPromptSubmit",
                    state: str = "busy", then: float | None = None, **recorded: object) -> list[tuple]:
                ended.clear()
                told.clear()
                row.clear()
                row.update(recorded)
                record = SimpleNamespace(state=state, source=source, turn_started_at=turn_at,
                                         turn_prompt={"id": prompt_id, "transcript": str(transcript)})
                later = SimpleNamespace(**{**vars(record), "turn_started_at": then})  # what a second read finds
                reads = iter([record])
                store = SimpleNamespace(read=lambda _t: record if then is None else next(reads, later))
                gate = SimpleNamespace(state_store=store, role_runtimes={"main": "claude"})
                work_pause._role(SimpleNamespace(), None, gate, {"id": 1, "mode": mode}, began, "main", "t")
                return list(ended)

            after = began + 5
            check(run("drain", after, "new") == [(after, "new")], "drain: a scheduled turn begun during it is ended")
            check(run("drain", after, "typed") == [], "drain: a typed turn is not")
            check(run("drain", after, "unwritten") == [], "drain: nor one whose mark cannot be read")
            check(run("drain", began - 5, "old") == [], "drain: a scheduled turn running before it finishes")
            check(run("drain", after, "old") == [], "drain: and still does when a prompt is typed behind it")
            check(run("drain", after, "new", state="idle") == [], "drain: nothing for an idle pane")
            check(run("drain", after, "new", "claude.background.UserPromptSubmit") == [(after, "new")]
                  and run("drain", after, "typed", "claude.background.UserPromptSubmit") == [],
                  "drain: news of background work is not ended for being that, only by the mark")
            check(run("stop", after, "new") == [(after, "new")], "stop: a scheduled turn begun during it is ended")
            check(run("stop", after, "old") == [(after, "old")], "stop: also one a prompt was typed behind")
            check(run("stop", after, "typed") == [], "stop: a typed turn is left alone")
            check(run("stop", began - 5, "typed") == [(began - 5, "typed")], "stop: one running before it is ended, as ever")
            check(run("stop", after, "old", interrupt={"prompt": "old"}, turn_started_at=began - 5) == [],
                  "nor one typed as a scheduled turn that ran before the stop was interrupted")
            check(run("stop", after, "new", interrupt={"prompt": "new"}, turn_started_at=after - 1) == [],
                  "a prompt typed as its turn was interrupted runs the hook under its id: no second interrupt")
            check(run("stop", after, "new", interrupt={"prompt": "old"}) == [(after, "new")], "the next fire is ended")
            settling.clear()
            run("drain", after, "new", interrupted_at="x", turn_started_at=after - 1)
            check(settling == ["t"] * work_pause.RETURN_LOOKS,
                  f"an interrupted scheduled turn is looked at at once, until it is settled: {settling}")
            settling.clear()
            run("drain", after, "new", then=after + 1, interrupted_at="x", turn_started_at=after)
            check(settling == [], f"not once another turn has begun: {settling}")
            settling.clear()
            run("stop", began - 5, "typed")
            check(settling == [], f"a person's is left to the next pass, as before: {settling}")
            run("drain", after, "typed", interrupted_at="x", settled="idle")
            check(told == [], f"drain: nothing is typed or reported: {told}")
            run("stop", after, "typed", interrupted_at="x", settled="idle")
            check(told == ["background", "notice"], f"stop: as before: {told}")
        finally:
            work_pause.KEY_GAP_SECONDS = gap
            for name, function in real.items():
                setattr(work_pause, name, function)
        settle_cases(work_pause)


def settle_cases(work_pause: object) -> None:
    """SYRD-1193: ending an interrupted turn whose prompt came back: cleared when it is a schedule's, else left."""
    real = {name: getattr(work_pause, name) for name in ("_screen", "_row", "_one", "_keys", "_put_back", "KEY_GAP_SECONDS")}
    keys: list[str] = []
    wrote: list[str] = []
    recorded: list[str] = []
    composer = {"text": "", "after": ""}  # what it holds now, and after an Esc Esc

    def press(_gate: object, _target: str, key: str) -> None:
        keys.append(key)
        if len(keys) % 2 == 0:
            composer["text"] = composer["after"]

    gate = SimpleNamespace(
        _working_timer_trace=lambda *a, **k: None, idle_working_timer_sample_delay_seconds=0,
        _open_prompt_trace=lambda _t: None, _target_cursor_state=lambda _t: bool(composer["text"]),
        state_store=SimpleNamespace(write=lambda _t, state, source: wrote.append(state),
                                    read=lambda _t: SimpleNamespace(turn_started_at=5.0)))  # the same turn still (SYRD-1249)
    listener = SimpleNamespace(logger=SimpleNamespace(info=lambda *a: None))
    state = SimpleNamespace(state="busy", turn_started_at=5.0)

    def settle(runtime: str = "claude") -> None:
        work_pause._settle(listener, None, gate, 1, "main", "t", runtime, state)

    def fresh(text: str, after: str = "") -> None:
        composer.update(text=text, after=after)
        keys.clear(), wrote.clear(), recorded.clear()
        listener.__dict__.pop("_cleared_returns", None)

    work_pause._screen = lambda *a: []
    work_pause._row = lambda *a: {"interrupt": {"said_before": 0}}
    work_pause._one = lambda _c, _sql, params: recorded.append(params[2]) or True
    work_pause._keys = press
    work_pause._put_back = lambda *a: composer["text"] == "/look"
    work_pause.KEY_GAP_SECONDS = 0
    try:
        fresh("/look")
        settle()
        check(keys == ["Escape", "Escape"] and wrote == ["idle"] and recorded == ["idle"],
              f"a command put back is cleared and the turn is over: {keys} {wrote} {recorded}")
        fresh("my own words")
        settle()
        check(keys == [] and wrote == ["idle"] and recorded == ["prompt_returned"],
              f"a person's text is left: {keys} {wrote} {recorded}")
        fresh("/look", after="/look")
        settle()
        check(keys == ["Escape", "Escape"] and wrote == [] and recorded == [],
              f"still on the screen after the keys: not over yet: {keys} {wrote} {recorded}")
        composer["text"] = ""  # drawn by the next pass, with nothing left to say the turn ended
        settle()
        check(wrote == ["idle"] and recorded == ["idle"] and len(keys) == 2,
              f"then it is over, and nothing more is pressed: {keys} {wrote} {recorded}")
        fresh("")
        settle()
        check(keys == [] and wrote == [], "an empty composer and no word on the screen: not over")
        fresh("/look")
        settle("codex")
        check(keys == [], f"only Claude Code's own composer is cleared: {keys}")
    finally:
        for name, value in real.items():
            setattr(work_pause, name, value)


def main() -> int:
    scheduled_cases(ROOT)
    print(f"{CHECKS} checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
