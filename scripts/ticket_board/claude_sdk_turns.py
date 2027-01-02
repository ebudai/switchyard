"""Which Claude Agent SDK messages begin a turn, and whose turn a result ends (SYRD-1110).

Measured on claude-agent-sdk 0.2.204 (Claude Code 2.1.357), in one connection:

* every turn opens with a `system`/`init` message, also one Claude Code starts itself (a background command that
  finished), and ends with one result;
* between turns come messages that belong to none: `task_updated`, `task_notification` and `background_tasks_changed`
  when a background command ends. A command that finished is then given a turn; one that was stopped is not;
* a prompt sent while such a turn runs waits for the next turn, or is taken in by the running one. Either result
  lists the prompt's uuid.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Callable

#: The pane hook's source for the start of a turn Claude Code began itself. The board tells it by this from a turn a
#: person or the board typed: a stop pause ends the first whenever it began (work_pause, SYRD-1116).
SELF_STARTED_SOURCE = "claude-sdk.background.UserPromptSubmit"
#: The same for the turn of a prompt that waited behind an interrupted one: it was sent before the interrupt, so a stop
#: pause ends its turn too (SYRD-1139).
KEPT_SOURCE = "claude-sdk.kept.UserPromptSubmit"
#: The pane hook's source between two turns, while a prompt still waits in the pane: busy, though nothing runs for a
#: moment and the screen is still, with an interrupted turn's line and an empty prompt on it (SYRD-1318).
WAITING_SOURCE = "claude-sdk.Waiting"


def starts_turn(message: Any) -> bool:
    """The SDK's own rule (`_internal/query.py`, `starts_main_turn`): `init` opens a turn, and output of the main
    conversation shows one under way. A sub-agent's output (`parent_tool_use_id`) does not."""
    kind = type(message).__name__
    if kind == "SystemMessage":
        return getattr(message, "subtype", "") == "init"
    return kind in {"AssistantMessage", "StreamEvent"} and getattr(message, "parent_tool_use_id", None) is None


def is_result(message: Any) -> bool:
    return type(message).__name__ == "ResultMessage"


def was_aborted(result: Any) -> bool:
    """The turn was interrupted: `aborted_streaming` or `aborted_tools`."""
    return str(getattr(result, "terminal_reason", None) or "").startswith("aborted")


@dataclass
class Prompt:
    """A prompt sent to Claude Code, and its turn's outcome once the reader has seen it."""

    text: str
    outcome: asyncio.Future[Any]
    uuid: str = field(default_factory=lambda: str(uuid.uuid4()))
    written: asyncio.Event = field(default_factory=asyncio.Event)  # Claude Code has it: an interrupt cannot overtake it
    turn_ended: asyncio.Event = field(default_factory=asyncio.Event)  # any turn's end, while this prompt is not answered

    async def messages(self) -> AsyncIterator[dict[str, Any]]:
        """What `ClaudeSDKClient.query` sends: only a prompt sent this way can carry a uuid."""
        yield {"type": "user", "message": {"role": "user", "content": self.text}, "parent_tool_use_id": None,
               "uuid": self.uuid}

    def answered_by(self, result: Any) -> bool:
        """Whether this result ends a turn that took this prompt in.

        A result that names prompts is exact. One that names none is judged by what started its turn: nothing, or a
        human, for a prompt; `task-notification` and the like for a turn Claude Code started itself.
        """
        named = {getattr(result, "user_message_uuid", None), *(getattr(result, "user_message_uuids", None) or ())}
        named.discard(None)
        if named:
            return self.uuid in named
        origin = getattr(result, "origin", None)
        return not isinstance(origin, dict) or origin.get("kind") in (None, "human")

    def settle(self, outcome: Any) -> None:
        """Hand over the turn's result, or the exception that ended it."""
        if not self.outcome.done():  # else interrupted while the reader worked
            self.outcome.set_result(outcome)
        self.turn_ended.set()


@dataclass
class OpenTurn:
    """A turn that has begun and not ended. `announced`: the pane was told it runs without a prompt."""

    texts: list[str] = field(default_factory=list)  # what the role wrote in it
    unshown: list[str] = field(default_factory=list)  # of those, what is not on the screen
    announced: bool = False
    shown: bool = False  # one of its messages is on the screen

    def hear(self, message: Any, show: Callable[[str, bool, bool], bool]) -> None:
        """Take in what the role wrote in this message, and put it on the screen at once (SYRD-1133).

        The role's own is an assistant message of the main conversation: not a sub-agent's, and not text given to the
        role. The one Claude Code writes for a failed request (`error`) waits for the result, whose line says the same.
        `show` takes the text, whether the turn is Claude Code's own and whether it wrote before; False: not shown.
        """
        if type(message).__name__ != "AssistantMessage" or getattr(message, "parent_tool_use_id", None) is not None:
            return
        for block in getattr(message, "content", None) or ():
            text = getattr(block, "text", None)
            if not isinstance(text, str) or not text:
                continue
            self.texts.append(text)
            if not text.strip():
                continue
            if not getattr(message, "error", None) and show(text, self.announced, self.shown):
                self.shown = True
            else:
                self.unshown.append(text)
