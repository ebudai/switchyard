#!/usr/bin/env python3
"""SYRD-1110: a `claude-sdk` pane with the real SDK, between turns.

The pinned claude-agent-sdk and its bundled Claude Code, in a private tmux pane, against a loopback stand-in for the
Messages API: no network and no account. The real pane hook writes the record the board reads, and the real
`directorctl` types the notices, as the listener has it do. `claude_sdk_turn_boundary_test` covers the same rules
without the package.

* a skill file that changes, as when another session of the account syncs them, sends a message of its own (what marked
  `main` busy on 2026-12-23), and starts no turn;
* a background command that is stopped sends three, and starts no turn either: the pane stays idle, a notice is delivered;
* so does everything a background sub-agent sends while it works;
* a background command that finishes wakes the role: busy, shown, idle again with the prompt on the last row;
* a prompt sent while such a turn runs gets its own reply;
* half a message typed when a background turn prints stays on the prompt's row: the board types nothing into it, and
  Enter sends it whole;
* what every turn cost is written beside the session records, an interrupted one's and a failed one's too: together they
  are the SDK's own running total (SYRD-1100);
* through the pane's proxy, the main conversation asks for its cache to be kept an hour, with the beta header that
  allows it, and a sub-agent does not (SYRD-1117).

`claude_sdk_real_stop_test` uses the same pane for Ctrl-C and the board's stop pause.

Needs the package where a host has it (docs/anthropic-api-credits.md), or `SWITCHYARD_CLAUDE_SDK_PYTHON`.
"""

from __future__ import annotations

import asyncio
import http.server
import json
import os
import re
import shlex
import signal
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Iterator
import fixture_processes  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT / "scripts"), str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

PYTHON = os.environ.get("SWITCHYARD_CLAUDE_SDK_PYTHON") or "/opt/switchyard/claude-sdk-venv/bin/python3"
TARGET = "pgu-main:0.0"
CHECKS = 0


def check(condition: object, detail: str) -> None:
    global CHECKS
    CHECKS += 1
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")


def pane_process(tasks: Path, heard: Path) -> int:
    """The pane itself, run by the package's interpreter, noting each message's subtype in `heard`. SIGUSR1 stops the background task named in `tasks`, as
    Claude Code's own task list does: no turn is running, so the model cannot."""
    import claude_agent_sdk
    import claude_sdk_pane

    receive = claude_agent_sdk.ClaudeSDKClient.receive_messages

    async def noting(client: Any) -> Any:
        async for message in receive(client):
            if getattr(message, "total_cost_usd", None) is not None:  # a result: the running total and how it ended
                with heard.with_suffix(".totals").open("a", encoding="utf-8") as notes:
                    notes.write(json.dumps([message.total_cost_usd, bool(message.is_error), message.terminal_reason]) + "\n")
            with heard.open("a", encoding="utf-8") as notes:
                notes.write(f"{getattr(message, 'subtype', None) or type(message).__name__}\n")
            yield message
    claude_agent_sdk.ClaudeSDKClient.receive_messages = noting  # type: ignore[method-assign]
    pane = claude_sdk_pane.ClaudeSdkPane(model="claude-opus-5-5", effort="", cwd=os.getcwd(), yolo=True, resume="",
                                         environ=dict(os.environ))

    async def run() -> int:
        def stop() -> None:
            running.add(asyncio.ensure_future(pane.backend._client.stop_task(tasks.read_text(encoding="utf-8"))))
        running: set[Any] = set()
        asyncio.get_running_loop().add_signal_handler(signal.SIGUSR1, stop)
        return await pane.run_repl()
    return asyncio.run(run())


class Api(http.server.ThreadingHTTPServer):
    """The Messages API, answering by what the last user message says."""

    daemon_threads = True

    def __init__(self, tasks: Path, files: Path) -> None:
        self.tasks, self.files, self.asked, self.calls = tasks, files, [], 0
        self.hold = threading.Event()  # set: a woken turn may answer
        self.hold.set()
        self.pause = 0.0  # seconds before a prompt is answered
        self.woken = 0  # calls made for a turn Claude Code began itself
        self.cached: list[tuple[bool, set[str], str]] = []  # per call: a sub-agent's, the cache times asked, the betas
        self.hanging, self.release = threading.Event(), threading.Event()  # a call held for the test to interrupt
        super().__init__(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def reply(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        self.calls += 1
        last = max((i for i, m in enumerate(messages) if m.get("role") == "assistant"), default=-1)
        said = json.dumps(messages[last + 1:])

        def text(words: str) -> list[dict[str, Any]]:
            return [{"type": "text", "text": words}]

        def use(name: str, **given: Any) -> list[dict[str, Any]]:
            return [{"type": "tool_use", "id": f"toolu_{self.calls}", "name": name, "input": given}]

        if "SUBAGENT-WORK" in json.dumps(messages[:1]) and "RUN-AGENT" not in json.dumps(messages):
            step = (len(messages) + 1) // 2
            wait = f"until [ -e {self.files / f'step-{step}'} ]; do sleep 0.05; done"
            return text("SUBTEXT") + use("Bash", command=wait, description="x") if step < 4 else text("SUBAGENT-DONE")
        asked = next((w for w in ("NOTICE-1", "NOTICE-2", "NOTICE-3", "QUESTION", "half a message") if w in said), "")
        asked = asked or "".join(re.findall(r"AFTER-[A-Z]+", said)[-1:])
        if asked:  # with it can come the news of a stopped command, which waited for a turn
            self.asked.append(said)
            time.sleep(self.pause)
            if "NOTICE" in asked:  # as a real reply does, it outlasts directorctl's look at the screen (250 ms),
                time.sleep(1.0)  # which then presses Enter again
            return text(f"REPLY-TO-{asked.replace(' ', '-')}")
        if "<task-notification>" in said and "PAID-THEN" not in said:  # with a prompt, the prompt is answered
            self.woken += 1
            self.hold.wait(60)
            return text("WOKEN")
        called = json.dumps(messages[last]) if last >= 0 else ""
        if "tool_result" in said and "PAID-THEN-HANG" in called:  # the second call of a turn: the first is paid for
            self.hanging.set()
            self.release.wait(60)
            return text("LATE")
        if "tool_result" in said and "PAID-THEN-FAIL" in called:
            return []  # refused
        if "tool_result" in said and "BEFORE-REFUSAL" in called:
            return []  # refused
        if "tool_result" in said and "FIRST-WORDS" in called and "TELL-" not in said:
            return text("LAST-WORDS")
        if "TELL-AS-YOU-GO" in said:  # text, then a tool that runs until the test says go
            gate = f"until [ -e {self.files / 'told'} ]; do sleep 0.05; done"
            return text("FIRST-WORDS") + use("Bash", command=gate, description="Wait for the test")
        if "TELL-THEN-FAIL" in said:
            return text("BEFORE-REFUSAL") + use("Bash", command="true", description="x")
        for marker in ("PAID-THEN-HANG", "PAID-THEN-FAIL"):
            if marker in said and "tool_result" not in said:
                return use("Bash", command=f"true {marker}", description="x")
        if "tool_result" in said:
            if "with ID: " in said:
                self.tasks.write_text(said.split("with ID: ")[1].split(".")[0], encoding="utf-8")
            return text("STARTED")
        for word, wait in (("RUN-FOREVER", "sleep 600"), ("RUN-UNTIL", f"until [ -e {self.files / 'go'} ]; do sleep 0.05; done")):
            if word in said:
                return use("Bash", command=wait, description="x", run_in_background=True)
        if until_file := re.search(r"RUN-TILL-(\w+)", said):
            wait = f"until [ -e {self.files / until_file[1]} ]; do sleep 0.05; done"
            return use("Bash", command=wait, description="x", run_in_background=True)
        if "RUN-AGENT" in said:
            return use("Task", description="d", prompt="SUBAGENT-WORK", subagent_type="general-purpose", run_in_background=True)
        return text("REPLY")


class Handler(http.server.BaseHTTPRequestHandler):
    server: Api

    def log_message(self, *_args: Any) -> None: ...

    def do_GET(self) -> None:
        self.send_response(404)
        self.send_header("content-length", "0")
        self.end_headers()
    do_HEAD = do_GET

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)) or b"{}")
        messages = body.get("messages") or []
        asked = json.dumps(messages)
        self.server.cached.append(("SUBAGENT-WORK" in json.dumps(messages[:1]) and "RUN-AGENT" not in asked,
                                   set(cache_times(body)), self.headers.get("anthropic-beta") or ""))
        blocks = self.server.reply(messages)
        if not blocks:
            refusal = json.dumps({"type": "error", "error": {"type": "invalid_request_error", "message": "refused"}}).encode()
            self.send_response(400)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(refusal)))
            self.end_headers()
            self.wfile.write(refusal)
            return
        try:
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.end_headers()
            self.event("message_start", message={
                "id": f"msg_{self.server.calls}", "type": "message", "role": "assistant", "model": "claude-opus-5-5", "content": [],
                "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 10, "output_tokens": 1}})
            for index, block in enumerate(blocks):
                tool = block["type"] == "tool_use"
                self.event("content_block_start", index=index, content_block={**block, **({"input": {}} if tool else {"text": ""})})
                self.event("content_block_delta", index=index, delta=(
                    {"type": "input_json_delta", "partial_json": json.dumps(block["input"])} if tool else
                    {"type": "text_delta", "text": block["text"]}))
                self.event("content_block_stop", index=index)
            self.event("message_delta", delta={"stop_reason": "tool_use" if blocks[-1]["type"] == "tool_use" else "end_turn",
                                               "stop_sequence": None}, usage={"output_tokens": 5})
            self.event("message_stop")
        except OSError:
            pass  # the pane went away

    def event(self, name: str, **data: Any) -> None:
        self.wfile.write(f"event: {name}\ndata: {json.dumps({'type': name, **data})}\n\n".encode())
        self.wfile.flush()


def cache_times(node: Any) -> Iterator[str]:
    """The time each `cache_control` in a request asks for; one that names none gets the API's 5 minutes."""
    if isinstance(node, dict):
        if isinstance(node.get("cache_control"), dict):
            yield node["cache_control"].get("ttl", "5m")
        node = list(node.values())
    for child in node if isinstance(node, list) else []:
        yield from cache_times(child)


def until(condition: Callable[[], object], what: Callable[[], str], wait: float = 60.0) -> None:
    deadline = time.monotonic() + wait
    while not (met := condition()) and time.monotonic() < deadline:
        assert not fixture_processes.stopping.is_set(), "stopped by a signal"  # SYRD-1270: a scenario's thread
        time.sleep(0.05)
    check(met, what())


def installed() -> bool:
    if not os.access(PYTHON, os.X_OK):
        print(f"cannot run: the claude-sdk package is not installed ({PYTHON})", file=sys.stderr)
        return False
    return True


@contextmanager
def real_pane(script: str = __file__) -> Iterator[SimpleNamespace]:
    """A pane at its first prompt, with the API it talks to and what its tests read and type. `script --pane` is the
    pane's process."""
    from draft_splice_test import Pane

    with tempfile.TemporaryDirectory(prefix="s1110r.", dir="/tmp") as raw:
        scratch = Path(raw)
        for name in ("home", "work", "state", "sessions", "files"):
            (scratch / name).mkdir()
        skill = scratch / "home" / ".claude" / "skills" / "one" / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("---\nname: one\ndescription: before\n---\nx\n", encoding="utf-8")
        tasks, files, heard = scratch / "task", scratch / "files", scratch / "heard"
        heard.touch()
        api = Api(tasks, files)
        env = {"PATH": f"{ROOT / 'scripts'}:/usr/bin:/bin", "HOME": str(scratch / "home"), "LANG": "C.UTF-8",
               "TERM": "screen-256color", "SHELL": "/bin/bash", "ANTHROPIC_API_KEY": "sk-ant-api03-FAKE",
               "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{api.server_address[1]}", "TICKET_BOARD_PANE_TARGET": TARGET,
               "TICKET_BOARD_PANE_STATE_DIR": str(scratch / "state"),
               "TICKET_BOARD_PANE_SESSION_DIR": str(scratch / "sessions"),
               **fixture_processes.mark()}  # SYRD-1270: what the pane starts is found when the run ends
        # exec: the pane's process is the pane itself, which SIGUSR1 is for, whatever shell tmux starts it with.
        command = "exec " + shlex.join(["env", "-i", "-C", str(scratch / "work"), *(f"{k}={v}" for k, v in env.items()),
                                        PYTHON, "-B", str(Path(script).resolve()), "--pane", str(tasks), str(heard)])

        def record() -> dict[str, Any]:
            found = [p for p in (scratch / "state").glob("*.json") if "activity" not in p.name]
            return json.loads(found[0].read_text(encoding="utf-8")) if found else {}

        with Pane(scratch, command=command, session="pgu-main", width=200) as pane:
            def last_row() -> str:
                return (pane.screen().rstrip("\n").splitlines() or [""])[-1]

            def settled(shown: str, row: str = ">", times: int = 1) -> None:
                """`shown` is on the screen `times` over, the record says idle, no turn is shown, and the prompt is the
                last row."""
                until(lambda: pane.screen().count(shown) >= times and record().get("state") == "idle"
                      and last_row().rstrip() == row and "\nworking " not in pane.screen(),
                      lambda: f"{shown!r}, idle, last row {row!r}: {record()} {pane.screen()!r}")

            def send(text: str) -> None:
                pane.tmux("send-keys", "-t", pane.pane, "-l", text)
                pane.tmux("send-keys", "-t", pane.pane, "Enter")

            def ask(text: str, shown: str, times: int = 1) -> None:
                send(text)
                settled(shown, times=times)

            settled("claude-sdk")
            yield SimpleNamespace(pane=pane, api=api, scratch=scratch, files=files, heard=heard, tasks=tasks, skill=skill,
                                  record=record, last_row=last_row, settled=settled, send=send, ask=ask)
            send("/quit")
            time.sleep(1)


def main() -> int:
    if not installed():
        return 1
    with real_pane() as rig:
        pane, api, scratch, files, heard, tasks, skill = (
            rig.pane, rig.api, rig.scratch, rig.files, rig.heard, rig.tasks, rig.skill)
        record, last_row, settled, send, ask = rig.record, rig.last_row, rig.settled, rig.send, rig.ask

        def notice(number: int) -> None:
            sent = pane.send(target=TARGET, notice=f"NOTICE-{number} is waiting")
            check(sent.returncode == 0, f"the notice is typed: {sent.returncode} {sent.stderr[-300:]}")
            settled(f"REPLY-TO-NOTICE-{number}")

        def stays_idle(before: dict[str, Any], what: str) -> None:
            time.sleep(1.5)  # long enough for the hook of a wrong turn
            check(record() == before, f"{what} leaves the idle record alone: {record()}, was {before}")

        ask("HELLO", "REPLY")
        before = record()
        skill.write_text("---\nname: one\ndescription: after\n---\nx\n", encoding="utf-8")
        until(lambda: "commands_changed" in heard.read_text(encoding="utf-8").split(),
              lambda: f"Claude Code says the skill changed: {heard.read_text(encoding='utf-8')}")
        stays_idle(before, "a changed skill file")
        ask("RUN-FOREVER", "STARTED")
        before, calls = record(), api.calls
        pid = int(pane.tmux("display-message", "-p", "-t", pane.pane, "#{pane_pid}").stdout)
        os.kill(pid, signal.SIGUSR1)
        output = tasks.read_text(encoding="utf-8")
        until(lambda: heard.read_text(encoding="utf-8").split()[-3:] == [
            "task_updated", "task_notification", "background_tasks_changed"],
              lambda: f"Claude Code says it stopped: {heard.read_text(encoding='utf-8')} {pane.screen()!r}")
        stays_idle(before, f"a stopped background command ({output})")
        check(api.calls == calls, "and no turn followed it")
        notice(1)

        started = pane.screen().count("STARTED")
        pane.tmux("send-keys", "-t", pane.pane, "-l", "RUN-AGENT")
        pane.tmux("send-keys", "-t", pane.pane, "Enter")
        settled("STARTED", times=started + 1)
        before = record()
        calls = api.calls
        (files / "step-1").touch()
        until(lambda: api.calls > calls, lambda: "the sub-agent goes on")
        stays_idle(before, "a background sub-agent's work")
        notice(2)
        (files / "step-2").touch()
        (files / "step-3").touch()
        settled("[background] WOKEN")

        pane.tmux("clear-history", "-t", pane.pane)
        ask("RUN-UNTIL", "STARTED")
        api.hold.clear()
        (files / "go").touch()
        until(lambda: record().get("state") == "busy", lambda: f"a finished background command wakes the role: {record()}")
        # A prompt sent while that turn runs.
        pane.tmux("send-keys", "-t", pane.pane, "-l", "QUESTION")
        pane.tmux("send-keys", "-t", pane.pane, "Enter")
        time.sleep(0.5)
        api.hold.set()
        settled("REPLY-TO-QUESTION")
        screen = pane.screen()
        check("[background] WOKEN" in screen and "[background] REPLY-TO-QUESTION" not in screen
              and screen.rindex("[background] WOKEN") < screen.rindex("REPLY-TO-QUESTION"),
              f"the woken turn is shown as such, and the prompt has its own reply: {screen!r}")

        # Half a message, typed when the next one prints.
        (files / "go").unlink()
        pane.tmux("send-keys", "-t", pane.pane, "-R")
        ask("RUN-UNTIL", "STARTED")
        pane.tmux("send-keys", "-t", pane.pane, "-l", "half a mes")
        until(lambda: last_row() == "> half a mes", lambda: f"typed: {pane.screen()!r}")
        (files / "go").touch()
        settled("[background] WOKEN", "> half a mes")
        refused = pane.send(target=TARGET, notice="NOTICE-3 is waiting")
        check(refused.returncode == 75 and last_row() == "> half a mes",
              f"the board sees somebody typing and types nothing: {refused.returncode} {pane.screen()!r}")
        pane.tmux("send-keys", "-t", pane.pane, "-l", "sage")
        pane.tmux("send-keys", "-t", pane.pane, "Enter")
        settled("REPLY-TO-half-a-message")
        check(sum("half a mes" in asked for asked in api.asked) == 1, f"it was sent once: {api.asked[-2:]}")
        notice(3)

        # Before the refusal below: after one, Claude Code tries again with fewer betas. A request with no
        # `cache_control` stores nothing: Claude Code's own for a session title.
        own = [(times, betas) for sub, times, betas in api.cached if times and not sub]
        others = [times for sub, times, _betas in api.cached if times and sub]
        check(own and all(times == {"1h"} and "extended-cache-ttl-" in betas for times, betas in own),
              f"the main conversation is kept an hour: {own}")
        check(others and all(times == {"5m"} for times in others), f"a sub-agent's is kept 5 minutes: {others}")

        # An interrupted turn and a failed one, each after a call that was paid for.
        def results() -> list[list[Any]]:
            return [json.loads(line) for line in heard.with_suffix(".totals").read_text(encoding="utf-8").splitlines()]

        def written() -> float:
            return sum(json.loads(line)["cost_usd"] for path in (scratch / "sessions" / "costs").glob("*.jsonl")
                       for line in path.read_text(encoding="utf-8").splitlines())

        send("PAID-THEN-HANG")
        until(api.hanging.is_set, lambda: f"the second call is held: {pane.screen()!r}")
        pane.tmux("send-keys", "-t", pane.pane, "C-c")
        until(lambda: results()[-1][1] and record().get("state") == "idle",
              lambda: f"interrupted: {results()[-3:]} {record()}")
        api.release.set()
        ended = len(results())
        send("AND-AFTER-THAT")
        until(lambda: len(results()) > ended and record().get("state") == "idle",
              lambda: f"answered: {results()[-3:]} {record()}")
        send("PAID-THEN-FAIL")
        until(lambda: results()[-1][1] and results()[-1][2] == "api_error", lambda: f"failed: {results()[-3:]}")
        time.sleep(1.0)
        total = results()[-1][0]
        check(abs(written() - total) < 1e-9, f"every turn's cost is written: {written()} of {total}: {results()[-5:]}")

        # SYRD-1133, in a cleared session: each message is on the screen when it is complete, above the turn's line.
        pane.tmux("send-keys", "-t", pane.pane, "-R")
        pane.tmux("clear-history", "-t", pane.pane)
        ask("/clear", "Session cleared")
        pane.tmux("send-keys", "-t", pane.pane, "-R")
        pane.tmux("clear-history", "-t", pane.pane)

        def rows_of(shown: str) -> list[int]:
            return [number for number, row in enumerate(pane.screen().split("\n")) if row == shown]

        send("TELL-AS-YOU-GO")
        until(lambda: rows_of("FIRST-WORDS") and "Bash: Wait for the test" in pane.screen(),
              lambda: f"the first words are shown while the tool runs: {pane.screen()!r}")
        screen = pane.screen().rstrip("\n").split("\n")
        check(record().get("state") == "busy" and "LAST-WORDS" not in pane.screen() and screen[-2].startswith("working ")
              and rows_of("FIRST-WORDS")[0] < len(screen) - 2 and screen[-1].rstrip() == ">",
              f"the turn still runs, its line directly above the prompt: {screen}")
        (files / "told").touch()
        settled("LAST-WORDS")
        screen = pane.screen()
        check(len(rows_of("FIRST-WORDS")) == 1 and len(rows_of("LAST-WORDS")) == 1
              and rows_of("FIRST-WORDS")[0] < rows_of("LAST-WORDS")[0], f"once each, in order: {screen!r}")

        (files / "told").unlink()
        pane.tmux("send-keys", "-t", pane.pane, "-R")
        pane.tmux("clear-history", "-t", pane.pane)
        send("TELL-AS-YOU-GO")
        until(lambda: rows_of("FIRST-WORDS") and "Bash: Wait for the test" in pane.screen(),
              lambda: f"shown again: {pane.screen()!r}")
        pane.tmux("send-keys", "-t", pane.pane, "C-c")
        settled("Interrupted · ready for next prompt")
        screen = pane.screen()
        check(len(rows_of("FIRST-WORDS")) == 1
              and screen.index("FIRST-WORDS\n") < screen.index("Interrupted · ready for next prompt"),
              f"an interrupted turn: its words stay, once, before the banner: {screen!r}")
        (files / "told").touch()

        send("TELL-THEN-FAIL")
        until(lambda: "claude-sdk error (api_error): " in pane.screen(), lambda: f"refused: {pane.screen()!r}")
        screen = pane.screen()
        check(len(rows_of("BEFORE-REFUSAL")) == 1 and screen.count("refused") == 1
              and screen.index("BEFORE-REFUSAL\n") < screen.index("claude-sdk error"),
              f"a turn that ends in an error: its words once, the error once: {screen!r}")
    print(f"OK: {CHECKS} checks")
    return 0


if __name__ == "__main__":
    raise SystemExit(pane_process(Path(sys.argv[2]), Path(sys.argv[3])) if sys.argv[1:2] == ["--pane"] else fixture_processes.owned_main(main))  # SYRD-1270: nothing it starts outlives it
