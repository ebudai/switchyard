"""What a `claude-sdk` pane prints: readable text, the line saying a turn runs, and the usage line (SYRD-1111).

The board reads this pane's screen (`pane_composer`, `pane_activity_gate`), so what is printed keeps three rules:

* no row holds the rule character: two long ones around the cursor read as Claude Code's ruled input box;
* a row that begins with a prompt glyph is never the row directly above the prompt: it would read as a draft's first
  line (`claude_sdk_input` sees to that, with `prompted`);
* while no turn runs, nothing here changes by itself: a moving screen reads as a busy pane.
"""

from __future__ import annotations

import os
import re
import stat
import time
import unicodedata
from typing import Any, Callable, Mapping

try:
    from . import pane_composer
except ImportError:  # imported without its package
    import pane_composer  # type: ignore[no-redef]

#: After this long without a message from the turn, its time is shown in whole minutes, so the screen holds still for
#: the stall watchdog (`stall_episode.busy_still`, 600 s by default) as it did before there was a timer.
QUIET_SECONDS = 300.0

_BOLD_ON, _BOLD_OFF = "\x01", "\x02"
_CONTROL = re.compile(r"\x9b[0-?]*[ -/]*[@-~]|\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)?|.)?|[\x00-\x08\x0b-\x1f\x7f-\x9f]")
_FENCE = re.compile(r"^\s*(```+|~~~+)")
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(.*?)(?:\s+#+)?\s*$")
_RULE = re.compile(r"^\s{0,3}([-*_])(?:\s*\1){2,}\s*$")
_QUOTE = re.compile(r"^\s{0,3}>\s?(.*)$")
_ITEM = re.compile(r"^(\s*)([-*+]|\d{1,3}[.)])(\s+)(.*)$")
_DIVIDER = re.compile(r"^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$")
_CODE_SPAN = re.compile(r"(`+[^`]*`+)")
_BOLD = re.compile(r"(?<![\w*])\*\*(?=[^\s*])(.+?)(?<=[^\s*])\*\*(?![\w*])")
_LINK = re.compile(r"\[([^\]\n]+)\]\((\S+?)\)")
#: What `directorctl` types for a notice too long to type: the staged file, and the start of its first line.
_POINTER = re.compile(r"^please read (\S*/directorctl_payload\.[A-Za-z0-9]+\.txt) \((.*)\)$", re.DOTALL)


def clean(text: str) -> str:
    """Text that cannot move the cursor or draw a rule: no control or escape sequences, tabs as spaces."""
    text = str(text or "").replace("\r\n", "\n").replace("\t", "    ")
    return _CONTROL.sub("", text).replace(pane_composer.RULE_CHAR, "-")


def width_of(ch: str) -> int:
    if ch in (_BOLD_ON, _BOLD_OFF) or unicodedata.combining(ch) or unicodedata.category(ch) == "Cf":
        return 0
    return 2 if unicodedata.east_asian_width(ch) in "WF" else 1


def columns(text: str) -> int:
    return sum(width_of(ch) for ch in text)


def prompted(row: str) -> bool:
    """Whether the board would read this row as a prompt's."""
    return row.lstrip()[:1] in pane_composer.PROMPT_GLYPHS


def cut(text: str, width: int) -> str:
    """One row of at most `width` columns, its end marked when something was left off."""
    text = " ".join(text.split())
    if width <= 0 or columns(text) <= width:
        return text
    kept, used = "", 0
    for ch in text:
        if used + width_of(ch) > max(0, width - 3):
            break
        kept, used = kept + ch, used + width_of(ch)
    return kept.rstrip() + "..."[:width]


def wrap(text: str, width: int, first: str = "", indent: str = "") -> list[str]:
    """`text` as rows of at most `width` columns, broken at spaces; a word wider than a row is split.

    `first` goes before the first row and `indent` before the others. A width of 0 or less does not wrap.
    """
    if width <= 0:
        return [first + text]
    rows: list[str] = []
    row, used, empty = first, columns(first), True
    for gap, word in re.findall(r"( *)([^ ]*)", text):
        if not word:
            continue
        space = gap if not empty or not rows else ""  # a continuation row starts with its word
        if not empty and used + len(space) + columns(word) > width:
            rows.append(row)
            row, used, empty, space = indent, columns(indent), True, ""
        while columns(word) + used + len(space) > width:
            room, head = max(1, width - used - len(space)), ""
            for ch in word:
                if columns(head + ch) > room:
                    break
                head += ch
            head = head or word[0]
            rows.append(row + space + head)
            row, used, empty, space, word = indent, columns(indent), True, "", word[len(head):]
        if word:
            row, used, empty = row + space + word, used + len(space) + columns(word), False
    if not empty or not rows:
        rows.append(row)
    return rows


def _inline(text: str) -> str:
    """Bold marked for the terminal and links spelled out, outside `code`, which stays as written."""
    parts = _CODE_SPAN.split(text)
    for index in range(0, len(parts), 2):
        linked = _LINK.sub(lambda m: m[1] if m[1] == m[2] else f"{m[1]} ({m[2]})", parts[index])
        parts[index] = _BOLD.sub(lambda m: f"{_BOLD_ON}{m[1]}{_BOLD_OFF}", linked)
    return "".join(parts)


def _cells(line: str) -> list[str]:
    line = line.strip()
    line = line[1:] if line.startswith("|") else line
    line = line[:-1] if line.endswith("|") and not line.endswith("\\|") else line
    cells, cell, code, previous = [], "", False, ""
    for ch in line:
        if ch == "`":
            code = not code
        if ch == "|" and not code and previous != "\\":
            cells.append(cell)
            cell = ""
        else:
            cell = cell[:-1] + ch if ch == "|" and previous == "\\" else cell + ch
        previous = ch
    return [_inline(value.strip()) for value in [*cells, cell]]


def _table(rows: list[list[str]], width: int) -> list[str]:
    """Columns side by side when they fit, the widest narrowed first; else each row as `header: value` lines."""
    count = len(rows[0])
    rows = [(row + [""] * count)[:count] for row in rows]
    wide = [max(columns(row[i]) for row in rows) or 1 for i in range(count)]
    room = width - 3 * (count - 1) if width > 0 else sum(wide)
    narrowest = [min(value, 8) for value in wide]
    while sum(wide) > room and any(value > low for value, low in zip(wide, narrowest)):
        widest = max((i for i in range(count) if wide[i] > narrowest[i]), key=lambda i: wide[i])
        wide[widest] -= 1
    if sum(wide) > room:
        out: list[str] = []
        for row in rows[1:] or rows:
            out += [""] if out else []
            for head, value in zip(rows[0], row):
                out += wrap(f"{head}: {value}", width, indent="  ")
        return out
    out = []
    for number, row in enumerate(rows):
        cells = [wrap(value, wide[i]) for i, value in enumerate(row)]
        for line in range(max(len(cell) for cell in cells)):
            padded = [(cell[line] if line < len(cell) else "") for cell in cells]
            out.append(" | ".join(v + " " * max(0, wide[i] - columns(v)) for i, v in enumerate(padded)).rstrip())
        if number == 0 and len(rows) > 1:
            out.append("-+-".join("-" * value for value in wide))
    return out


def _styled(rows: list[str], style: bool) -> list[str]:
    """Bold marks as terminal attributes, each row closed and reopened, or dropped."""
    out, bold = [], False
    for row in rows:
        if not style:
            out.append(row.replace(_BOLD_ON, "").replace(_BOLD_OFF, ""))
            continue
        opened = "\x1b[1m" if bold else ""
        for ch in row:
            bold = True if ch == _BOLD_ON else False if ch == _BOLD_OFF else bold
        out.append(opened + row.replace(_BOLD_ON, "\x1b[1m").replace(_BOLD_OFF, "\x1b[22m") + ("\x1b[22m" if bold else ""))
    return out


def render(markdown: str, width: int, style: bool = False) -> list[str]:
    """A role's Markdown as rows to read, at most `width` columns each (0: unwrapped). The transcript is not touched."""
    lines = clean(markdown).split("\n")
    rows: list[str] = []
    fence = ""
    index = 0
    while index < len(lines):
        line = lines[index]
        index += 1
        opened = _FENCE.match(line)
        if fence:
            if opened and opened[1].startswith(fence):
                fence = ""
            else:  # code keeps its own spaces: split only where the pane ends
                room = max(1, width - 4) if width > 0 else 0
                while room and columns(line) > room:
                    head = ""
                    for ch in line:
                        if columns(head + ch) > room:
                            break
                        head += ch
                    head = head or line[0]
                    rows.append("    " + head)
                    line = line[len(head):]
                rows.append(("    " + line).rstrip())
            continue
        if opened:
            fence = opened[1][:3]
            continue
        if line.lstrip().startswith("|") and index < len(lines) and "-" in lines[index] and _DIVIDER.match(lines[index]):
            table = [_cells(line)]
            index += 1
            while index < len(lines) and lines[index].lstrip().startswith("|"):
                table.append(_cells(lines[index]))
                index += 1
            rows += _table(table, width)
            continue
        if found := _HEADING.match(line):
            rows += [""] if rows and rows[-1] else []
            rows += wrap(f"{_BOLD_ON}{_inline(found[1])}{_BOLD_OFF}", width)
        elif _RULE.match(line):
            rows.append("-" * (min(width, 30) if width > 0 else 30))
        elif found := _QUOTE.match(line):
            rows += wrap(_inline(found[1]), width, "| ", "| ")
        elif found := _ITEM.match(line):
            depth, mark = found[1], "•" if found[2] in "-*+" else found[2]
            rows += wrap(_inline(found[4]), width, f"{depth}{mark} ", " " * (columns(depth) + columns(mark) + 1))
        else:
            depth = line[: len(line) - len(line.lstrip(" "))]
            rows += wrap(_inline(line.strip()), width, depth, depth) if line.strip() else [""]
    while rows and not rows[-1]:
        rows.pop()
    return _styled(rows, style)


def notice_line(sent: str) -> str:
    """A submitted line as a reader wants it: for a staged notice, its ticket line in place of the temporary file.

    The whole first line is read from the file while it is there; else the part typed with its path is shown.
    """
    found = _POINTER.match(sent.strip())
    if not found:
        return sent
    try:
        fd = os.open(found[1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            if stat.S_ISREG(os.fstat(fd).st_mode):
                first = os.read(fd, 4096).decode("utf-8", "replace").split("\n", 1)[0].strip()
                if first:
                    return first
        finally:
            os.close(fd)
    except OSError:
        pass
    return found[2]


def describe_tool(name: str, given: Mapping[str, Any]) -> str:
    """The tool and its short description, never its output."""
    short = ""
    for key in ("description", "file_path", "notebook_path", "pattern", "query", "url", "skill", "command"):
        value = given.get(key)
        if isinstance(value, str) and value.strip():
            short = value.strip().split("\n", 1)[0]
            if key.endswith("_path"):
                short = os.path.basename(short) or short
            break
    return f"{name}: {short}" if short else name


def _elapsed(seconds: float, quiet: bool) -> str:
    total = max(0, int(seconds))
    hours, minutes = total // 3600, total // 60 % 60
    if quiet or hours:
        return f"{hours}h {minutes:02d}m" if hours else f"{minutes}m"
    return f"{minutes}m {total % 60:02d}s" if minutes else f"{total}s"


class Activity:
    """What the pane is doing, told by the SDK's messages: the running turn and its tools, and background work."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self.started: float | None = None
        self.last_sign = 0.0
        self.tools: dict[str, str] = {}
        self.background: list[str] = []

    def begin(self) -> None:
        if self.started is None:
            self.started = self.last_sign = self.clock()
            self.tools.clear()

    def end(self) -> None:
        self.started = None
        self.tools.clear()

    def note(self, message: Any) -> None:
        """One message from the connection, whatever it is."""
        kind = type(message).__name__
        if getattr(message, "subtype", "") == "background_tasks_changed":
            tasks = (getattr(message, "data", None) or {}).get("tasks")
            if isinstance(tasks, list):  # the whole set of what still runs
                self.background = [
                    str(task.get("description") or task.get("task_type") or "task")
                    for task in tasks if isinstance(task, Mapping)
                ]
        if self.started is None:
            return
        self.last_sign = self.clock()
        content = getattr(message, "content", None)
        if not isinstance(content, list) or getattr(message, "parent_tool_use_id", None) is not None:
            return
        for block in content:
            if kind == "AssistantMessage" and isinstance(getattr(block, "input", None), Mapping):
                self.tools[str(getattr(block, "id", ""))] = describe_tool(str(getattr(block, "name", "tool")), block.input)
            elif (done := getattr(block, "tool_use_id", None)) is not None:
                self.tools.pop(str(done), None)

    def lines(self, width: int, redact: Callable[[str], str] = str) -> list[str]:
        """The rows above the prompt, each at most `width` columns: the running turn, then background work."""
        rows = []
        if self.started is not None:
            now = self.clock()
            text = f"working {_elapsed(now - self.started, now - self.last_sign >= QUIET_SECONDS)}"
            if self.tools:
                running = list(self.tools.values())
                text += f" · {running[-1]}" + (f" (+{len(running) - 1} more)" if len(running) > 1 else "")
            rows.append(cut(clean(redact(text)), width))
        if self.background:
            rows.append(cut(clean(redact("still running in the background: " + "; ".join(self.background))), width))
        return rows
