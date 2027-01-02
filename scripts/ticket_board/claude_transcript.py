"""What a Claude transcript says about tokens, read once (SYRD-1289).

Each round of a conversation is counted over its own time, and a round is counted again whenever its conversation has
grown. A role that keeps one conversation has dozens of rounds in it, and on syrd the Director's had grown to 224 MB: read
whole for each, that was 17 s of every slow listener round. So the entries of a transcript are kept, and only what was
added to it since is read, once for all of its rounds.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
from typing import Any, BinaryIO, Callable

SYNTHETIC_MODEL = "<synthetic>"  # Claude Code's own note in a transcript (an interrupt, an API error): no model call
#: How many conversations are kept. Only those that grow are read at all, and that is at most one for each pane.
KEPT_CONVERSATIONS = 16
#: How much before the place reading stopped at must still be as it was for the rest to count as added to it.
PROOF_BYTES = 65536
#: What is read of an answer's usage, here and in `model_cost`.
_USAGE_KEYS = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens",
               "output_tokens_details", "cache_creation", "speed")

#: (when, message id or "", model that answered, effort, usage)
Entry = tuple[float | None, str, str, str, dict[str, Any]]


@dataclass
class _File:
    stamp: tuple[int, int, int] = (0, 0, 0)  # inode, size and time of the last reading
    offset: int = 0  # after the last whole line read
    proof: bytes = b""  # what stands before `offset`
    dated: bool = False
    entries: list[Entry] = field(default_factory=list)
    unended: list[Entry] = field(default_factory=list)  # of a last line without its end, which is read again
    unended_dated: bool = False  # by that line alone, which may yet be cut back


_KEPT: OrderedDict[str, dict[str, _File]] = OrderedDict()


def transcript_files(path: Path) -> list[Path]:
    """A Claude session's transcript and those of its subagents, which Claude Code keeps in a directory named after it."""
    agents = path.with_suffix("") / "subagents"
    return [path, *sorted(agents.rglob("*.jsonl"))] if agents.is_dir() else [path]


def _entry(line: bytes, file: _File, parse_time: Callable[[Any], float | None]) -> Entry | None:
    if file.dated and b'"usage"' not in line:
        return None  # most lines are tool output; only a message with its usage counts
    try:
        record = json.loads(line.decode("utf-8", errors="replace"))
    except ValueError:
        return None
    if not isinstance(record, dict):
        return None
    at = parse_time(record.get("timestamp"))
    file.dated = file.dated or at is not None
    message = record.get("message")
    if not isinstance(message, dict):
        return None
    model = message["model"].strip() if isinstance(message.get("model"), str) else ""
    usage = message.get("usage")
    if not isinstance(usage, dict) or model == SYNTHETIC_MODEL:
        return None
    effort = record["effort"].strip() if isinstance(record.get("effort"), str) else ""
    return at, str(message.get("id") or "").strip(), model, effort, {key: usage[key] for key in _USAGE_KEYS if key in usage}


def _proof(handle: BinaryIO, offset: int) -> bytes:
    start = max(0, offset - PROOF_BYTES)
    handle.seek(start)
    return handle.read(offset - start)


def _read(path: Path, file: _File | None, parse_time: Callable[[Any], float | None]) -> _File:
    with path.open("rb") as handle:
        stat = os.fstat(handle.fileno())
        stamp = (stat.st_ino, stat.st_size, stat.st_mtime_ns)
        if file is not None and file.stamp == stamp:
            return file
        if file is None or file.stamp[0] != stat.st_ino or _proof(handle, file.offset) != file.proof:
            file = _File()  # new, or not simply longer (a shorter one has less to show for its proof): all of it is read
        file.unended, file.unended_dated = [], False
        handle.seek(file.offset)
        for line in handle:
            dated = file.dated
            entry = _entry(line, file, parse_time)
            if line.endswith(b"\n"):
                file.offset += len(line)
                if entry is not None:
                    file.entries.append(entry)
                continue
            file.dated, file.unended_dated = dated, file.dated
            if entry is not None:
                file.unended.append(entry)
        file.proof, file.stamp = _proof(handle, file.offset), stamp
    return file


def read_entries(path: Path, parse_time: Callable[[Any], float | None]) -> tuple[list[tuple[Entry, bool]], bool] | None:
    """Every answer with its usage in a conversation, in the order written, and whether a subagent gave it; and whether any
    line is dated. None when the transcript cannot be read."""
    known = _KEPT.pop(str(path), {})
    files: dict[str, _File] = {}
    for source in transcript_files(path):
        try:
            files[str(source)] = _read(source, known.pop(str(source), None), parse_time)
        except OSError:
            if source == path:
                return None
    _KEPT[str(path)] = files
    while len(_KEPT) > KEPT_CONVERSATIONS:
        _KEPT.popitem(last=False)
    return ([(entry, name != str(path)) for name, file in files.items() for entry in (*file.entries, *file.unended)],
            any(file.dated or file.unended_dated for file in files.values()))
