"""What each role's agy has used of the account's current quota period, for `switchyard status` (SYRD-1067).

agy keeps one database per conversation under `~/.gemini/antigravity-cli/conversations/`, and nothing has
to be asked of it or added up by hand. Read here, read-only (measured on agy 1.6.1):

* `trajectory_metadata_blob.data`, field 1.1: the directory the conversation was opened in, as a `file://`
  URI. That is the role's worktree, so it says whose the conversation is. Roles that share a worktree are
  reported together, and a directory that is no role's is reported as such, so nothing is left out.
* `gen_metadata.data`, one row per model call, message 1 field 4: field 2 is new input, 3 output and
  5 cached input. A field that is zero is not written.
* The row's field 2 lists the steps the call produced, and `steps.metadata` field 1.1 is when a step began.
  A row that lists none takes the time of the call before it.
* The row's message 1 field 19 names the model (`gemini-4-neon`). agy draws Gemini's models and the Claude
  and GPT ones from separate weekly quotas, each with its own reset, so they are counted apart.

Each period is that quota's weekly one, as `agy usage` reports its reset, and the last seven days when it
does not answer. The files are the owner's, so only the owner reads them; anyone else is told to ask as the owner.
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Sequence
from urllib.parse import unquote, urlsplit

from scripts import agy_compaction

WEEK_SECONDS = 7 * 86400
USAGE_TIMEOUT_SECONDS = 20.0
#: Each quota: its key here, what it is called, and the weekly bucket `agy usage` reports it under.
QUOTAS = (("gemini", "Gemini", "gemini-weekly"), ("claude_gpt", "Claude and GPT", "3p-weekly"))
OTHER = "(other directories)"
_COUNTERS = {2: "new_input_tokens", 3: "output_tokens", 5: "cached_input_tokens"}


def _varint(data: bytes, at: int) -> tuple[int, int]:
    value = shift = 0
    while True:
        byte = data[at]
        at += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, at
        shift += 7


def _fields(data: bytes) -> Iterator[tuple[int, Any]]:
    """A protobuf message's (field, value) pairs: an int for a varint, bytes for a length-delimited field."""
    at = 0
    while at < len(data):
        key, at = _varint(data, at)
        number, wire = key >> 3, key & 7
        if wire == 0:
            value, at = _varint(data, at)
        elif wire in (1, 2, 5):
            size = 8 if wire == 1 else 4
            if wire == 2:
                size, at = _varint(data, at)
            value = data[at:at + size]
            if len(value) != size:
                raise ValueError("truncated protobuf field")
            at += size
        else:
            raise ValueError(f"unknown protobuf wire type {wire}")
        yield number, value


def _sub(data: bytes, *path: int) -> bytes | None:
    """The message at `path` of nested length-delimited fields, or None."""
    for wanted in path:
        data = next((value for number, value in _fields(data) if number == wanted and isinstance(value, bytes)), None)
        if data is None:
            return None
    return data


def _step_time(db: sqlite3.Connection, packed: bytes) -> float | None:
    """When the first of a call's steps began."""
    if not packed:
        return None
    step, _end = _varint(packed, 0)
    row = db.execute("SELECT metadata FROM steps WHERE idx = ?", (step,)).fetchone()
    began = _sub(row[0], 1) if row and row[0] else None
    seconds = dict(_fields(began)).get(1) if began else None
    return float(seconds) if isinstance(seconds, int) else None


def _open(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=1.0)


def _opened_in(db: sqlite3.Connection) -> str:
    """The directory the conversation was opened in, or ""."""
    row = db.execute("SELECT data FROM trajectory_metadata_blob").fetchone()
    uri = _sub(row[0], 1, 1) if row else None
    return unquote(urlsplit(uri.decode("utf-8", errors="replace")).path) if uri else ""


def quota_of(model: str) -> str:
    """Which of agy's quotas a call on `model` is drawn from."""
    from scripts.ticket_board.provider_fallback import model_family

    return "claude_gpt" if model_family("agy", model) in ("claude", "openai") else "gemini"


def read_conversation(path: Path, *, since: Mapping[str, float]) -> tuple[str, dict[str, dict[str, int]]]:
    """(the directory it was opened in, each quota's calls and tokens since that quota's `since`) for one database."""
    db = _open(path)
    try:
        directory = _opened_in(db)
        totals: dict[str, dict[str, int]] = {}
        began: float | None = None
        model = ""
        waiting: list[tuple[str, dict[int, int]]] = []  # calls before the first one whose time is known

        def count(quota: str, usage: dict[int, int], at: float) -> None:
            if at < since[quota]:
                return
            total = totals.setdefault(quota, dict.fromkeys(("calls", *_COUNTERS.values()), 0))
            total["calls"] += 1
            for number, name in _COUNTERS.items():
                total[name] += usage.get(number, 0)

        for (data,) in db.execute("SELECT data FROM gen_metadata ORDER BY idx"):
            steps = b""
            usage: dict[int, int] | None = None
            for number, value in _fields(data or b""):
                if number == 2 and isinstance(value, bytes):
                    steps = value
                elif number == 1 and isinstance(value, bytes):
                    named = _sub(value, 19)
                    model = named.decode("utf-8", errors="replace") if named else model
                    counted = _sub(value, 4)
                    if counted is not None:
                        usage = {key: item for key, item in _fields(counted) if isinstance(item, int)}
            began = _step_time(db, steps) or began
            if usage is None:
                continue
            if began is None:
                waiting.append((quota_of(model), usage))
                continue
            for quota, earlier in waiting:
                count(quota, earlier, began)
            waiting = []
            count(quota_of(model), usage, began)
        for quota, usage in waiting:  # no call of this conversation has a time: the file's own is the best there is
            count(quota, usage, path.stat().st_mtime)
        return directory, totals
    finally:
        db.close()


def _changed_since(path: Path, since: float) -> bool:
    for candidate in (path, path.with_name(path.name + "-wal")):
        try:
            if candidate.stat().st_mtime >= since:
                return True
        except OSError:
            continue
    return False


def conversations(home: Path, *, since: float) -> list[Path]:
    store = home / ".gemini" / "antigravity-cli" / "conversations"
    try:
        return sorted(path for path in store.glob("*.db") if _changed_since(path, since))
    except OSError:
        return []


def weekly_period_starts(home: Path, *, runner: Callable[..., Any] = subprocess.run) -> dict[str, float]:
    """When each quota's current weekly period began, from the reset `agy usage` reports; only those it does."""
    import json

    from scripts import launch_environment

    starts: dict[str, float] = {}
    # Not the calling pane's identity: agy run under it could report this conversation as that pane's.
    try:
        done = runner(["agy", "usage", "--output-format", "json"], cwd=str(home),
                      env=launch_environment.launch_environment(), stdin=subprocess.DEVNULL,
                      stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=USAGE_TIMEOUT_SECONDS)
        if done.returncode != 0:
            return starts
        groups = json.loads(done.stdout)["command"]["data"]["groups"]
        resets = {bucket.get("id"): bucket.get("reset_time") for group in groups for bucket in group.get("buckets") or []}
        for quota, _name, weekly in QUOTAS:
            if resets.get(weekly):
                reset = datetime.fromisoformat(str(resets[weekly]).replace("Z", "+00:00"))
                starts[quota] = reset.timestamp() - WEEK_SECONDS
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError):
        return starts
    return starts


def _role_of(directory: str, worktrees: dict[str, list[str]]) -> str:
    """The role or roles whose worktree `directory` is, or is inside; the deepest such worktree."""
    held = [tree for tree in worktrees if directory == tree or directory.startswith(tree + os.sep)]
    return "+".join(worktrees[max(held, key=len)]) if held else OTHER


def _worktrees(config: Any) -> dict[str, list[str]]:
    worktrees: dict[str, list[str]] = {}
    for role in config.roles:
        worktrees.setdefault(os.path.realpath(os.path.expanduser(role.workdir)), []).append(role.role)
    return worktrees


def _any_in_worktrees(paths: Sequence[Path], worktrees: dict[str, list[str]]) -> bool:
    """Whether any of these conversations was opened in one of the worktrees; reads no more than that."""
    for path in paths:
        try:
            db = _open(path)
            try:
                directory = _opened_in(db)
            finally:
                db.close()
        except (OSError, sqlite3.Error, ValueError, IndexError):
            continue
        if directory and _role_of(os.path.realpath(directory), worktrees) != OTHER:
            return True
    return False


def report(config: Any, *, home: Path, since: Mapping[str, float]) -> tuple[dict[str, dict[str, dict[str, int]]], int]:
    """(each quota's use per role since its `since`, the unreadable conversations) from the conversations in `home`."""
    worktrees = _worktrees(config)
    quotas: dict[str, dict[str, dict[str, int]]] = {}
    unreadable = 0
    for path in conversations(home, since=min(since.values())):
        try:
            directory, used = read_conversation(path, since=since)
        except (OSError, sqlite3.Error, ValueError, IndexError):
            unreadable += 1
            continue
        role = _role_of(os.path.realpath(directory) if directory else "", worktrees)
        for quota, counted in used.items():
            held = quotas.setdefault(quota, {}).setdefault(role, dict.fromkeys(counted, 0))
            for name, value in counted.items():
                held[name] += value
    return quotas, unreadable


def _can_reach_agy(config: Any, workflow_reader: Callable[[Any], Any]) -> bool:
    """Whether any role runs agy, or falls back to it."""
    from scripts import team_launcher as launcher

    runtimes = {role.role: launcher._role_cli_name(role) for role in config.roles}
    if "agy" in runtimes.values():
        return True
    document = workflow_reader(config)
    return any(agy_compaction.can_run_agy(document, name, runtime) for name, runtime in runtimes.items())


def status(configs: Sequence[Any], *, runner: Callable[..., Any] = subprocess.run, now: float | None = None,
           workflow_reader: Callable[[Any], Any] = agy_compaction.declared_workflow) -> dict[str, dict[str, Any]]:
    """Per project with agy use in a current period, or whose agy use this account cannot read."""
    from scripts import team_launcher as launcher

    now = time.time() if now is None else now
    found: dict[str, dict[str, Any]] = {}
    periods: dict[str, tuple[float, str]] = {}
    for config in configs:
        owner = config.run_as_user or launcher.current_user_name()
        if owner != launcher.current_user_name():
            if _can_reach_agy(config, workflow_reader):
                found[config.project] = {"owner": owner}
            continue
        home = Path.home()
        recent = conversations(home, since=now - WEEK_SECONDS)
        # The conversations are the account's: with no role on agy and none of them opened in this project's
        # worktrees -- where a fallback's would be -- there is nothing to report and `agy` is not asked anything.
        on_agy = any(launcher._role_cli_name(role) == "agy" for role in config.roles)
        if not recent or not (on_agy or _any_in_worktrees(recent, _worktrees(config))):
            continue
        if not periods:
            starts = weekly_period_starts(home, runner=runner)
            periods = {quota: (starts[quota], weekly) if quota in starts else (now - WEEK_SECONDS, "last-7-days")
                       for quota, _name, weekly in QUOTAS}
        quotas, unreadable = report(config, home=home, since={quota: began for quota, (began, _) in periods.items()})
        own = any(set(roles) - {OTHER} for roles in quotas.values())
        if own or (on_agy and (quotas or unreadable)):
            found[config.project] = {
                "quotas": [{"quota": quota, "period": periods[quota][1], "roles": quotas[quota],
                            "since": datetime.fromtimestamp(periods[quota][0]).astimezone().isoformat(timespec="minutes")}
                           for quota, _name, _weekly in QUOTAS if quota in quotas],
                "unreadable_conversations": unreadable}
    return found


def format_lines(project: str, entry: dict[str, Any]) -> list[str]:
    if "owner" in entry:
        return [f"switchyard: {project}'s agy token use is read from {entry['owner']}'s own conversations; "
                f"run `switchyard status {project}` as {entry['owner']}"]
    lines: list[str] = []
    names = {quota: name for quota, name, _weekly in QUOTAS}
    for quota in entry["quotas"]:
        name = names[quota["quota"]]
        if quota["period"] == "last-7-days":
            lines.append(f"{project} agy token use on {name} models in the last 7 days, since {quota['since']} "
                         "(`agy usage` did not say when that quota period began):")
        else:
            lines.append(f"{project} agy token use on {name} models since {quota['since']} "
                         "(their current weekly quota period):")
        rows = [("ROLE", "CALLS", "NEW INPUT", "CACHED INPUT", "OUTPUT")]
        rows += [(role, *(f"{used[key]:,}" for key in
                          ("calls", "new_input_tokens", "cached_input_tokens", "output_tokens")))
                 for role, used in sorted(quota["roles"].items())]
        widths = [max(len(row[index]) for row in rows) for index in range(5)]
        lines += ["  " + "  ".join([row[0].ljust(widths[0]), *(row[i].rjust(widths[i]) for i in range(1, 5))])
                  for row in rows]
    if entry["unreadable_conversations"]:
        lines = lines or [f"{project} agy token use:"]
        lines.append(f"  {entry['unreadable_conversations']} conversation database(s) could not be read and are not counted")
    return lines


def status_lines(configs: Sequence[Any], *, runner: Callable[..., Any] = subprocess.run) -> list[str]:
    return [line for project, entry in status(configs, runner=runner).items() for line in format_lines(project, entry)]
