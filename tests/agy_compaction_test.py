#!/usr/bin/env python3
"""A role's agy compaction limit, and each role's agy token use in `switchyard status` (SYRD-1067)."""

from __future__ import annotations

import getpass
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from standalone_test_runner import run_module_tests

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from role_runtime_test import FakeBoard, RuntimeRunner, _idle_state, _ready, _switch, _write_config  # noqa: E402

from scripts import agy_compaction, agy_token_use, role_runtime, team_launcher, workflow_launcher  # noqa: E402

VAR = "AGY_CLI_AUTO_COMPACT_OVERRIDE"


@contextmanager
def patched(target: Any, **values: Any) -> Iterator[None]:
    saved = {name: getattr(target, name) for name in values}
    for name, value in values.items():
        setattr(target, name, value)
    try:
        yield
    finally:
        for name, value in saved.items():
            setattr(target, name, value)


def _entry(config_path: Path, role: str) -> dict[str, Any]:
    return next(item for item in json.loads(config_path.read_text("utf-8"))["roles"] if item["role"] == role)


def _edit(config_path: Path, role: str, **values: Any) -> None:
    raw = json.loads(config_path.read_text("utf-8"))
    next(item for item in raw["roles"] if item["role"] == role).update(values)
    config_path.write_text(json.dumps(raw), "utf-8")


def _role(config_path: Path, name: str) -> Any:
    return team_launcher._role_by_name(team_launcher.load_project_config("porter", config_path), name)


def test_the_forms_agy_takes_are_accepted_and_nothing_else() -> None:
    for value in ("200000", "200K", "200k", "0.5M", "1M", "80%", "100%", "10000", ""):
        assert agy_compaction.parse(f" {value} ") == value, value
    for value in ("200", "9999", "0", "0%", "101%", "200KB", "-200K", "1.5", "200 K", "x", "5K"):
        try:
            agy_compaction.parse(value)
        except ValueError as refusal:
            assert "not a compaction limit" in str(refusal), refusal
        else:
            raise AssertionError(f"accepted {value!r}")


def _started_with(config_path: Path, role_name: str, *, inherited: str = "999K") -> str:
    """The variable the role's CLI process really sees, started from an environment that already carries one."""
    role = _role(config_path, role_name)
    command = team_launcher.cli_command_for_role(role, session_dir=config_path.parent / "sessions")
    done = subprocess.run(command, env={**os.environ, VAR: inherited}, capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, (command, done.stderr)
    return done.stdout.strip()


def test_the_pane_command_sets_the_limit_over_what_the_server_still_carries() -> None:
    with tempfile.TemporaryDirectory(prefix="syrd1067-launch.") as tmp:
        root = Path(tmp)
        config_path = _write_config(root)
        for name in ("agy", "claude"):
            stub = root / "bin" / name
            stub.parent.mkdir(exist_ok=True)
            stub.write_text(f'#!/bin/sh\necho "${{{VAR}:-unset}}"\n', "utf-8")
            stub.chmod(0o755)
        _edit(config_path, "audit", cli=[str(root / "bin" / "agy")], live_commands=["agy"])
        _edit(config_path, "director", cli=[str(root / "bin" / "claude")])

        assert _started_with(config_path, "audit") == "200K", "the agy default"
        _edit(config_path, "audit", env={VAR: "300K"})
        assert _started_with(config_path, "audit") == "300K", "the role's own env is a choice"
        _edit(config_path, "audit", compact_at="150K")
        assert _started_with(config_path, "audit") == "150K", "compact_at wins"
        assert _role(config_path, "audit").compact_at == "150K"
        # A runtime that does not read it is given nothing: it keeps whatever the server had.
        assert _started_with(config_path, "director") == "999K"


def test_a_bad_value_written_by_hand_is_refused_at_load() -> None:
    with tempfile.TemporaryDirectory(prefix="syrd1067-load.") as tmp:
        config_path = _write_config(Path(tmp))
        _edit(config_path, "audit", compact_at="200")
        try:
            team_launcher.load_project_config("porter", config_path)
        except SystemExit as refusal:
            assert "role audit compact_at" in str(refusal), refusal
        else:
            raise AssertionError("loaded a limit of 200 tokens")


def test_a_change_of_limit_restarts_the_role_and_is_kept() -> None:
    with tempfile.TemporaryDirectory(prefix="syrd1067-switch.") as tmp:
        config_path = _write_config(Path(tmp))
        _idle_state(config_path)
        board = FakeBoard()
        runner = RuntimeRunner()
        role_runtime._readiness_blockers = _ready
        _switch(config_path, role="audit", runtime="agy", board=board, runner=runner)

        runner.calls.clear()
        dry = _switch(config_path, role="audit", runtime="agy", board=board, runner=runner, compact_at="150K",
                      dry_run=True)
        assert dry.configured_changed and "compact_at" not in _entry(config_path, "audit")
        assert runner.sessions_killed() == []

        result = _switch(config_path, role="audit", runtime="agy", board=board, runner=runner, compact_at="150K")
        assert result.configured_changed and result.live_session_changed
        assert result.argument_changes == ("compaction limit changes from the agy default, 200K to 150K",)
        assert _entry(config_path, "audit")["compact_at"] == "150K"
        assert runner.sessions_killed() == ["porter-audit"]
        assert runner.sessions_started() == ["porter-audit"]

        # The same value again changes nothing, and a switch that does not name one keeps it.
        runner.calls.clear()
        same = _switch(config_path, role="audit", runtime="agy", board=board, runner=runner, compact_at="150K")
        assert not same.configured_changed and runner.sessions_killed() == []
        _switch(config_path, role="audit", runtime="claude", board=board, runner=runner)
        assert _entry(config_path, "audit")["compact_at"] == "150K", "kept while the role is on another runtime"
        _switch(config_path, role="audit", runtime="agy", board=board, runner=runner)
        assert _role(config_path, "audit").compact_at == "150K"

        cleared = _switch(config_path, role="audit", runtime="agy", board=board, runner=runner, compact_at="")
        assert cleared.configured_changed
        assert "compact_at" not in _entry(config_path, "audit")


def test_applying_the_workflow_and_upgrading_keep_the_limit() -> None:
    with tempfile.TemporaryDirectory(prefix="syrd1067-upgrade.") as tmp:
        config_path = _write_config(Path(tmp))
        _idle_state(config_path)
        _edit(config_path, "audit", cli=["agy"], live_commands=["agy"], compact_at="150K")
        raw = json.loads(config_path.read_text("utf-8"))
        document = FakeBoard().document
        next(role for role in document["roles"] if role["name"] == "audit")["runtime"] = "agy"
        # What `workflow apply` and a runtime switch project; the board's schema is another suite's business.
        with patched(workflow_launcher, validate=lambda value, **_kwargs: value,
                     role_presentation_label=lambda spec: spec["label"]):
            projected = workflow_launcher.project_roles(raw, document)
        assert next(r for r in projected["roles"] if r["role"] == "audit")["compact_at"] == "150K"

        upgraded = team_launcher.upgrade_generated_project_layout(
            team_launcher.load_project_config("porter", config_path), config_path=config_path, dry_run=False,
            runner=RuntimeRunner(),
        )
        assert upgraded is not None
        assert _entry(config_path, "audit")["compact_at"] == "150K"


def _command(config_path: Path, role: str, **kwargs: Any) -> tuple[int | str, dict[str, Any], list[str]]:
    asked: dict[str, Any] = {}
    said: list[str] = []

    class Done:
        forced = False
        reason = ""
        configured_changed = True
        role = previous_runtime = runtime = "stood-in"  # what a dry run's verdict names

        def describe(self) -> str:
            return "done"

    def switch(config: Any, **passed: Any) -> Done:
        asked.update(passed)
        return Done()

    config = team_launcher.load_project_config("porter", config_path)
    with patched(role_runtime, switch_role_runtime=switch):
        try:
            code: int | str = team_launcher.set_project_role_runtime_command(
                config, config_path=config_path, role_name=role, interactive=False, print_func=said.append, **kwargs)
        except SystemExit as refusal:
            code = str(refusal)
    return code, asked, said


@contextmanager
def _environment(**values: str) -> Iterator[None]:
    saved = dict(os.environ)
    os.environ.update(values)
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)


def _declared(**fallbacks: Any) -> dict[str, Any]:
    """The board's document, with each named role's `fallbacks` declared."""
    document = FakeBoard().document
    for role in document["roles"]:
        if role["name"] in fallbacks:
            role.update(ephemeral=True, fallbacks=fallbacks[role["name"]])
    return document


NEON = [{"runtime": "claude", "model": "claude-opus-5-6"}, {"runtime": "agy", "model": "gemini-4-neon-medium"}]


def test_the_command_takes_the_limit_alone_and_only_for_agy() -> None:
    with tempfile.TemporaryDirectory(prefix="syrd1067-command.") as tmp:
        config_path = _write_config(Path(tmp))
        _edit(config_path, "audit", cli=["agy"], live_commands=["agy"])

        code, asked, _said = _command(config_path, "audit", compact_at="150K")
        assert (code, asked["runtime"], asked["compact_at"]) == (0, "agy", "150K")

        code, asked, _said = _command(config_path, "audit", runtime="agy")
        assert code == 0 and "compact_at" not in asked, "an unnamed limit is left alone"

        # A role that can never run agy: refused, and nothing is written.
        before = config_path.read_text("utf-8")
        with _environment(TICKET_BOARD_CALLER_ROLE="director", TICKET_BOARD_PROJECT="porter"), \
                patched(agy_compaction, declared_workflow=lambda config: _declared()):
            code, asked, said = _command(config_path, "director", compact_at="150K")
            assert code == 1 and not asked and "declares no fallback" in said[0], (code, said)
            code, asked, said = _command(config_path, "audit", runtime="claude", compact_at="150K")
            assert code == 1 and not asked, "the runtime being moved to is what decides"
        with patched(agy_compaction, declared_workflow=lambda config: None):
            code, asked, said = _command(config_path, "director", compact_at="150K")
            assert code == 1 and not asked and "could not be read" in said[0], (code, said)
        assert config_path.read_text("utf-8") == before

        code, asked, _said = _command(config_path, "audit", compact_at="200")
        assert "Nothing was changed" in str(code) and not asked, code


def test_a_role_that_reaches_agy_by_fallback_takes_the_limit_without_a_restart() -> None:
    with tempfile.TemporaryDirectory(prefix="syrd1067-fallback.") as tmp:
        config_path = _write_config(Path(tmp))
        document = _declared(audit=NEON, director="ranked")
        director = dict(TICKET_BOARD_CALLER_ROLE="director", TICKET_BOARD_PROJECT="porter")
        with _environment(**director), patched(agy_compaction, declared_workflow=lambda config: document):
            code, asked, said = _command(config_path, "audit", compact_at="150K", dry_run=True)
            assert (code, asked) == (0, {}) and "compact_at" not in _entry(config_path, "audit"), said
            assert said[-1].startswith("switchyard: dry run: audit's compaction limit changes"), said

            code, asked, said = _command(config_path, "audit", compact_at="150K")
            assert (code, asked) == (0, {}), "a limit alone must not reach the switch, which restarts"
            assert _entry(config_path, "audit")["compact_at"] == "150K"
            assert "nothing was restarted" in said[-1], said
            code, asked, said = _command(config_path, "audit", compact_at="150K")
            assert (code, asked) == (0, {}) and "already" in said[-1], said

            # Ranked fallbacks reach agy too.
            code, asked, _said = _command(config_path, "director", compact_at="0.5M")
            assert (code, asked) == (0, {}) and _entry(config_path, "director")["compact_at"] == "0.5M"

            # With a model, the switch runs as it would without a limit, and the limit is recorded after it.
            code, asked, said = _command(config_path, "audit", compact_at="175K", model="")
            assert code == 0 and asked and "compact_at" not in asked, asked
            assert _entry(config_path, "audit")["compact_at"] == "175K"
            # What was restarted is for the switch to say: the limit's line must not deny it.
            assert any("limit changes" in line for line in said) and "nothing was restarted" not in " ".join(said), said

            # A dry run records nothing, after a switch as on its own.
            before = config_path.read_text("utf-8")
            for extra in ({"model": ""}, {"runtime": "codex"}):
                code, asked, said = _command(config_path, "audit", compact_at="120K", dry_run=True, **extra)
                assert code == 0 and asked["dry_run"], (code, asked, said)
                assert any(line.startswith("switchyard: dry run: audit's compaction limit changes") for line in said), said
                assert "nothing was restarted" not in " ".join(said), said
                assert config_path.read_text("utf-8") == before

        # Clearing needs no fallback, and restarts nothing either.
        with _environment(**director), patched(agy_compaction, declared_workflow=lambda config: None):
            code, asked, _said = _command(config_path, "audit", compact_at="")
            assert (code, asked) == (0, {}) and "compact_at" not in _entry(config_path, "audit")

        # Recorded by the Director alone, and refused before a switch rather than after it.
        with _environment(TICKET_BOARD_CALLER_ROLE="main"), \
                patched(agy_compaction, declared_workflow=lambda config: document):
            for extra in ({}, {"model": ""}):
                code, asked, _said = _command(config_path, "audit", compact_at="150K", **extra)
                assert "requires TICKET_BOARD_CALLER_ROLE=director" in str(code) and not asked, (code, asked)
        assert "compact_at" not in _entry(config_path, "audit")


def test_which_declared_fallbacks_reach_agy() -> None:
    def reaches(role: dict[str, Any], runtime: str = "claude", **document: Any) -> bool:
        return agy_compaction.can_run_agy({"roles": [{"name": "main", **role}], **document}, "main", runtime)

    agy_first = {"runtime": "agy", "ephemeral": True, "fallbacks": NEON[:1]}
    assert reaches({}, "agy")
    assert reaches({"runtime": "claude", "ephemeral": True, "fallbacks": NEON})
    assert not reaches({"runtime": "claude", "ephemeral": True, "fallbacks": NEON[:1]})
    assert not reaches({"runtime": "claude"})
    assert not reaches(agy_first), "moved off agy, its declared runtime no longer reaches it"
    assert reaches({"runtime": "claude", "ephemeral": True, "fallbacks": "ranked"})
    assert not reaches({"runtime": "claude", "ephemeral": True, "fallbacks": "ranked"},
                       provider_ranking=["claude", "codex"])
    excluding = {"mode": "ranked", "exclude": ["agy-gemini", "agy-claude"]}
    assert not reaches({"runtime": "claude", "ephemeral": True, "fallbacks": excluding})
    assert reaches({"runtime": "claude", "ephemeral": True,
                    "fallbacks": {**excluding, "entries": [NEON[1]]}}), "a listed entry is walked all the same"
    assert not agy_compaction.can_run_agy(None, "main", "claude")
    assert not agy_compaction.can_run_agy({"roles": []}, "main", "claude")


def test_the_declared_workflow_is_read_from_the_board_or_not_at_all() -> None:
    class Board:
        board_url = "http://127.0.0.1:1/"

    asked: list[tuple[str, float]] = []

    def answering(body: str) -> Any:
        def open_url(url: str, *, timeout: float) -> io.BytesIO:
            asked.append((url, timeout))
            return io.BytesIO(body.encode())

        return open_url

    assert agy_compaction.declared_workflow(Board(), opener=answering('{"document": {"roles": []}}')) == {"roles": []}
    assert asked == [("http://127.0.0.1:1/api/workflow", 3.0)]
    assert agy_compaction.declared_workflow(Board(), opener=answering('{"document": null}')) is None
    assert agy_compaction.declared_workflow(Board(), opener=answering("not json")) is None
    assert agy_compaction.declared_workflow(object(), opener=answering("{}")) is None and len(asked) == 3


def test_the_parser_reads_the_limit() -> None:
    parser = team_launcher._build_switchyard_set_role_runtime_parser()
    assert parser.parse_args(["porter", "audit"]).compact_at is None
    assert parser.parse_args(["porter", "audit", "--compact-at", "200K"]).compact_at == "200K"
    assert "15% of 1M is about 157K" in " ".join(parser.format_help().split())


def test_the_public_command_hands_the_limit_on_only_when_it_is_named() -> None:
    asked: list[dict[str, Any]] = []

    class Entry:
        config_path = Path("/nonexistent/syrd1067.json")

    def command(config: Any, **passed: Any) -> int:
        asked.append(passed)
        return 0

    with patched(team_launcher, _resolve_switchyard_project=lambda project: Entry(),
                 _load_switchyard_project_config_for_command=lambda entry, argv: object(),
                 switchyard_invocation_requires_root=lambda argv: False,
                 set_project_role_runtime_command=command):
        for extra in (["--compact-at", "150K"], ["--compact-at", ""], ["--cli", "agy"]):
            assert team_launcher.switchyard_main(["set-role-runtime", "porter", "audit", *extra]) == 0
    assert [call.get("compact_at", "unnamed") for call in asked] == ["150K", "", "unnamed"], asked


# --- token use ---------------------------------------------------------------------------------


def _varint(value: int) -> bytes:
    out = bytearray()
    while True:
        out.append((value & 0x7F) | (0x80 if value > 0x7F else 0))
        value >>= 7
        if not value:
            return bytes(out)


def _number(field: int, value: int) -> bytes:
    return _varint(field << 3) + _varint(value) if value else b""


def _nested(field: int, payload: bytes) -> bytes:
    return _varint(field << 3 | 2) + _varint(len(payload)) + payload


def _generation(new: int, output: int, cached: int, steps: tuple[int, ...], model: str = "") -> bytes:
    usage = _number(1, 1417) + _number(2, new) + _number(3, output) + _number(5, cached)
    packed = b"".join(_varint(step) for step in steps)
    # A real row also carries fixed-width and unrelated fields around the ones read.
    named = _nested(19, model.encode()) if model else b""
    return (_nested(2, packed) if steps else b"") + _nested(1, _number(3, 1417) + _nested(4, usage) + named) + \
        _varint(9 << 3 | 5) + b"\x01\x02\x03\x04"


def _conversation(home: Path, name: str, directory: Path, calls: list[tuple[Any, ...]]) -> Path:
    """A conversation database as agy lays it out; a call with no time lists no step, and may name its model."""
    path = home / ".gemini" / "antigravity-cli" / "conversations" / f"{name}.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE trajectory_metadata_blob (id text, data blob)")
    db.execute("CREATE TABLE steps (idx integer PRIMARY KEY, metadata blob)")
    db.execute("CREATE TABLE gen_metadata (idx integer PRIMARY KEY, data blob)")
    db.execute("INSERT INTO trajectory_metadata_blob VALUES ('main', ?)",
               (_nested(1, _nested(1, directory.as_uri().encode())),))
    for index, (at, new, output, cached, *model) in enumerate(calls):
        if at is not None:
            db.execute("INSERT INTO steps VALUES (?, ?)", (index * 200, _nested(1, _number(1, int(at)))))
        db.execute("INSERT INTO gen_metadata VALUES (?, ?)",
                   (index, _generation(new, output, cached, (index * 200,) if at is not None else (), *model)))
    db.commit()
    db.close()
    return path


class Usage:
    """`agy usage`, answering with a Gemini weekly reset `reset` and a Claude and GPT one `other`."""

    def __init__(self, reset: float | None, other: float | None = None, *, without: str = "") -> None:
        self.reset, self.other, self.without = reset, other, without
        self.calls: list[dict[str, Any]] = []

    def __call__(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert args == ["agy", "usage", "--output-format", "json"], args
        self.calls.append(kwargs)
        if self.reset is None:
            return subprocess.CompletedProcess(args, 1, stdout="")

        def stamp(at: float) -> str:
            return datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        groups = [{"buckets": [{"id": "gemini-5h", "reset_time": stamp(self.reset + 3600)},
                               {"id": "gemini-weekly", "reset_time": stamp(self.reset)}]},
                  {"buckets": [{"id": "3p-weekly", "reset_time": stamp(self.other or self.reset)}]}]
        for group in groups:
            group["buckets"] = [bucket for bucket in group["buckets"] if bucket["id"] != self.without]
        return subprocess.CompletedProcess(args, 0, stdout=json.dumps({"command": {"data": {"groups": groups}}}))


class Role:
    def __init__(self, role: str, workdir: Path, cli: str = "agy") -> None:
        self.role, self.workdir, self.cli = role, str(workdir), [cli]


class Config:
    def __init__(self, project: str, roles: list[Role], owner: str = "") -> None:
        self.project, self.roles, self.run_as_user = project, roles, owner


@contextmanager
def _home() -> Iterator[Path]:
    saved = os.environ.get("HOME")
    with tempfile.TemporaryDirectory(prefix="syrd1067-home.") as tmp:
        os.environ["HOME"] = tmp
        try:
            yield Path(tmp).resolve()
        finally:
            if saved is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = saved


def test_each_roles_calls_and_tokens_since_the_period_began() -> None:
    now = time.time()
    began = now - 2 * 86400
    before, after = began - 3600, began + 3600
    with _home() as home:
        trees = home / "trees"
        roles = [Role("main", trees / "main"), Role("app", trees / "app", "claude"),
                 Role("audit", trees / "shared"), Role("director", trees / "shared")]
        _conversation(home, "one", trees / "main", [(before, 1000, 100, 10_000), (after, 20, 2, 200),
                                                    (None, 7, 1, 0), (after + 60, 3, 1, 300)])
        _conversation(home, "two", trees / "main" / "sub dir", [(after, 1, 1, 1)])
        # A role now on another runtime still shows what its agy used.
        _conversation(home, "three", trees / "app", [(after, 5, 6, 0)])
        _conversation(home, "four", trees / "shared", [(None, 2, 3, 4), (after, 1, 1, 1)])
        _conversation(home, "five", home / "elsewhere", [(after, 9, 9, 9)])
        _conversation(home, "old", trees / "main", [(before, 500, 500, 500)])
        # An untimed call is the time of the call before it, not of the one after: this one is before the period.
        _conversation(home, "six", trees / "main", [(before, 100, 100, 100), (None, 400, 400, 400), (after, 1, 0, 0)])
        (home / ".gemini/antigravity-cli/conversations/junk.db").write_text("abc", "utf-8")

        usage = Usage(began + 7 * 86400)
        os.environ["TICKET_BOARD_PANE_TARGET"] = "porter-main:0.0"
        try:
            found = agy_token_use.status([Config("porter", roles)], runner=usage, now=now)["porter"]
        finally:
            del os.environ["TICKET_BOARD_PANE_TARGET"]
        assert "TICKET_BOARD_PANE_TARGET" not in usage.calls[0]["env"], "agy must not run as the calling pane"
        gemini, = found["quotas"]
        assert (gemini["quota"], gemini["period"]) == ("gemini", "gemini-weekly")
        assert datetime.fromisoformat(gemini["since"]).timestamp() == began - (began % 60)

        def used(name: str) -> tuple[int, ...]:
            entry = gemini["roles"][name]
            return tuple(entry[key] for key in ("calls", "new_input_tokens", "cached_input_tokens", "output_tokens"))

        assert used("main") == (5, 32, 501, 5), found
        assert used("app") == (1, 5, 0, 6)
        assert used("audit+director") == (2, 3, 5, 4)
        assert used("(other directories)") == (1, 9, 9, 9)
        assert found["unreadable_conversations"] == 1

        # Another project of the same account: listed only when a conversation is its own, or it runs agy.
        unrelated = [Role("main", home / "unrelated", "claude")]
        unasked = Usage(None)
        assert agy_token_use.status([Config("atlas", unrelated)], runner=unasked, now=now) == {} and not unasked.calls
        # Its own conversation is older than the period: what is left belongs to others, so it is still not listed.
        _conversation(home, "seven", home / "quiet", [(before, 1, 1, 1)])
        assert agy_token_use.status([Config("atlas", [Role("main", home / "quiet", "claude")])], runner=usage,
                                    now=now) == {}
        on_agy = [Role("main", home / "unrelated")]
        listed = agy_token_use.status([Config("atlas", on_agy)], runner=usage, now=now)["atlas"]["quotas"]
        assert [list(quota["roles"]) for quota in listed] == [["(other directories)"]]

        lines = agy_token_use.format_lines("porter", found)
        assert "on Gemini models since" in lines[0] and "current weekly quota period" in lines[0], lines
        assert lines[1].split() == ["ROLE", "CALLS", "NEW", "INPUT", "CACHED", "INPUT", "OUTPUT"]
        assert next(line for line in lines if line.strip().startswith("main")).split() == ["main", "5", "32", "501", "5"]
        assert "1 conversation database(s) could not be read" in lines[-1]

        # No answer from `agy usage`: the last seven days, and said so.
        silent = agy_token_use.status([Config("porter", roles)], runner=Usage(None), now=now)["porter"]
        assert silent["quotas"][0]["period"] == "last-7-days", silent
        assert silent["quotas"][0]["roles"]["main"]["calls"] == 9, silent
        assert "did not say" in agy_token_use.format_lines("porter", silent)[0]


def test_claude_and_gpt_calls_are_counted_against_their_own_quota_and_period() -> None:
    now = time.time()
    gemini_began, other_began = now - 4 * 86400, now - 86400
    with _home() as home:
        tree = home / "main"
        _conversation(home, "mixed", tree, [
            (gemini_began - 60, 1000, 1, 1, "gemini-4-neon"),
            (gemini_began + 60, 5, 1, 1),  # names no model: the one before it
            # A Claude call before that quota's own reset, inside Gemini's period, counts for neither.
            (gemini_began + 120, 2000, 1, 1, "claude-opus-5-5"),
            (other_began + 60, 7, 2, 3, "claude-opus-5-5"),
            (other_began + 120, 11, 1, 1, "gpt-oss-240b"),
            (other_began + 180, 13, 4, 5, "gemini-4-neon"),
            (other_began + 240, 17, 1, 1, "claude-opus-5-5"),
            (other_began + 300, 19, 1, 1),  # names no model, after a Claude one
        ])
        # Untouched since before the Claude and GPT period began, and still inside Gemini's.
        earlier = _conversation(home, "earlier", tree, [(gemini_began + 90, 100, 1, 1, "gemini-4-neon")])
        os.utime(earlier, (gemini_began + 90,) * 2)
        usage = Usage(gemini_began + 7 * 86400, other_began + 7 * 86400)
        found = agy_token_use.status([Config("porter", [Role("main", tree)])], runner=usage, now=now)["porter"]
        quotas = {quota["quota"]: quota for quota in found["quotas"]}
        assert [quota["quota"] for quota in found["quotas"]] == ["gemini", "claude_gpt"]
        assert (quotas["gemini"]["roles"]["main"]["calls"], quotas["gemini"]["roles"]["main"]["new_input_tokens"]) == (
            3, 118), quotas
        assert (quotas["claude_gpt"]["roles"]["main"]["calls"],
                quotas["claude_gpt"]["roles"]["main"]["new_input_tokens"]) == (4, 54), quotas
        assert quotas["claude_gpt"]["period"] == "3p-weekly"
        assert datetime.fromisoformat(quotas["claude_gpt"]["since"]).timestamp() == other_began - (other_began % 60)
        assert datetime.fromisoformat(quotas["gemini"]["since"]).timestamp() == gemini_began - (gemini_began % 60)
        lines = agy_token_use.format_lines("porter", found)
        assert [line.split(" models")[0].split(" on ")[1] for line in lines if " models" in line] == [
            "Gemini", "Claude and GPT"], lines

        # `agy usage` naming only one quota's reset: that one is used, and the other is the last seven days.
        for missing, known, began in (("3p-weekly", "gemini", gemini_began), ("gemini-weekly", "claude_gpt", other_began)):
            partial = Usage(gemini_began + 7 * 86400, other_began + 7 * 86400, without=missing)
            starts = agy_token_use.weekly_period_starts(home, runner=partial)
            assert list(starts) == [known] and abs(starts[known] - began) < 1, (missing, starts)


def test_a_call_still_only_in_the_wal_is_counted() -> None:
    now = time.time()
    with _home() as home:
        path = _conversation(home, "live", home / "main", [])
        writer = sqlite3.connect(path)
        try:
            assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
            writer.execute("PRAGMA wal_autocheckpoint=0")
            writer.execute("INSERT INTO steps VALUES (0, ?)", (_nested(1, _number(1, int(now))),))
            writer.execute("INSERT INTO gen_metadata VALUES (0, ?)", (_generation(1, 2, 3, (0,)),))
            writer.commit()
            os.utime(path, (now - 30 * 86400,) * 2)  # agy has not checkpointed for a long time
            assert agy_token_use.conversations(home, since=now - 86400) == [path]
            found = agy_token_use.status([Config("porter", [Role("main", home / "main")])], runner=Usage(None))
            assert found["porter"]["quotas"][0]["roles"]["main"]["calls"] == 1, found
        finally:
            writer.close()


def test_another_owner_is_told_of_a_role_that_reaches_agy_only_by_fallback() -> None:
    with _home() as home:
        other = "somebody-else" if getpass.getuser() != "somebody-else" else "another"
        theirs = Config("porter", [Role("main", home, "claude")], owner=other)
        document = {"roles": [{"name": "main", "runtime": "claude", "ephemeral": True, "fallbacks": NEON}]}
        found = agy_token_use.status([theirs], workflow_reader=lambda config: document)
        assert found == {"porter": {"owner": other}}
        assert agy_token_use.status([theirs], workflow_reader=lambda config: None) == {}


def test_nothing_recent_asks_agy_nothing_and_another_owner_is_told_who_can_see() -> None:
    with _home() as home:
        usage = Usage(time.time() + 86400)
        mine = Config("porter", [Role("main", home)])
        assert agy_token_use.status([mine], runner=usage) == {}
        path = _conversation(home, "stale", home, [(time.time() - 30 * 86400, 1, 1, 1)])
        os.utime(path, (time.time() - 30 * 86400,) * 2)
        assert agy_token_use.status([mine], runner=usage) == {} and usage.calls == []

        other = "somebody-else" if getpass.getuser() != "somebody-else" else "another"
        theirs = Config("porter", [Role("main", home)], owner=other)
        assert agy_token_use.status_lines([theirs], runner=usage) == [
            f"switchyard: porter's agy token use is read from {other}'s own conversations; "
            f"run `switchyard status porter` as {other}"]
        claude_only = Config("porter", [Role("main", home, "claude")], owner=other)
        assert agy_token_use.status_lines([claude_only], runner=usage) == []


def test_status_prints_the_token_use_in_both_forms() -> None:
    used = {"calls": 2, "new_input_tokens": 1234, "cached_input_tokens": 5, "output_tokens": 6}
    entry = {"unreadable_conversations": 0, "quotas": [
        {"quota": "gemini", "since": "2026-12-22T08:12-05:00", "period": "gemini-weekly", "roles": {"main": used}}]}
    with tempfile.TemporaryDirectory(prefix="syrd1067-status.") as tmp:
        empty = Path(tmp)
        for json_output in (False, True):
            said: list[str] = []
            with patched(agy_token_use, status=lambda configs, **kwargs: {"porter": entry}):
                code = team_launcher.switchyard_status_command(
                    config_dir=empty, registry_dir=empty, json_output=json_output, source_repo=empty,
                    switchyard_install_path=empty / "switchyard", print_func=said.append,
                    runner=lambda args, **kwargs: subprocess.CompletedProcess(args, 1, stdout="", stderr=""))
            assert code == 0, (code, said)
            if json_output:
                assert json.loads(said[0])["agy_token_use"] == {"porter": entry}
            else:
                assert "porter agy token use on Gemini models since 2026-12-22T08:12-05:00" in "\n".join(said), said
                assert any("1,234" in line for line in said), said


if __name__ == "__main__":
    run_module_tests(globals())
    print("agy_compaction_test: ok")
