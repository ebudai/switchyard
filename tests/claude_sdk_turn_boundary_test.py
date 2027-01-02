#!/usr/bin/env python3
"""SYRD-1110: in a `claude-sdk` pane, only a turn makes the pane busy, and every turn ends.

Seen live (2026-12-23): a message that belonged to no turn left `main` marked busy, and a background turn left the pane
without its prompt. Offline, against a scripted stand-in for the SDK's client whose messages carry the real type names
and fields, with the real pane hook writing the record the board reads, and with a real terminal pair for the input
line. `claude_sdk_real_package_test` runs the same pane with the real SDK.

* every message that begins no turn leaves an idle pane's record untouched, byte for byte;
* a turn Claude Code starts itself is busy until its result, an error, the end of the stream, or `/clear`;
* a prompt sent while such a turn runs gets its own reply, whether it waits for the next turn or is taken in;
* an interrupted turn's late result is not the next prompt's;
* an empty line entered during a turn, as `directorctl`'s second Enter is, leaves one prompt on the row, not two;
* the prompt is back before the board is told the pane is idle;
* text being typed when a background turn prints is on the prompt's row again, can be edited, and is sent once, whole.
  Text typed during a turn is there too (SYRD-1111), and the turn's line is gone before the board hears of idle;
* Ctrl-C ends the running turn and the ones Claude Code starts right after it, and nothing later (SYRD-1116): the pane
  says idle once, when the next prompt can be taken, and a line typed meanwhile waits for that;
* an interrupted answered turn is over at its result, however late, and is interrupted again if none comes; a prompt that
  waits behind the turn Ctrl-C ends is answered once, also by a new Claude Code, unless Ctrl-C comes again (SYRD-1139);
* the usage line counts every model's tokens, goes on when Claude Code dies or a session is resumed, and starts again
  at `/clear`;
* each message the role writes is on the screen as soon as it is complete, once, also when its turn fails, is
  interrupted or is cut off; a sub-agent's text and text given to the role are not printed; a refusal's text is said
  once, by the error line (SYRD-1133).
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import pty
import re
import signal
import sys
import tempfile
import termios
import time
import traceback
import types
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import claude_sdk_pane  # noqa: E402
from scripts.ticket_board import claude_sdk_input, claude_sdk_turns  # noqa: E402

CHECKS = 0
TARGET = "syrd-impl-1:0.0"
SID = "session-1"
WOKEN = {"kind": "task-notification"}


def check(condition: object, detail: str) -> None:
    global CHECKS
    CHECKS += 1
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")


def message(kind: str, **fields: Any) -> Any:
    """An SDK message: the pane knows it by its type's name and its fields."""
    return type(kind, (), {"session_id": SID, **fields})()


def init() -> Any:
    return message("SystemMessage", subtype="init", data={})


def said(text: str, **fields: Any) -> Any:
    return message("AssistantMessage", content=[types.SimpleNamespace(text=text)], parent_tool_use_id=None, **fields)


def result(**fields: Any) -> Any:
    return message("ResultMessage", **{"usage": {"input_tokens": 1, "output_tokens": 1}, "total_cost_usd": None,
                                       "is_error": False, "result": "", "origin": None, "terminal_reason": "completed",
                                       "user_message_uuid": None, "user_message_uuids": None, **fields})


#: What begins no turn. `commands_changed` comes when a skill file changes, which other sessions of the account do; the
#: next three are what a stopped background command sends, in order.
STRAY: dict[str, Callable[[], Any]] = {
    "commands_changed": lambda: message("SystemMessage", subtype="commands_changed", data={}),
    "task_updated": lambda: message("TaskUpdatedMessage", subtype="task_updated", status="killed", data={}),
    "task_notification": lambda: message("TaskNotificationMessage", subtype="task_notification", status="stopped", data={}),
    "background_tasks_changed": lambda: message("SystemMessage", subtype="background_tasks_changed", data={}),
    "task_started": lambda: message("TaskStartedMessage", subtype="task_started", data={}),
    "task_progress": lambda: message("TaskProgressMessage", subtype="task_progress", data={}),
    "session_state_changed": lambda: message("SystemMessage", subtype="session_state_changed", data={}),
    "a later system message": lambda: message("SystemMessage", subtype="not_known_yet", data={}),
    "hook event": lambda: message("HookEventMessage", subtype="hook_started", data={}),
    "rate limit": lambda: message("RateLimitEvent", rate_limit_info=None),
    "conversation reset": lambda: message("ConversationResetMessage", new_conversation_id="x"),
    "user message": lambda: message("UserMessage", content="replayed", parent_tool_use_id=None),
    "sub-agent output": lambda: message("AssistantMessage", content=[types.SimpleNamespace(text="SUBAGENT")],
                                        parent_tool_use_id="toolu_1"),
    "sub-agent stream": lambda: message("StreamEvent", event={}, parent_tool_use_id="toolu_1"),
    "a result with no turn": lambda: result(),
    "a failed result with no turn": lambda: result(is_error=True, result="late"),
}


class Client:
    """The SDK's client: what it is told to say, in one stream; prompts are recorded with their uuids."""

    latest: "Client"

    def __init__(self, *, options: Any) -> None:
        self.stream: asyncio.Queue[Any] = asyncio.Queue()
        self.sent: list[dict[str, Any]] = []
        self.interrupts = 0
        self.may_write = asyncio.Event()  # cleared: a prompt is still on its way to Claude Code
        self.may_write.set()
        self.answers_interrupts, self.close_seconds, self.closing, self.closed = True, 0.0, False, False
        Client.latest = self

    async def connect(self) -> None: ...

    async def disconnect(self) -> None:
        self.closing = True
        await asyncio.sleep(self.close_seconds)
        self.closed = True

    async def interrupt(self) -> None:
        self.interrupts += 1
        if not self.answers_interrupts:
            await asyncio.sleep(60)  # the SDK's own patience

    async def query(self, prompt: Any) -> None:
        if self.closing:
            raise RuntimeError("ProcessTransport is not ready for writing")
        await self.may_write.wait()
        self.sent += [m async for m in prompt]

    async def say(self, *messages: Any) -> None:
        for item in messages:
            await self.stream.put(item)
        await settle()

    async def receive_messages(self) -> Any:
        while (item := await self.stream.get()) is not None:
            if isinstance(item, Exception):
                raise item
            yield item


async def settle() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


async def until(condition: Callable[[], object], what: str, wait: float = 20.0) -> None:
    deadline = time.monotonic() + wait
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"FAILED CHECK: {what}")
        await asyncio.sleep(0.01)


class Rig:
    """A pane with the scripted client, the real hook and the record it writes."""

    def __init__(self, tmp: Path, out: Any = None, resume: str = "") -> None:
        for name in ("home", "work", "state", "sessions"):
            (tmp / name).mkdir(exist_ok=True)
        self.state_dir, self.out = tmp / "state", out or io.StringIO()
        env = {"PATH": f"{ROOT / 'scripts'}:{os.environ.get('PATH', '')}", "HOME": str(tmp / "home"),
               "ANTHROPIC_API_KEY": "sk-ant-api03-FAKE", "TICKET_BOARD_PANE_TARGET": TARGET,
               "ANTHROPIC_BASE_URL": "http://127.0.0.1:9",  # nothing listens: the proxy counts and forwards nowhere
               "TICKET_BOARD_PANE_STATE_DIR": str(self.state_dir), "TICKET_BOARD_PANE_SESSION_DIR": str(tmp / "sessions")}
        self.pane = claude_sdk_pane.ClaudeSdkPane(model="claude-opus-5-5", effort="", cwd=str(tmp / "work"), yolo=True,
                                                  resume=resume, environ=env, out=self.out, err=self.out)
        self.told: list[str] = []
        emit = self.pane.hooks.emit

        def recording(state: str, source: str, *args: Any, **kwargs: Any) -> Any:
            self.told.append(source.rsplit(".", 1)[-1])
            return emit(state, source, *args, **kwargs)
        self.pane.hooks.emit = recording  # type: ignore[method-assign]

    def record(self) -> bytes:
        return next(p for p in self.state_dir.glob("*.json") if "activity" not in p.name).read_bytes()

    def state(self) -> str:
        return json.loads(self.record())["state"]

    async def first_turn(self) -> Client:
        turn = asyncio.create_task(self.pane.handle_prompt("first"))
        await until(lambda: self.pane.backend._prompt and Client.latest.sent, "the first prompt was sent")
        await Client.latest.say(init(), said("FIRST"), result(origin=None))
        outcome = await turn
        check(outcome.ok and outcome.text == "FIRST" and self.state() == "idle", f"a prompt's turn ends idle: {outcome}")
        return Client.latest

    async def prompt(self, text: str) -> "asyncio.Task[Any]":
        before = len(Client.latest.sent)
        turn = asyncio.create_task(self.pane.handle_prompt(text))
        await until(lambda: len(Client.latest.sent) > before, f"{text!r} was sent")
        return turn


def with_rig(scenario: Callable[[Rig], Any], resume: str = "", before: Callable[[Path], None] | None = None) -> None:
    async def run() -> None:
        with tempfile.TemporaryDirectory(prefix="s1110.") as raw:
            if before:
                before(Path(raw))
            rig = Rig(Path(raw), resume=resume)
            try:
                rig.pane.emit_session_start(source="startup")
                await scenario(rig)
            finally:
                await rig.pane.backend.close()

    async def ends() -> None:
        try:
            await run()
        except Exception:  # a prompt left open takes the cancel asyncio.run ends with for a Ctrl-C, and the pane goes on
            traceback.print_exc()
            sys.stderr.flush()
            os._exit(1)
    asyncio.run(ends())


async def strays_change_nothing(rig: Rig) -> None:
    client = await rig.first_turn()
    before, told, printed = rig.record(), list(rig.told), rig.out.getvalue()
    for name, build in STRAY.items():
        await client.say(build())
        check(rig.told == told and rig.record() == before, f"{name} outside a turn leaves the idle record alone: {rig.told}")
    check(rig.out.getvalue() == printed, f"nothing of theirs is printed: {rig.out.getvalue()[len(printed):]!r}")
    turn = await rig.prompt("next")
    await client.say(init(), said("NEXT"), result())
    check((await turn).text == "NEXT", "and the next prompt gets its own reply")


async def a_woken_turn_is_busy_until_its_result(rig: Rig) -> None:
    client = await rig.first_turn()
    for opening in (init(), said("WOKEN"), message("StreamEvent", event={}, parent_tool_use_id=None)):
        await client.say(opening)
        check(rig.state() == "busy", f"{type(opening).__name__} of the main conversation begins a turn")
        await client.say(STRAY["task_updated"](), result(origin=WOKEN))
        check(rig.state() == "idle" and rig.told[-2:] == ["UserPromptSubmit", "Stop"], f"its result ends it: {rig.told}")
    check(rig.out.getvalue().count("[background] WOKEN") == 1, f"what it said is shown: {rig.out.getvalue()!r}")


async def a_woken_turn_ends_by_error(rig: Rig) -> None:
    client = await rig.first_turn()
    await client.say(init(), result(is_error=True, result="Your credit balance is too low", origin=WOKEN))
    record = json.loads(rig.record())
    check(record["state"] == "idle" and record["provider_error"]["error"] == "billing_error",
          f"a failed result ends it, with the provider's error for the board: {record}")
    await client.say(init(), result(is_error=True, terminal_reason="aborted_streaming", origin=WOKEN))
    check(rig.state() == "idle" and rig.told[-1] == "Stop" and claude_sdk_pane.INTERRUPTED_BANNER in rig.out.getvalue(),
          f"an interrupted one ends as interrupted, not as a provider's error: {rig.told}")
    await client.say(init(), said("PART"), None)
    check(rig.state() == "idle" and "[background] PART" in rig.out.getvalue(), f"the end of the stream ends it: {rig.told}")


async def a_woken_turn_ends_when_the_reader_fails_or_stops(rig: Rig) -> None:
    client = await rig.first_turn()
    await client.say(init(), RuntimeError("process exited"))
    check(rig.state() == "idle" and rig.told[-1] == "StopFailure", f"a broken stream ends it: {rig.told}")
    turn = asyncio.create_task(rig.pane.handle_prompt("again"))
    await until(lambda: Client.latest is not client and Client.latest.sent, "a new client takes the next prompt")
    await Client.latest.say(init(), said("AGAIN"), result())
    check((await turn).text == "AGAIN", "the next prompt is answered on a new connection")
    await Client.latest.say(init())
    check(rig.state() == "busy", "a woken turn runs")
    await rig.pane.handle_clear()
    check(rig.state() == "idle" and rig.pane._background_open is False and rig.pane.session_id != SID,
          f"/clear ends it and keeps the new session: {rig.told}")


async def a_prompt_behind_a_woken_turn(rig: Rig) -> None:
    client = await rig.first_turn()
    await client.say(init())
    turn = await rig.prompt("mine")
    sent = client.sent[-1]
    check(sent["message"]["content"] == "mine" and len(sent["uuid"]) == 36, f"a prompt carries a uuid: {sent}")
    await client.say(said("WOKEN"), result(origin=WOKEN))
    check(not turn.done() and rig.state() == "busy", f"the woken turn's result is not the prompt's: {rig.told}")
    check("[background] WOKEN" in rig.out.getvalue(), "the woken turn is shown as what it is")
    await client.say(init(), said("MINE"), result(user_message_uuid=sent["uuid"], user_message_uuids=[sent["uuid"]]))
    outcome = await turn
    check(outcome.text == "MINE" and rig.state() == "idle" and rig.told[-1] == "Stop", f"its own reply: {outcome} {rig.told}")


async def a_prompt_taken_in_by_a_woken_turn(rig: Rig) -> None:
    client = await rig.first_turn()
    await client.say(init())
    turn = await rig.prompt("mine")
    await client.say(said("BOTH"), result(origin=WOKEN, user_message_uuids=[client.sent[-1]["uuid"]]))
    await until(turn.done, "a woken turn that took the prompt in answers it")
    check(turn.result().text == "BOTH" and rig.state() == "idle" and rig.told[-1] == "Stop",
          f"and the pane is idle after it: {turn.result()} {rig.told}")


async def a_turn_that_begins_as_another_ends(rig: Rig) -> None:
    client = await rig.first_turn()
    turn = await rig.prompt("mine")
    for item in (init(), said("MINE"), result(), init()):  # all there before the prompt's turn is settled
        client.stream.put_nowait(item)
    check((await turn).text == "MINE" and rig.state() == "busy", f"the pane says the next turn runs: {rig.told}")
    check(rig.pane.activity.started is not None, "and still shows a turn running")
    await client.say(result(origin=WOKEN))
    check(rig.state() == "idle" and rig.pane.activity.started is None, f"until it ends: {rig.told}")


async def an_interrupted_turns_late_result(rig: Rig) -> None:
    client = await rig.first_turn()
    turn = await rig.prompt("one")
    old = client.sent[-1]["uuid"]
    await client.say(init())
    turn.cancel()
    check((await turn).interrupted and client.interrupts == 1 and rig.state() == "idle", "an interrupted prompt is idle")
    turn = await rig.prompt("two")
    await client.say(result(is_error=True, terminal_reason="aborted_streaming", user_message_uuid=old))
    check(not turn.done() and rig.state() == "busy", "its late result does not end the next prompt's turn")
    await client.say(init(), said("TWO"), result(user_message_uuid=client.sent[-1]["uuid"]))
    check((await turn).text == "TWO", "which gets its own")
    turn = await rig.prompt("given up")
    await client.say(init())
    turn.cancel()
    await turn
    told, printed = list(rig.told), rig.out.getvalue()
    await client.say(result(is_error=True, terminal_reason="aborted_tools", user_message_uuid=client.sent[-1]["uuid"]))
    check(rig.told == told and rig.out.getvalue() == printed, f"with nobody waiting, a late one says nothing: {rig.told}")
    turn = await rig.prompt("three")
    await client.say(init())
    turn.cancel()
    await turn
    await client.say(said("STILL GOING"))
    check(rig.state() == "busy", f"a turn that goes on after its prompt was given up is still busy: {rig.told}")
    await client.say(result())
    check(rig.state() == "idle", f"and ends: {rig.told}")


async def costs_follow_the_order_of_results(rig: Rig) -> None:
    client = await rig.first_turn()
    turn = await rig.prompt("mine")
    for item in (init(), result(total_cost_usd=0.25), init(), result(total_cost_usd=0.75, origin=WOKEN)):
        client.stream.put_nowait(item)
    outcome = await turn
    await settle()
    check(outcome.cost_usd == 0.25 and rig.pane.totals.total_cost_usd == 0.75,
          f"each result's cost is what it added, and the total is the last: {outcome} {rig.pane.totals}")


def used(tokens: int) -> dict[str, Any]:
    """A connection's running total, as `model_usage` gives it: here all of one model's input."""
    return {"claude-opus-5-5": {"inputTokens": tokens}}


async def answered(rig: Rig, text: str, **fields: Any) -> str:
    """One prompt's turn, ended with `fields`, on a new client where the last one is gone; returns what was printed."""
    printed, client, sent = len(rig.out.getvalue()), Client.latest, len(Client.latest.sent)
    turn = asyncio.create_task(rig.pane.handle_prompt(text))
    await until(lambda: len(Client.latest.sent) > (sent if Client.latest is client else 0), f"{text!r} was sent")
    await Client.latest.say(init(), said(text.upper()), result(**fields))
    await until(turn.done, f"{text!r} is answered")
    return rig.out.getvalue()[printed:]


def a_request(rig: Rig) -> None:
    """One request for a message through the pane's proxy, as Claude Code makes them."""
    proxy = rig.pane.backend._proxy
    request = urllib.request.Request(f"{proxy.base_url}/v1/messages?beta=true", data=b"{}", method="POST",
                                     headers={"x-api-key": proxy.proxy_token})
    try:
        urllib.request.urlopen(request, timeout=10).close()
    except urllib.error.HTTPError:
        pass  # nothing is behind the proxy here


async def usage_counts_every_model(rig: Rig) -> None:
    await rig.first_turn()  # no `model_usage`: the turn's own usage, 2 tokens
    a_request(rig)
    a_request(rig)
    printed = await answered(rig, "two", usage={"input_tokens": 1},
                             model_usage={"main": {"inputTokens": 12, "outputTokens": 5},  # the first turn's 2 among them
                                          "sub": {"cacheReadInputTokens": 7, "cacheCreationInputTokens": 3}})
    check("this turn 2 requests, 25 tokens" in printed, f"the sub-agent's model too: {printed!r}")


async def usage_outlives_claude_code(rig: Rig) -> None:
    client = await rig.first_turn()
    await answered(rig, "two", model_usage=used(15), total_cost_usd=0.25)
    await client.say(RuntimeError("Command failed with exit code -9"))  # it died between turns, leaving no cost-state
    printed = await answered(rig, "three", model_usage=used(15), total_cost_usd=0.25)
    check(Client.latest is not client, "a new Claude Code was started")
    check("this turn 0 requests, 15 tokens, $0.2500 | session 0 requests, 30 tokens, $0.5000" in printed,
          f"the session's tokens go on as its dollars do: {printed!r}")
    printed = await answered(rig, "four", model_usage=used(40), total_cost_usd=0.5)
    check("25 tokens" in printed and "55 tokens, $0.7500" in printed, f"and from there: {printed!r}")


async def usage_of_a_resumed_session(rig: Rig) -> None:
    printed = await answered(rig, "first", model_usage=used(135), total_cost_usd=0.75)
    check("this turn 0 requests, 15 tokens, $0.2500 | session 0 requests, 135 tokens, $0.7500" in printed,
          f"counted on from the transcript, the turn only what it added: {printed!r}")


def a_past_session(tmp: Path) -> None:
    (tmp / "home").mkdir()
    (tmp / "work").mkdir()
    path = claude_sdk_pane.transcript_path_for(tmp / "work", SID, home=tmp / "home")
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"type": "cost-state", "totalCostUSD": 0.5,
                                "modelUsage": {"claude-opus-5-5": {"inputTokens": 100, "outputTokens": 20}}}) + "\n")


async def clear_forgets_the_old_session(rig: Rig) -> None:
    await rig.first_turn()
    await answered(rig, "two", model_usage=used(500), total_cost_usd=0.25)
    a_request(rig)  # one of the cleared session's, not yet counted in a turn
    await Client.latest.say(message("SystemMessage", subtype="background_tasks_changed",
                                    data={"tasks": [{"description": "sweep"}]}))
    check(rig.pane.activity.background == ["sweep"], f"background work is named: {rig.pane.activity.background}")
    await rig.pane.handle_clear()
    check(rig.pane.activity.background == [], "and no longer after /clear")
    printed = await answered(rig, "new", model_usage=used(15), total_cost_usd=0.125)
    check("this turn 0 requests, 15 tokens, $0.1250 | session 0 requests, 15 tokens, $0.1250" in printed,
          f"requests, tokens and dollars start again: {printed!r}")


async def a_dead_claude_code_leaves_no_background_names(rig: Rig) -> None:
    client = await rig.first_turn()
    await client.say(message("SystemMessage", subtype="background_tasks_changed",
                             data={"tasks": [{"description": "sweep"}]}))
    await client.say(RuntimeError("died"))
    check(rig.pane.activity.background == [], f"its commands died with it: {rig.pane.activity.background}")


async def a_display_fault_does_not_end_the_reader(rig: Rig) -> None:
    await rig.first_turn()

    def broken(_message: Any) -> None:
        raise ValueError("display")
    rig.pane.backend.on_message = broken
    printed = await answered(rig, "two")
    check("TWO" in printed and rig.state() == "idle" and not rig.pane.backend._client_dead, f"the turn ends: {printed!r}")


async def an_error_is_shown_before_the_board_hears_of_it(rig: Rig) -> None:
    await rig.first_turn()
    at_failure: list[bool] = []
    emit = rig.pane.hooks.emit

    def noting(state: str, source: str, *args: Any, **kwargs: Any) -> Any:
        if "StopFailure" in source:
            at_failure.append("claude-sdk error (api_error): BROKEN" in rig.out.getvalue())
        return emit(state, source, *args, **kwargs)
    rig.pane.hooks.emit = noting  # type: ignore[method-assign]
    await answered(rig, "two", is_error=True, result="BROKEN")
    check(at_failure == [True], f"printed, then told: {at_failure}")


def times(printed: str, words: str) -> int:
    return printed.count(words)


async def each_message_is_shown_when_it_is_complete(rig: Rig) -> None:
    client = await rig.first_turn()
    before = len(rig.out.getvalue())
    turn = await rig.prompt("mine")
    await client.say(init(), said("PART-ONE"))
    check(times(rig.out.getvalue()[before:], "PART-ONE") == 1 and not turn.done() and rig.state() == "busy",
          f"the first message is shown while its turn runs: {rig.out.getvalue()[before:]!r}")
    await client.say(said("\n\n"), said("PART-TWO"))
    check(rig.out.getvalue()[before:] == "PART-ONE\n\nPART-TWO\n",
          f"in order, a blank line between them, nothing for an empty one: {rig.out.getvalue()[before:]!r}")
    await client.say(result())
    printed = rig.out.getvalue()[before:]
    check(printed.startswith("PART-ONE\n\nPART-TWO\nusage: this turn") and times(printed, "PART-") == 2,
          f"and nothing again at the end: {printed!r}")
    check((await turn).text == "PART-ONE\n\n\n\nPART-TWO", f"the reply is still all of it: {turn.result()!r}")
    printed = await answered(rig, "next")
    check(printed.startswith("NEXT\nusage"), f"a new turn's first message has no blank line before it: {printed!r}")


async def a_woken_turn_shows_each_message_as_its_own(rig: Rig) -> None:
    client = await rig.first_turn()
    before = len(rig.out.getvalue())
    await client.say(init(), said("WOKEN-ONE"))
    check(rig.out.getvalue()[before:] == "\n[background] WOKEN-ONE\n" and rig.state() == "busy",
          f"shown while the woken turn runs: {rig.out.getvalue()[before:]!r}")
    await client.say(said("WOKEN-TWO"), result(origin=WOKEN))
    printed = rig.out.getvalue()[before:]
    check(printed.startswith("\n[background] WOKEN-ONE\n\n[background] WOKEN-TWO\nusage")
          and times(printed, "WOKEN-") == 2, f"each one marked, each once: {printed!r}")


async def only_what_the_role_writes_is_shown(rig: Rig) -> None:
    client = await rig.first_turn()
    before = len(rig.out.getvalue())
    turn = await rig.prompt("mine")
    await client.say(init(), said("OWN"),
                     message("AssistantMessage", content=[types.SimpleNamespace(text="SUBTEXT")],
                             parent_tool_use_id="toolu_1"),
                     message("UserMessage", content=[types.SimpleNamespace(text="GIVEN")], parent_tool_use_id=None),
                     result())
    printed = rig.out.getvalue()[before:]
    check("OWN" in printed and "SUBTEXT" not in printed and "GIVEN" not in printed,
          f"a sub-agent's and a given text are not the role's: {printed!r}")
    check((await turn).text == "OWN", f"nor part of its reply: {turn.result()!r}")


async def a_refusal_is_said_once(rig: Rig) -> None:
    client = await rig.first_turn()
    before = len(rig.out.getvalue())
    turn = await rig.prompt("mine")
    await client.say(init(), said("PART"), said("API Error: 400 refused", error="unknown"))
    check("PART" in rig.out.getvalue()[before:] and "API Error" not in rig.out.getvalue()[before:],
          f"Claude Code's own words for a failure wait for the result: {rig.out.getvalue()[before:]!r}")
    await client.say(result(is_error=True, result="API Error: 400 refused"))
    await turn
    printed = rig.out.getvalue()[before:]
    check(times(printed, "PART") == 1 and times(printed, "API Error: 400 refused") == 1
          and "claude-sdk error (api_error): API Error: 400 refused" in printed,
          f"the reply once and the error once: {printed!r}")


async def a_failed_turn_with_no_reason_does_not_repeat_the_reply(rig: Rig) -> None:
    client = await rig.first_turn()
    before = len(rig.out.getvalue())
    turn = await rig.prompt("mine")
    await client.say(init(), said("PART"), result(is_error=True, result=""))
    outcome = await turn
    printed = rig.out.getvalue()[before:]
    check(times(printed, "PART") == 1 and "claude-sdk error (api_error): Claude Code gave no reason" in printed,
          f"the reply is on the screen already: {printed!r}")
    check(outcome.error_message == "PART", f"the record keeps what it had: {outcome}")

    before = len(rig.out.getvalue())
    turn = await rig.prompt("again")
    await client.say(init(), said("PART"), said("NOT-SHOWN", error="unknown"), result(is_error=True, result=""))
    await turn
    printed = rig.out.getvalue()[before:]
    check(times(printed, "PART") == 1 and "claude-sdk error (api_error): NOT-SHOWN" in printed,
          f"what was held back is the reason: {printed!r}")

    before = len(rig.out.getvalue())
    await client.say(init(), said("WOKEN"), result(is_error=True, result="", origin=WOKEN))
    printed = rig.out.getvalue()[before:]
    check(times(printed, "WOKEN") == 1 and "claude-sdk background error (api_error): Claude Code gave no reason" in printed,
          f"the same for a woken turn: {printed!r}")


async def what_was_written_is_there_once_however_the_turn_ends(rig: Rig) -> None:
    client = await rig.first_turn()
    before = len(rig.out.getvalue())
    turn = await rig.prompt("mine")
    await client.say(init(), said("CUT-PART"), result(terminal_reason="aborted_streaming", is_error=True))
    await turn
    printed = rig.out.getvalue()[before:]
    check(times(printed, "CUT-PART") == 1 and printed.index("CUT-PART") < printed.index("Interrupted"),
          f"interrupted: {printed!r}")

    before = len(rig.out.getvalue())
    turn = await rig.prompt("then")
    await client.say(init(), said("DIED-PART"), None)  # Claude Code goes away mid-turn
    outcome = await turn
    printed = rig.out.getvalue()[before:]
    check(outcome.ok and outcome.text == "DIED-PART" and times(printed, "DIED-PART") == 1, f"cut off: {printed!r}")


async def a_message_that_did_not_reach_the_screen_is_printed_at_the_end(rig: Rig) -> None:
    client = await rig.first_turn()
    shown = rig.pane.backend.on_text

    def broken(text: str, background: bool, follows: bool) -> None:
        if "LOST" in text:
            raise ValueError("display")
        shown(text, background, follows)
    rig.pane.backend.on_text = broken
    before = len(rig.out.getvalue())
    turn = await rig.prompt("mine")
    await client.say(init(), said("LOST-ONE"), said("KEPT-TWO"))
    check("LOST-ONE" not in rig.out.getvalue()[before:] and "KEPT-TWO" in rig.out.getvalue()[before:]
          and not rig.pane.backend._client_dead, f"the reader goes on: {rig.out.getvalue()[before:]!r}")
    await client.say(result())
    await turn
    printed = rig.out.getvalue()[before:]
    check(times(printed, "LOST-ONE") == 1 and times(printed, "KEPT-TWO") == 1, f"each once: {printed!r}")

    before = len(rig.out.getvalue())
    await client.say(init(), said("LOST-WOKEN"), said("SEEN-WOKEN"), result(origin=WOKEN))
    printed = rig.out.getvalue()[before:]
    check(times(printed, "[background] LOST-WOKEN") == 1 and times(printed, "SEEN-WOKEN") == 1,
          f"a woken turn's too, and only that one: {printed!r}")

    before = len(rig.out.getvalue())
    turn = await rig.prompt("then")
    await client.say(init(), said("LOST-CUT"), None)
    await turn
    check(times(rig.out.getvalue()[before:], "LOST-CUT") == 1, f"a cut-off turn's too: {rig.out.getvalue()[before:]!r}")


async def a_key_in_a_message_is_redacted(rig: Rig) -> None:
    client = await rig.first_turn()
    before = len(rig.out.getvalue())
    turn = await rig.prompt("mine")
    await client.say(init(), said(f"key sk-ant-api03-FAKE and {rig.pane.backend._proxy.proxy_token} here"))
    check("key [REDACTED] and [REDACTED] here" in rig.out.getvalue()[before:]
          and "sk-ant" not in rig.out.getvalue()[before:], f"as it is shown: {rig.out.getvalue()[before:]!r}")
    await client.say(result())
    await turn


class Terminal:
    """The pane's REPL on a real terminal pair; `screen` is all it was sent."""

    def __init__(self, rig: Rig) -> None:
        self.rig, (self.master, slave) = rig, pty.openpty()
        self.tty = os.fdopen(slave, "r+b", buffering=0)
        self.text = io.TextIOWrapper(self.tty, encoding="utf-8", write_through=True)
        self.screen = self.written = ""
        os.set_blocking(self.master, False)
        rig.out = rig.pane.out = rig.pane.err = self
        self.settings = termios.tcgetattr(self.tty.fileno())

    # what the pane writes to and reads from
    def write(self, text: str) -> None:
        self.written += text
        os.write(self.tty.fileno(), text.encode())

    def flush(self) -> None: ...
    def isatty(self) -> bool: return True
    def fileno(self) -> int: return self.tty.fileno()

    def type(self, text: str) -> None:
        os.write(self.master, text.encode())

    def seen(self) -> str:
        try:
            while data := os.read(self.master, 65536):
                self.screen += data.decode(errors="replace").replace("\r\n", "\n")
        except (BlockingIOError, OSError):
            pass
        return self.screen

    def rows(self) -> list[str]:
        """What is on the screen: the few controls the pane writes, played over plain rows."""
        rows, row, col, kept = [""], 0, 0, (0, 0)
        for part in re.split(r"(\x1b\[[0-9;]*[A-Za-z]|\x1b[78]|[\r\n])", self.seen()):
            if part == "\x1b7":
                kept = (row, col)
            elif part == "\x1b8":
                row, col = kept
            elif part == "\r":
                col = 0
            elif part == "\n":
                row, col = row + 1, 0
                rows += [""] * (row + 1 - len(rows))
            elif part.startswith("\x1b[") and part.endswith("A"):
                row = max(0, row - int(part[2:-1] or 1))
            elif part.startswith("\x1b[") and part.endswith("B"):
                row = min(len(rows) - 1, row + int(part[2:-1] or 1))
            elif part == "\x1b[2K":
                rows[row] = ""
            elif part == "\x1b[J":
                rows[row:] = [rows[row][:col]]
            elif part == "\x1b[K":
                rows[row] = rows[row][:col]
            elif not part.startswith("\x1b["):
                rows[row] = rows[row][:col].ljust(col) + part + rows[row][col + len(part):]
                col += len(part)
        while len(rows) > 1 and len(rows) - 1 > row and not rows[-1]:
            rows.pop()  # cleared rows below the cursor
        return rows

    def last_row(self) -> str:
        return self.rows()[-1]

    async def shows(self, row: str, what: str) -> None:
        await until(lambda: self.last_row().rstrip(" ") == row.rstrip(" "), f"{what}: last row {row!r}, got {self.last_row()!r}")


async def the_prompt_comes_back(rig: Rig) -> None:
    terminal = Terminal(rig)
    repl = asyncio.create_task(rig.pane.run_repl(terminal))
    await terminal.shows("> ", "a prompt at the start")
    terminal.type("first\n")
    await until(lambda: rig.pane.backend._prompt and Client.latest.sent, "a typed line is sent")
    client = Client.latest
    await client.say(init(), said("FIRST"), result())
    await terminal.shows("> ", "a prompt after a prompt's turn")

    # What the pane had written when it told the board a turn was over: the board may type at once.
    at_idle: list[str] = []
    shown_at_idle: list[str] = []
    emit = rig.pane.hooks.emit

    def noting(state: str, source: str, *args: Any, **kwargs: Any) -> Any:
        if "Stop" in source:
            at_idle.append(terminal.last_row().rstrip())
            shown_at_idle.extend(row for row in terminal.rows() if row.startswith("working "))
        return emit(state, source, *args, **kwargs)
    rig.pane.hooks.emit = noting  # type: ignore[method-assign]

    async def woken(text: str = "WOKEN", **fields: Any) -> None:
        await client.say(init(), said(text), result(origin=WOKEN, **fields))
        await until(lambda: rig.state() == "idle", f"idle after {text}")

    for text, fields in (("WOKEN", {}), ("FAILED", {"is_error": True, "result": "FAILED"})):
        await woken(text, **fields)
        check(at_idle[-1] == ">", f"the prompt is back before the board hears of idle: {at_idle}")
        await terminal.shows("> ", "a prompt after a background turn or its error")
        check(text in terminal.seen(), f"{text} is shown above it")

    # Half a message typed when a background turn prints.
    terminal.type("half a mess")
    await terminal.shows("> half a mess", "what is typed is on the prompt's row")
    await woken("DURING")
    check(at_idle[-1] == "> half a mess", f"and what is typed with it: {at_idle}")
    await terminal.shows("> half a mess", "and is there again below what was printed")
    check(len(client.sent) == 1, f"nothing of it was sent: {client.sent[1:]}")
    terminal.type("\x7f\x7f")
    await terminal.shows("> half a me", "it can still be erased")
    await woken("AGAIN")
    terminal.type("al é\n")
    await until(lambda: len(client.sent) == 2, "Enter sends it")
    check(client.sent[1]["message"]["content"] == "half a meal é", f"once, whole: {client.sent[1:]}")
    check(terminal.rows().count("> half a meal é") == 1, f"and it stays above its turn: {terminal.rows()}")
    terminal.type("typed ahead")  # while the prompt's turn runs
    await terminal.shows("> typed ahead", "typing during a turn is on the prompt's row")
    await client.say(init(), said("SECOND"), result())
    await terminal.shows("> typed ahead", "typed during a turn, it is on the next prompt's row")
    terminal.type("\x15")
    await terminal.shows("> ", "Ctrl-U clears it")
    terminal.type("new")
    await terminal.shows("> new", "typing goes on")
    await woken("THIRD")
    os.kill(os.getpid(), signal.SIGINT)
    await until(lambda: terminal.rows()[-3:] == ["> new^C", "", "> "], "Ctrl-C drops it and says so")
    terminal.type("last one\n")
    await until(lambda: len(client.sent) == 3, "the next line is sent")
    check(client.sent[2]["message"]["content"] == "last one", f"without what was dropped: {client.sent[2]}")
    await terminal.shows("> ", "a prompt below the line that was sent")
    rows = terminal.rows()
    terminal.type("\n\n")  # as `directorctl`'s second Enter is, and a third
    await asyncio.sleep(0.2)
    check(terminal.rows() == rows and len(client.sent) == 3, f"empty lines send and add nothing: {terminal.rows()[-6:]}")
    await client.say(init(), said("DONE"), result())
    await terminal.shows("> ", "and one prompt is on the row")
    terminal.type("held")
    await terminal.shows("> held", "a line is begun")
    terminal.type("\x1b[D")
    await woken("FOURTH")
    await terminal.shows("> held^[[D", "a control character is shown, never sent to the terminal")
    check(at_idle and not shown_at_idle, f"no turn's line was left when the board heard of idle: {shown_at_idle}")
    terminal.type("\x15/quit\n")
    check(await asyncio.wait_for(repl, 20) == 0, "the pane exits")
    check(termios.tcgetattr(terminal.fileno()) == terminal.settings, "and leaves the terminal as it found it")


async def a_line_that_ends_as_the_prompt_is_redrawn(rig: Rig) -> None:
    terminal = Terminal(rig)
    lines = claude_sdk_input.PromptInput(terminal, terminal)
    lines.show("> ")
    waiting = asyncio.create_task(lines.readline())
    await settle()
    terminal.type("whole line\nand a half")
    time.sleep(0.05)  # there, and the event loop has not looked yet
    terminal.write("\n[background] WOKEN\n")
    lines.show("> ")
    check(await asyncio.wait_for(waiting, 5) == "whole line\n", "a finished line is not left waiting")
    await terminal.shows("> and a half", "and the unfinished one is shown")
    lines.close()
    check(termios.tcgetattr(terminal.fileno()) == terminal.settings, "closing gives the terminal its settings back")


ABORTED = {"is_error": True, "terminal_reason": "aborted_streaming"}


async def a_repl(rig: Rig) -> "tuple[Terminal, asyncio.Task[int], Client]":
    """The pane at its prompt after one answered turn. A stop's waits are short here."""
    terminal = Terminal(rig)
    repl = asyncio.create_task(rig.pane.run_repl(terminal))
    rig.pane._stop.quiet, rig.pane._stop.grace = 0.3, 1.0
    await terminal.shows("> ", "a prompt at the start")
    terminal.type("first\n")
    await until(lambda: rig.pane.backend._prompt and Client.latest.sent, "first prompt sent")
    await Client.latest.say(init(), said("FIRST"), result())
    await until(lambda: rig.state() == "idle", "idle after the first prompt")
    await terminal.shows("> ", "and its prompt")
    rig.told.clear()
    return terminal, repl, Client.latest


async def leaves(terminal: Terminal, repl: "asyncio.Task[int]") -> None:
    terminal.type("/quit\n")
    check(await asyncio.wait_for(repl, 20) == 0, "the pane exits")


def banners(terminal: Terminal) -> int:
    return terminal.rows().count(claude_sdk_pane.INTERRUPTED_BANNER)


async def ctrl_c_stops_a_background_turn(rig: Rig) -> None:
    terminal, repl, client = await a_repl(rig)
    check(not (termios.tcgetattr(terminal.fileno())[3] & termios.ISIG), "ISIG cleared while pane edits the line")
    await client.say(init())
    check(rig.state() == "busy" and json.loads(rig.record())["source"] == claude_sdk_turns.SELF_STARTED_SOURCE,
          f"the record says Claude Code began the turn itself: {rig.record()!r}")
    terminal.type("half draft")
    await terminal.shows("> half draft", "draft shown during background turn")
    terminal.type("\x03")
    await until(lambda: client.interrupts == 1, "Ctrl-C interrupts a background turn")
    await terminal.shows("> ", "the draft is discarded")
    check("^C" not in terminal.seen(), f"no ^C is printed: {terminal.seen()!r}")
    terminal.type("\x03")
    await settle()
    check(client.interrupts == 1, f"a second Ctrl-C does not interrupt twice: {client.interrupts}")
    await client.say(result(**ABORTED, origin=WOKEN))
    await until(lambda: rig.state() == "idle", "the aborted turn ends idle")
    check(rig.told == ["UserPromptSubmit", "Stop"] and banners(terminal) == 1
          and not any(r.startswith("working ") for r in terminal.rows()),
          f"one banner, no working line, idle told once: {rig.told} {terminal.rows()}")
    await terminal.shows("> ", "the prompt is back")
    terminal.type("after\n")
    await until(lambda: len(client.sent) == 2, "the next prompt is sent")
    await client.say(init())
    check(json.loads(rig.record())["source"] == "claude-sdk.UserPromptSubmit", f"a typed turn is not said to be Claude Code's own: {rig.record()!r}")
    await client.say(said("AFTER"), result(user_message_uuid=client.sent[-1]["uuid"]))
    await until(lambda: rig.state() == "idle" and "AFTER" in terminal.seen(), "the next prompt gets its own answer")

    # A result that does not say it was aborted, after a signal from outside.
    await client.say(init())
    os.kill(os.getpid(), signal.SIGINT)
    await until(lambda: client.interrupts == 2, "SIGINT also interrupts a background turn")
    await client.say(result(is_error=True, terminal_reason=None, result="cancelled", origin=WOKEN))
    await until(lambda: rig.state() == "idle", "idle without an aborted* terminal_reason")
    check(rig.told[-1] == "Stop", f"Stop, not StopFailure: {rig.told}")

    # A turn that was done just before the interrupt reached it.
    await client.say(init(), said("JUST-DONE"))
    terminal.type("\x03")
    await until(lambda: client.interrupts == 3, "interrupted")
    told = len(rig.told)
    await client.say(result(origin=WOKEN))
    await until(lambda: rig.state() == "idle", "idle")
    check("[background] JUST-DONE" in terminal.seen() and rig.told[told:] == ["Stop"], f"its reply is shown: {rig.told[told:]}")

    # At an idle prompt, Ctrl-C prints ^C and interrupts nothing.
    terminal.type("idle draft\x03")
    await until(lambda: terminal.rows()[-3:] == ["> idle draft^C", "", "> "], "idle Ctrl-C behaves as before")
    check(client.interrupts == 3, "idle Ctrl-C does not interrupt")
    await leaves(terminal, repl)
    check(termios.tcgetattr(terminal.fileno()) == terminal.settings, "terminal settings restored")


async def ctrl_c_takes_in_waiting_news(rig: Rig) -> None:
    terminal, repl, client = await a_repl(rig)
    await client.say(init())
    terminal.type("\x03")
    await until(lambda: client.interrupts == 1, "the running turn is interrupted")
    # The next turn begins at once, before anything else runs here.
    await client.say(result(**ABORTED, origin=WOKEN), init())
    await until(lambda: client.interrupts == 2, "and the one that follows it")
    check(rig.told == ["UserPromptSubmit"], f"the board has not heard of idle, nor of another turn: {rig.told}")
    await client.say(result(**ABORTED, origin=WOKEN))
    await asyncio.sleep(0.1)
    await client.say(init())
    await until(lambda: client.interrupts == 3, "and one that begins a moment later")
    await client.say(result(**ABORTED, origin=WOKEN))
    await until(lambda: rig.state() == "idle", "then idle")
    check(rig.told == ["UserPromptSubmit", "Stop"] and banners(terminal) == 1, f"once: {rig.told} {terminal.rows()}")
    check(Client.latest is client and not client.closing, "with the same Claude Code")

    # The same after an answered turn, for longer than its own cancel waits.
    terminal.type("question\n")
    await until(lambda: len(client.sent) == 2, "a prompt is sent")
    await client.say(init())
    terminal.type("\x03")
    await until(lambda: client.interrupts == 4, "an answered turn is interrupted")
    rig.told.clear()
    await client.say(result(**ABORTED, user_message_uuid=client.sent[-1]["uuid"]), init())
    await until(lambda: client.interrupts == 5, "and the turn that follows it")
    await asyncio.sleep(0.5)
    check(rig.told == [] and rig.state() == "busy", f"not idle before that one ends: {rig.told}")
    await client.say(result(**ABORTED, origin=WOKEN))
    await until(lambda: rig.state() == "idle", "then idle")
    await asyncio.sleep(0.1)
    check(rig.told == ["Stop"] and banners(terminal) == 2 and not client.closing, f"once: {rig.told} {terminal.rows()}")
    await leaves(terminal, repl)


async def an_old_ctrl_c_leaves_later_turns_alone(rig: Rig) -> None:
    terminal, repl, client = await a_repl(rig)
    stop = rig.pane._stop
    stop.quiet, stop.grace = 0.05, 0.4
    await client.say(init())
    terminal.type("\x03")
    await until(lambda: client.interrupts == 1, "interrupted")
    await client.say(result(**ABORTED, origin=WOKEN))
    await until(lambda: rig.state() == "idle", "idle")
    await client.say(init())  # a command that finished later
    await asyncio.sleep(3 * stop.grace)
    check(client.interrupts == 1 and not client.closing and rig.pane._background_open and rig.state() == "busy",
          f"a later background turn goes on: {client.interrupts} {client.closing} {rig.state()}")
    await client.say(said("LATER"), result(origin=WOKEN))
    check("[background] LATER" in terminal.seen() and rig.state() == "idle", "and is shown")

    await client.say(init())
    terminal.type("\x03")
    await until(lambda: client.interrupts == 2, "interrupted")
    terminal.type("typed\n")
    await asyncio.sleep(0.1)
    check(len(client.sent) == 1, "a line typed during a stop waits")
    await client.say(result(**ABORTED, origin=WOKEN))
    await until(lambda: len(client.sent) == 2, "and is sent when the stop is over")
    check(rig.told[-2:] == ["Waiting", "UserPromptSubmit"], f"busy until it is sent, never idle between: {rig.told}")
    await client.say(init())
    await asyncio.sleep(3 * stop.grace)
    check(client.interrupts == 2 and not client.closing and rig.state() == "busy", "the prompt's turn goes on")
    await client.say(said("TYPED"), result(user_message_uuid=client.sent[-1]["uuid"]))
    await until(lambda: "TYPED" in terminal.seen() and rig.state() == "idle", "and is answered")

    await client.say(init())
    terminal.type("\x03")
    await until(lambda: client.interrupts == 3, "interrupted")
    terminal.type("dropped\n")
    await until(lambda: "> dropped" in terminal.rows(), "a line waits")
    terminal.type("\x03")
    await settle()
    await client.say(result(**ABORTED, origin=WOKEN))
    await until(lambda: rig.state() == "idle", "idle")
    await terminal.shows("> ", "the prompt is back")
    await asyncio.sleep(0.3)  # long enough for a line that was kept to be sent
    check(len(client.sent) == 2 and rig.told[-1] == "Stop", f"Ctrl-C again dropped it: {client.sent} {rig.told}")
    await leaves(terminal, repl)


async def ctrl_c_replaces_a_hung_claude_code(rig: Rig) -> None:
    terminal, repl, client = await a_repl(rig)
    before = claude_sdk_pane.INTERRUPT_SECONDS
    for answers, text in ((True, "one"), (False, "two")):  # the interrupt is taken and no result comes, or it is not taken
        client.answers_interrupts, client.close_seconds = answers, 0.6
        claude_sdk_pane.INTERRUPT_SECONDS = 0.3
        rig.told.clear()
        await client.say(init())
        terminal.type("\x03")
        await until(lambda: client.closing, "it is closed")
        check(rig.told == ["UserPromptSubmit"] and not client.closed, f"no idle while it closes: {rig.told}")
        if answers:  # typed while it closes; otherwise as soon as the record says idle
            terminal.type(text + "\n")
        ended = "Waiting" if answers else "Stop"  # a prompt that waits keeps the pane busy
        await until(lambda: ended in rig.told, "the turn is over")
        check(client.closed, "only once it is closed")
        check(not answers or "Stop" not in rig.told, f"never idle while the prompt waits: {rig.told}")
        if not answers:
            terminal.type(text + "\n")
        await until(lambda: Client.latest is not client and Client.latest.sent, "the next prompt goes to a new one")
        client = Client.latest
        check([m["message"]["content"] for m in client.sent] == [text], f"once: {client.sent}")
        await client.say(init(), said(f"REPLY-{text}"), result(user_message_uuid=client.sent[-1]["uuid"]))
        await until(lambda: f"REPLY-{text}" in terminal.seen() and rig.state() == "idle", "and is answered")
    claude_sdk_pane.INTERRUPT_SECONDS = before
    check("error" not in terminal.seen(), f"nothing failed: {terminal.seen()!r}")
    await leaves(terminal, repl)


def contents(client: Client) -> list[str]:
    return [m["message"]["content"] for m in client.sent]


async def answers(rig: Rig, terminal: Terminal, client: Client, text: str) -> None:
    """`text` is the last prompt sent; its turn runs and ends."""
    await until(lambda: contents(client)[-1:] == [text], f"{text!r} is sent: {contents(client)}")
    await client.say(init(), said(f"REPLY-{text}"), result(user_message_uuid=client.sent[-1]["uuid"]))
    await until(lambda: f"REPLY-{text}" in terminal.seen(), f"{text!r} is answered")


async def an_interrupted_turn_is_over_at_its_result(rig: Rig) -> None:
    terminal, repl, client = await a_repl(rig)
    stop = rig.pane._stop
    stop.quiet, stop.grace, stop.once_more = 0.1, 20.0, 20.0
    terminal.type("slow to end\n")
    await until(lambda: len(client.sent) == 2, "sent")
    await client.say(init())
    rig.told.clear()
    terminal.type("\x03")
    await until(lambda: client.interrupts == 1, "interrupted")
    terminal.type("next\n")
    await asyncio.sleep(1.0)  # longer than any wait that does not look at the turn
    check(rig.told == [] and rig.state() == "busy" and len(client.sent) == 2 and client.interrupts == 1,
          f"not idle, and nothing sent, before its result: {rig.told} {contents(client)}")
    await client.say(result(**ABORTED, user_message_uuid=client.sent[-1]["uuid"]))
    await answers(rig, terminal, client, "next")
    await until(lambda: rig.state() == "idle", "idle")
    check(rig.told == ["Waiting", "UserPromptSubmit", "Stop"] and banners(terminal) == 1,
          f"idle once, when the prompt that waited is over: {rig.told}")

    stop.once_more = 0.2  # Claude Code misses an interrupt that comes with the prompt
    terminal.type("missed\n")
    await until(lambda: len(client.sent) == 4, "sent")
    await client.say(init())
    terminal.type("\x03")
    await until(lambda: client.interrupts == 3, "a turn that does not end is interrupted again")
    await asyncio.sleep(0.5)
    check(client.interrupts == 3 and not client.closing, "once, and Claude Code is kept")
    await client.say(result(**ABORTED, user_message_uuid=client.sent[-1]["uuid"]))
    await until(lambda: rig.state() == "idle" and banners(terminal) == 2, "idle")

    client.may_write.clear()
    terminal.type("on its way\n")
    await until(lambda: rig.pane.backend._prompt, "being written")
    terminal.type("\x03")
    await asyncio.sleep(0.4)
    check(client.interrupts == 3, "the interrupt does not overtake the prompt")
    client.may_write.set()
    await until(lambda: client.interrupts == 4, "it follows it")
    await client.say(init(), result(**ABORTED, user_message_uuid=client.sent[-1]["uuid"]))
    await until(lambda: rig.state() == "idle" and banners(terminal) == 3, "idle")
    await leaves(terminal, repl)


async def lines_that_wait_outlive_ctrl_c(rig: Rig) -> None:
    terminal, repl, client = await a_repl(rig)
    rig.pane._stop.quiet = 0.1

    def source() -> str:
        return json.loads(rig.record())["source"]

    async def running(text: str, *behind: str) -> None:
        terminal.type(text + "\n")
        await until(lambda: contents(client)[-1] == text, "sent")
        await client.say(init())
        for line in behind:
            terminal.type(line + "\n")
        await until(lambda: len(rig.pane._lines._lines) == len(behind), "they wait")

    await running("long", "one", "two")
    terminal.type("a draft\x03")
    await until(lambda: client.interrupts == 1, "interrupted")
    terminal.type("three\n")
    await client.say(result(**ABORTED, user_message_uuid=client.sent[-1]["uuid"]))
    for text, kept in (("one", True), ("two", True), ("three", False)):
        await until(lambda: contents(client)[-1] == text, f"{text} runs")
        check((source() == claude_sdk_turns.KEPT_SOURCE) == kept, f"{text}, kept over Ctrl-C {kept}: {source()}")
        await answers(rig, terminal, client, text)
    await until(lambda: rig.state() == "idle", "idle")
    check(contents(client) == ["first", "long", "one", "two", "three"], f"each once, in order: {contents(client)}")

    await running("long again", "four", "five")
    terminal.type("\x03")
    await until(lambda: client.interrupts == 2, "interrupted")
    terminal.type("\x03")
    await until(lambda: not rig.pane._lines._lines, "Ctrl-C again drops what waits")
    check(client.interrupts == 2, "and interrupts nothing more")
    await client.say(result(**ABORTED, user_message_uuid=client.sent[-1]["uuid"]))
    await until(lambda: rig.state() == "idle", "idle")
    terminal.type("six\n")
    await answers(rig, terminal, client, "six")
    check(contents(client)[-2:] == ["long again", "six"] and "UserPromptSubmit" == rig.told[-2], f"{contents(client)}")
    await leaves(terminal, repl)


async def a_prompt_behind_the_turn_ctrl_c_ends(rig: Rig) -> None:
    terminal, repl, client = await a_repl(rig)
    stop = rig.pane._stop
    stop.quiet, stop.once_more = 0.1, 0.1

    async def behind(text: str) -> None:
        await client.say(init())
        terminal.type(text + "\n")
        await until(lambda: contents(client)[-1] == text, "Claude Code has it, behind its own turn")
        rig.told.clear()
        terminal.type("\x03")

    await behind("one")
    await until(lambda: client.interrupts == 1, "interrupted")
    await asyncio.sleep(0.3)
    check(client.interrupts == 1, "once only: a second could end the prompt's turn")
    await client.say(result(**ABORTED, origin=WOKEN), init())
    await until(lambda: rig.told, "the board hears of the prompt's turn")
    await asyncio.sleep(1.5 * stop.grace)
    check(client.interrupts == 1 and not client.closing and json.loads(rig.record())["source"] == claude_sdk_turns.KEPT_SOURCE,
          f"the prompt's turn goes on: {client.interrupts} {rig.record()!r}")
    await client.say(said("REPLY-one"), result(user_message_uuid=client.sent[-1]["uuid"]))
    await until(lambda: "REPLY-one" in terminal.seen() and rig.state() == "idle", "and is answered")
    check(rig.told == ["UserPromptSubmit", "Stop"] and banners(terminal) == 0, f"not said to be interrupted: {rig.told}")

    await behind("two")
    await until(lambda: client.interrupts == 2, "interrupted")
    terminal.type("\x03")
    await settle()
    await client.say(result(**ABORTED, origin=WOKEN), init())
    await until(lambda: client.interrupts == 3, "Ctrl-C again ends the prompt's turn too")
    await client.say(result(**ABORTED, user_message_uuid=client.sent[-1]["uuid"]))
    await until(lambda: rig.state() == "idle" and banners(terminal) == 1, "idle")

    before = claude_sdk_pane.INTERRUPT_SECONDS
    claude_sdk_pane.INTERRUPT_SECONDS = 0.2
    try:
        for takes_it, text in ((True, "three"), (False, "four")):  # no result comes, or the interrupt is not even taken
            client.answers_interrupts = takes_it
            await behind(text)
            await until(lambda: Client.latest is not client and Client.latest.sent, "a hung Claude Code is replaced")
            client = Client.latest
            check(contents(client) == [text], f"the new one is given the prompt: {contents(client)}")
            await answers(rig, terminal, client, text)
            await until(lambda: rig.state() == "idle", "idle")
        client.answers_interrupts = False
        await behind("five")
        await until(lambda: rig.pane._stop.running, "a stop")
        terminal.type("\x03")
        await until(lambda: client.closed and rig.state() == "idle", "closed")
        await asyncio.sleep(0.3)
        check(Client.latest is client, "a prompt that Ctrl-C again dropped is not given to a new one")
    finally:
        claude_sdk_pane.INTERRUPT_SECONDS = before
    await leaves(terminal, repl)


async def a_replaced_claude_code_is_given_all_that_waits(rig: Rig) -> None:
    terminal, repl, client = await a_repl(rig)
    stop = rig.pane._stop
    stop.quiet, stop.grace, stop.once_more = 0.1, 0.5, 0.2

    async def goes_on(*texts: str) -> Client:
        """The old Claude Code is closed; a new one is given `texts` in order, each marked as sent before the Ctrl-C."""
        await until(lambda: client.closed, "a Claude Code whose turn does not end is replaced")
        await until(lambda: Client.latest is not client and Client.latest.sent, "what waits goes to a new one")
        for number, text in enumerate(texts, 1):
            await until(lambda: len(Client.latest.sent) == number, f"{text!r} is sent")
            check(contents(Client.latest) == list(texts[:number]), f"in order: {contents(Client.latest)}")
            check(json.loads(rig.record())["source"] == claude_sdk_turns.KEPT_SOURCE,
                  f"a stop pause may end the turn of {text!r}: {rig.record()!r}")
            await answers(rig, terminal, Client.latest, text)
        await until(lambda: rig.state() == "idle", "idle")
        check(contents(Client.latest) == list(texts), f"each once: {contents(Client.latest)}")
        return Client.latest

    terminal.type("never ends\n")  # an answered turn: the interrupt is taken, and no result comes
    await until(lambda: contents(client)[-1] == "never ends", "sent")
    await client.say(init())
    terminal.type("one\n")
    await until(lambda: len(rig.pane._lines._lines) == 1, "a line waits")
    terminal.type("\x03")
    client = await goes_on("one")

    await client.say(init())  # Claude Code's own turn hangs, with a prompt behind it and more in the pane
    terminal.type("two\n")
    await until(lambda: contents(client)[-1] == "two", "Claude Code has it, behind its own turn")
    terminal.type("three\nfour\n")
    await until(lambda: len(rig.pane._lines._lines) == 2, "two lines wait")
    terminal.type("\x03")
    await goes_on("two", "three", "four")
    await leaves(terminal, repl)


async def a_turn_that_ended_before_ctrl_c_is_not_the_interrupted_one(rig: Rig) -> None:
    terminal, repl, client = await a_repl(rig)
    stop = rig.pane._stop
    stop.quiet, stop.grace, stop.once_more = 0.1, 20.0, 0.2
    await client.say(init())
    terminal.type("mine\n")
    await until(lambda: contents(client)[-1] == "mine", "Claude Code has it, behind its own turn")
    await client.say(result(origin=WOKEN), init())  # that turn ends, and the prompt's begins
    rig.told.clear()
    terminal.type("\x03")
    await until(lambda: client.interrupts == 1, "the prompt's turn is interrupted")
    await asyncio.sleep(0.1)
    check(rig.told == [] and "the turn before it" not in terminal.seen(), f"not taken for the earlier turn's end: {rig.told}")
    await until(lambda: client.interrupts == 2, "so it is still waited for, and interrupted again")
    await client.say(result(**ABORTED, user_message_uuid=client.sent[-1]["uuid"]))
    await until(lambda: rig.state() == "idle" and banners(terminal) == 1, "idle at its own result")
    await leaves(terminal, repl)


async def news_without_end_does_not_hold_the_prompt(rig: Rig) -> None:
    terminal, repl, client = await a_repl(rig)
    rig.pane._stop.limit = 0.5
    await client.say(init())
    terminal.type("\x03")
    await until(lambda: client.interrupts == 1, "interrupted")
    terminal.type("typed\n")
    ended = 0
    while len(client.sent) == 1 and ended < 200:
        if client.interrupts > ended:
            ended += 1
            await client.say(result(**ABORTED, origin=WOKEN), init())
        await asyncio.sleep(0.02)
    check(len(client.sent) == 2, f"after its limit the stop gives up and the line is sent: {ended} turns ended")
    check("Stop" not in rig.told and rig.state() == "busy", f"and idle was never told, as a turn runs: {rig.told}")
    await client.say(result(origin=WOKEN), init(), said("TYPED"), result(user_message_uuid=client.sent[-1]["uuid"]))
    await until(lambda: "TYPED" in terminal.seen() and rig.state() == "idle", "it is answered")
    await leaves(terminal, repl)


def test_the_rule_names_the_sdks_own_types() -> None:
    check(not any(claude_sdk_turns.starts_turn(build()) for build in STRAY.values()), "nothing else begins a turn")


def main() -> int:
    fake = types.ModuleType("claude_agent_sdk")
    fake.ClaudeAgentOptions = lambda **kwargs: types.SimpleNamespace(**kwargs)  # type: ignore[attr-defined]
    fake.ClaudeSDKClient = Client  # type: ignore[attr-defined]
    fake.HookMatcher = lambda **kwargs: types.SimpleNamespace(**kwargs)  # type: ignore[attr-defined]
    sys.modules["claude_agent_sdk"] = fake
    test_the_rule_names_the_sdks_own_types()
    for scenario in (
        strays_change_nothing, a_woken_turn_is_busy_until_its_result, a_woken_turn_ends_by_error,
        a_woken_turn_ends_when_the_reader_fails_or_stops, a_prompt_behind_a_woken_turn, a_prompt_taken_in_by_a_woken_turn,
        a_turn_that_begins_as_another_ends, an_interrupted_turns_late_result, costs_follow_the_order_of_results,
        usage_counts_every_model, usage_outlives_claude_code, clear_forgets_the_old_session,
        a_dead_claude_code_leaves_no_background_names, a_display_fault_does_not_end_the_reader,
        an_error_is_shown_before_the_board_hears_of_it,
        the_prompt_comes_back, a_line_that_ends_as_the_prompt_is_redrawn, ctrl_c_stops_a_background_turn,
        ctrl_c_takes_in_waiting_news, an_old_ctrl_c_leaves_later_turns_alone, ctrl_c_replaces_a_hung_claude_code,
        news_without_end_does_not_hold_the_prompt, an_interrupted_turn_is_over_at_its_result,
        lines_that_wait_outlive_ctrl_c, a_turn_that_ended_before_ctrl_c_is_not_the_interrupted_one,
        a_prompt_behind_the_turn_ctrl_c_ends, a_replaced_claude_code_is_given_all_that_waits,
        each_message_is_shown_when_it_is_complete, a_woken_turn_shows_each_message_as_its_own,
        only_what_the_role_writes_is_shown, a_refusal_is_said_once,
        a_failed_turn_with_no_reason_does_not_repeat_the_reply, what_was_written_is_there_once_however_the_turn_ends,
        a_message_that_did_not_reach_the_screen_is_printed_at_the_end, a_key_in_a_message_is_redacted,
    ):
        with_rig(scenario)
        print("ok", scenario.__name__)
    with_rig(usage_of_a_resumed_session, resume=SID, before=a_past_session)
    print("ok", usage_of_a_resumed_session.__name__)
    print(f"OK: {CHECKS} checks")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
