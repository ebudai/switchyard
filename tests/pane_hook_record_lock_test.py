#!/usr/bin/env python3
"""SYRD-1201: pane hooks run side by side, and none may put back what another has written.

Each case forces one interleaving in this process: one hook is held between its read and its replace, and the other is
run there. `flock` on two opens of the folder excludes threads as it does processes. Nothing here depends on load.
"""

from __future__ import annotations

import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import sys
import tempfile
import threading
from pathlib import Path

for _key in [key for key in os.environ if key.startswith(("TICKET_BOARD_", "PGU_")) or key in ("TMUX", "TMUX_PANE")]:
    del os.environ[_key]
ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / "scripts" / "ticket-board-pane-idle-hook"
TARGET = "pgu-main:0.0"
CHECKS = 0
REVIEW = {"extra": {"user_message": "Review the conversation above and save what matters."}}


def check(condition: object, detail: object) -> None:
    global CHECKS
    assert condition, detail
    CHECKS += 1


def load_hook():
    loader = importlib.machinery.SourceFileLoader("pane_idle_hook_1201", str(HOOK))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


HOOK_MODULE = load_hook()


def record(state_dir: Path) -> dict:
    return json.loads((state_dir / "pgu-main_0.0.json").read_text(encoding="utf-8"))


@contextlib.contextmanager
def replaced(name: str, value):
    saved = getattr(HOOK_MODULE, name)
    setattr(HOOK_MODULE, name, value)
    try:
        yield saved
    finally:
        setattr(HOOK_MODULE, name, saved)


def beside(other) -> threading.Thread:
    """Run `other` as a second hook, and give it the time it needs unless the first one holds it out."""
    thread = threading.Thread(target=other)
    thread.start()
    thread.join(0.5)
    return thread


@contextlib.contextmanager
def held_before_replace(chosen, other):
    """The first replace `chosen` picks waits while `other` runs as a second hook."""
    replace = HOOK_MODULE._replace_record
    threads: list[threading.Thread] = []

    def held(path, payload):
        if not threads and chosen(payload):
            threads.append(None)  # first: the second hook's own replace passes straight through
            threads[0] = beside(other)
        return replace(path, payload)

    with replaced("_replace_record", held):
        yield
        check(threads, "the hook under test reached its replace")
        threads[0].join(10)
        check(not threads[0].is_alive(), "and the second hook finished after it")


def prompt(state_dir: Path) -> None:
    HOOK_MODULE._write_state(state_dir, TARGET, "busy", source="claude.UserPromptSubmit")


def test_a_prompt_does_not_put_back_the_previous_session() -> None:
    """Copilot runs a first prompt's sessionStart and userPromptSubmitted together."""
    start = {"session_id": "s-2", "source": "clear", "pane_pid": 4242, "pane_start_time": 99}
    with tempfile.TemporaryDirectory(prefix="ph1201-start.") as tmp:
        state_dir = Path(tmp)
        HOOK_MODULE._write_state(state_dir, TARGET, "idle", source="copilot.sessionStart",
                                 session_start={**start, "session_id": "s-1"})
        with held_before_replace(lambda payload: payload["source"] == "copilot.userPromptSubmitted",
                                 lambda: HOOK_MODULE._write_state(state_dir, TARGET, "idle",
                                                                  source="copilot.sessionStart", session_start=start)):
            HOOK_MODULE._write_state(state_dir, TARGET, "busy", source="copilot.userPromptSubmitted")
        left = record(state_dir)
        check(left["last_session_start"]["session_id"] == "s-2",
              f"the prompt's hook does not put the previous session back: {left}")


def failure(state_dir: Path) -> None:
    HOOK_MODULE._record_provider_failure(state_dir, TARGET, "claude.StopFailure",
                                         {"error": "rate_limit", "session_id": "s-1", "transcript_path": "/dev/null"})


QUOTA = ({"status": "rejected"}, None)
REFUSAL = {"evidence": "u-1", "category": "cyber", "transcript_at": ""}


def test_a_failed_turn_leaves_a_newer_one_running() -> None:
    """StopFailure waits for the transcript; the next prompt can be sent in that time."""
    with tempfile.TemporaryDirectory(prefix="ph1201-failed.") as tmp:
        state_dir = Path(tmp)
        prompt(state_dir)
        sent: list[dict] = []

        def waiting(_payload, _since):
            thread = beside(lambda: prompt(state_dir))
            check(not thread.is_alive(), "the next prompt's hook is not held up by the wait for the transcript")
            sent.append(record(state_dir))
            return QUOTA

        with replaced("_transcript_facts", waiting), replaced("_last_refusal", lambda _path: REFUSAL):
            failure(state_dir)
        left = record(state_dir)
        check(left["state"] == "busy" and left["source"] == "claude.UserPromptSubmit"
              and left["turn_started_at"] == sent[0]["turn_started_at"] and left["updated_at"] == sent[0]["updated_at"],
              f"the newer turn's state and start stay: {left}")
        check("provider_error" not in left, f"and the failed turn's error does not stand on it: {left}")
        check((left.get("last_refusal") or {}).get("evidence") == "u-1", f"a refusal is still carried: {left}")


def test_a_failure_and_a_prompt_do_not_overwrite_each_other() -> None:
    with tempfile.TemporaryDirectory(prefix="ph1201-both.") as tmp:
        state_dir = Path(tmp)
        prompt(state_dir)
        first = record(state_dir)["turn_started_at"]
        with replaced("_transcript_facts", lambda _payload, _since: QUOTA):
            failure(state_dir)
            left = record(state_dir)
            check(left["state"] == "idle" and left["provider_error"]["quota"] == QUOTA[0]
                  and left["turn_started_at"] == first, f"with no newer turn the failure is recorded: {left}")
            prompt(state_dir)
            with held_before_replace(lambda payload: "provider_error" in payload, lambda: prompt(state_dir)):
                failure(state_dir)
        left = record(state_dir)
        check(left["state"] == "busy" and left["source"] == "claude.UserPromptSubmit" and "provider_error" not in left,
              f"a prompt sent as the failure is written still has the last word: {left}")


def test_another_hook_of_the_same_turn_does_not_hide_the_failure() -> None:
    """Another hook of the same turn writes while StopFailure waits for the transcript (SYRD-1206): the turn is still
    the one that failed, so its error is recorded. Only a newer turn's prompt takes the failure away."""
    with tempfile.TemporaryDirectory(prefix="ph1206-same.") as tmp:
        state_dir = Path(tmp)
        prompt(state_dir)
        first = record(state_dir)["turn_started_at"]

        def waiting(_payload, _since):
            thread = beside(lambda: HOOK_MODULE._write_state(state_dir, TARGET, "busy", source="claude.PostToolUse"))
            check(not thread.is_alive(), "the same turn's hook is not held up by the wait for the transcript")
            return QUOTA

        with replaced("_transcript_facts", waiting):
            failure(state_dir)
        left = record(state_dir)
        check(left["turn_started_at"] == first, f"the failed turn's start stands: {left}")
        check(left["state"] == "idle" and left["provider_error"]["quota"] == QUOTA[0],
              f"the failure is recorded although another hook of the turn wrote in the wait: {left}")


def test_a_refusal_without_an_id_keeps_none_of_its_words() -> None:
    """A refusal entry with no uuid is still a refusal: its words are not kept (SYRD-672, SYRD-1206)."""
    with tempfile.TemporaryDirectory(prefix="ph1206-words.") as tmp:
        state_dir = Path(tmp)
        transcript = Path(tmp) / "transcript.jsonl"
        transcript.write_text(json.dumps({"type": "assistant", "timestamp": "2026-12-27T00:00:00Z",
                                          "message": {"stop_reason": "refusal",
                                                      "stop_details": {"category": "cyber"}}}) + "\n",
                              encoding="utf-8")
        prompt(state_dir)
        payload = {"error": "unknown", "session_id": "s-1", "transcript_path": str(transcript),
                   "last_assistant_message": "the refused exchange's words"}
        with replaced("_transcript_facts", lambda _payload, _since: QUOTA):
            HOOK_MODULE._record_provider_failure(state_dir, TARGET, "claude.StopFailure", payload)
        left = record(state_dir)
        check(left["provider_error"]["message"] == "", f"no word of the refused exchange is kept: {left}")
        check("the refused exchange" not in json.dumps(left), f"and none of them is anywhere in the record: {left}")


def hermes(state_dir: Path, event: str, payload: dict) -> None:
    HOOK_MODULE._record_hermes_run(state_dir, TARGET, "busy", f"hermes.{event}", payload)


def test_two_hermes_runs_both_stay_on_the_ledger() -> None:
    with tempfile.TemporaryDirectory(prefix="ph1201-runs.") as tmp:
        state_dir = Path(tmp)
        hermes(state_dir, "pre_llm_call", {"extra": {"user_message": "hello"}})
        with held_before_replace(lambda _payload: True, lambda: hermes(state_dir, "pre_llm_call", REVIEW)):
            hermes(state_dir, "pre_llm_call", REVIEW)
        runs = record(state_dir)["hermes_runs"]
        check(len(runs["background_open"]) == 2, f"both reviews are counted: {runs}")


def test_a_review_started_beside_a_session_boundary_is_kept() -> None:
    saved = HOOK_MODULE._read_stdin_json
    for state, event in (("idle", "on_session_start"), ("idle", "on_session_finalize")):
        with tempfile.TemporaryDirectory(prefix="ph1201-boundary.") as tmp:
            state_dir = Path(tmp) / "state"
            state_dir.mkdir()
            hermes(state_dir, "pre_llm_call", {"extra": {"user_message": "hello"}})
            ledger, review = HOOK_MODULE._hermes_session_boundary, []

            def read_then_review(*args):
                """The review starts right after the boundary has read the ledger it is about to write back."""
                found = ledger(*args)
                review.append(beside(lambda: hermes(state_dir, "pre_llm_call", REVIEW)))
                return found

            with replaced("_read_stdin_json", lambda **_kw: {"session_id": "s-1"}), \
                    replaced("_hermes_session_boundary", read_then_review), \
                    contextlib.redirect_stdout(io.StringIO()):
                HOOK_MODULE.main([state, "--source", f"hermes.{event}", "--target", TARGET, "--state-dir",
                                  str(state_dir), "--session-dir", str(Path(tmp) / "sessions")])
            check(len(review) == 1, f"{event} read the ledger once: {review}")
            review[0].join(10)
            check(not review[0].is_alive(), "and the review's hook finished after it")
            runs = record(state_dir)["hermes_runs"]
            check(len(runs["background_open"]) == 1 and runs["foreground_open"] is False,
                  f"{event} keeps the review that started beside it: {runs}")
    check(HOOK_MODULE._read_stdin_json is saved, "the hook is left as it was loaded")


def main() -> int:
    for name, case in sorted(globals().items()):
        if name.startswith("test_") and callable(case):
            case()
    print(f"pane_hook_record_lock_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
