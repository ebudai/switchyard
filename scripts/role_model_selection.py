"""The model and effort a role chose, kept across every restart Switchyard makes (SYRD-579).

Claude's `/model` picker says "Your pick becomes the default for new sessions"
and saves the pick in the account's own settings. Switchyard launches every
role with `--model <configured>` and `--effort <configured>`, and a flag beats
a saved pick. So the first restart after a pick put the role back on what
`switchyard new` had written, whatever the role had been running. Live on Otto,
an upgrade and start restarted every Claude role on `claude-opus-5` after the
operator had picked Opus 5.5 in each, and ops resumed the right conversation
on the old model.

What a role last ran on is in its own conversation. Claude records `model` and
`effort` on every assistant turn of the transcript its session record names
(`last_turn`). `role_model_drift` compares that with the role's configuration,
counting only turns after the configuration's own `model_selected_at`, the time
a choice was last recorded here.

A pane Switchyard started on the configured model after that turn already runs
it, whether or not it has had a turn since: the pane's launch log says so
(`resume_history`, `_started_on`), and it is no drift. A role nobody had given
work since its model changed refused the next start otherwise, after its
project had been stopped (sapi, SYRD-1094). A pick made in the pane since that
start -- a command that sets a model or effort, or a changed saved default --
puts the turn's answer back (`_started_on` says which pick cannot be seen).

Nothing here picks between the two. A role that drifted is not restarted on
either until somebody says which one it keeps:
- `switchyard upgrade` lists the drift on a dry run and refuses before anything
  changes, unless `--role-models running|configured` is given
  (`hold_role_selections_for_upgrade`). It then checks that its own phases left
  every role's model and effort as they were
  (`role_selections_after_upgrade`).
- A launch that would start or reload a drifted role refuses
  (`refuse_restart_on_another_model`).
- `switchyard reconcile-role-models` records the choice and restarts only the
  live roles whose process does not run it, through the ordinary reload, which
  resumes the recorded conversation (`reconcile_role_models_command`).

A configuration naming a model Switchyard once gave as its default
(`runtime_catalog.RETIRED_DEFAULT_MODELS`: `claude-opus-5`, SYRD-886) is a
stale default, not a choice, where three things hold: the tenant was made when
it was still the default (its artifact's `catalog_version` is older than
`RETIRED_DEFAULT_SINCE_CATALOG`, or it has none), nothing recorded it as a
choice (no `model_selected_at`), and no upgrade has moved the tenant before
(`retired_defaults_moved`). A model retired outright (`runtime_catalog.RETIRED_MODELS`,
SYRD-1034) is never exempt by any of those three: every role configured with it
moves on upgrade, even if chosen explicitly or at a current catalog version.
`switchyard upgrade` moves each such role to its replacement, listing it on a
dry run first (`retired_default_moves`), and changes nothing else about it. A
role it moved carries `retired_default_moved`, and a Claude role's session
running the retired model is no drift until it has run the replacement since:
the process from before the move takes it at its next ordinary restart. Every
explicit pick of a non-retired model, and any other drift, is held as above.

Launcher facilities are read from `scripts.team_launcher` when a function runs.
This module never imports `team_launcher` at its top.
"""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Mapping, Sequence

if TYPE_CHECKING:
    from scripts.team_launcher import ProjectConfig, RoleConfig

#: When a role's model or effort was last chosen through Switchyard: turns its
#: conversation ran before then were already answered.
SELECTED_AT_KEY = "model_selected_at"
#: The retired defaults an upgrade has already moved this tenant off, at the configuration's top (SYRD-886).
TENANT_MOVED_KEY = "retired_defaults_moved"
#: On a role an upgrade moved: {"from": the retired default, "at": when}. A later recorded choice clears it.
ROLE_MOVED_KEY = "retired_default_moved"
#: Stored workflow fallback entries an upgrade moved off a retired model (SYRD-1034).
FALLBACKS_MOVED_KEY = "retired_fallbacks_moved"
KEEP_RUNNING = "running"
KEEP_CONFIGURED = "configured"
KEEP_CHOICES = (KEEP_RUNNING, KEEP_CONFIGURED)
#: How far back from its end a transcript is read for its last turn.
TRANSCRIPT_READ_LIMIT = 64 * 1024 * 1024
_CHUNK = 1024 * 1024
#: The launcher's decisions that leave a pane running the role's CLI (`role_sessions._start_role_session`).
STARTED_EVENTS = frozenset({"fresh_started", "resumed", "resume_unverified", "fallback_started"})
#: The provider's own commands that change what a running pane uses, as its transcript records them.
_PICKS = ("<command-name>/model</command-name>", "<command-name>/effort</command-name>")
#: What a command that set either prints, `/config` among them; `/config` that changed something else prints that.
_PICKED = ("Set model to ", "Set effort level to ")
#: `switchyard start <project> --check`: the start would be refused, and nothing was stopped (SYRD-1094).
START_REFUSED = 76
#: What may be taken from a transcript and printed: an identifier, never text.
_MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/\[\]-]{0,127}")
_EFFORT = re.compile(r"[a-z]{1,16}")


@dataclass(frozen=True)
class LastTurn:
    model: str
    effort: str
    at: str


@dataclass(frozen=True)
class RoleDrift:
    role: str
    configured_model: str
    configured_effort: str
    running: LastTurn
    model_differs: bool
    effort_differs: bool
    #: Held only because the account's saved default changed since the role's pane started (`_started_on`).
    default_changed: bool = False

    def describe(self) -> str:
        changes = []
        if self.model_differs:
            changes.append(f"model {self.configured_model} is configured, its session last ran {self.running.model}")
        if self.effort_differs:
            changes.append(f"effort {self.configured_effort} is configured, its session last ran {self.running.effort}")
        said = f"{self.role}: " + "; ".join(changes) + f" (last turn {self.running.at or 'undated'})"
        if self.default_changed:
            said += ("; the account's saved default changed since this role started, and another role's pick can be "
                     "the reason")
        return said

    def running_selection(self) -> tuple[str | None, str | None]:
        """What `--keep running` records: only the fields that differ."""
        return (
            self.running.model if self.model_differs else None,
            self.running.effort if self.effort_differs else None,
        )


def _parse_time(text: object) -> datetime | None:
    try:
        when = datetime.fromisoformat(str(text).strip())
    except ValueError:
        return None
    return when if when.tzinfo is not None else when.replace(tzinfo=timezone.utc)


def _assistant_turn(raw: bytes) -> LastTurn | None:
    if b'"assistant"' not in raw:
        return None
    try:
        record = json.loads(raw)
    except ValueError:
        return None
    # A subagent's turns run on whatever it was given, not on the role's choice.
    if not isinstance(record, dict) or record.get("type") != "assistant" or record.get("isSidechain"):
        return None
    message = record.get("message")
    model = message.get("model") if isinstance(message, dict) else None
    # "<synthetic>" marks a turn Claude wrote itself, with no model behind it.
    if not isinstance(model, str) or not _MODEL_ID.fullmatch(model):
        return None
    effort = record.get("effort")
    return LastTurn(
        model=model,
        effort=effort if isinstance(effort, str) and _EFFORT.fullmatch(effort) else "",
        at=str(record.get("timestamp") or ""),
    )


def _lines_backwards(path: Path):
    """The file's lines, newest first, without following a link; nothing for what is not a regular file.

    Read backwards from the end, at most `TRANSCRIPT_READ_LIMIT`: a transcript can be
    hundreds of megabytes and what is asked about is near its end, and root reads it
    during an upgrade from a directory the tenant owns.
    """
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return
    with os.fdopen(descriptor, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            return
        end, carried, read = info.st_size, b"", 0
        while end > 0 and read < TRANSCRIPT_READ_LIMIT:
            start = max(0, end - min(_CHUNK, TRANSCRIPT_READ_LIMIT - read))
            handle.seek(start)
            lines = (handle.read(end - start) + carried).split(b"\n")
            read, end = read + (end - start), start
            # The first piece may be the tail of a line that began earlier.
            carried = lines.pop(0) if start > 0 else b""
            yield from reversed(lines)


def last_turn(transcript: Path, *, after: datetime | None = None) -> LastTurn | None:
    """The model and effort of the transcript's last assistant turn, if it ran after `after`."""
    for raw in _lines_backwards(transcript):
        turn = _assistant_turn(raw)
        if turn is None:
            continue
        if after is not None:
            when = _parse_time(turn.at)
            if when is None or when <= after:
                return None
        return turn
    return None


def ran_since(transcript: Path, model: str, after: datetime) -> bool:
    """Whether the transcript has an assistant turn on `model` that ran after `after`.

    Read backwards like `last_turn`, and only as far as the first turn at or before `after`.
    """
    for raw in _lines_backwards(transcript):
        turn = _assistant_turn(raw)
        if turn is None:
            continue
        when = _parse_time(turn.at)
        if when is None or when <= after:
            return False
        if same_model(model, turn.model):
            return True
    return False


def _said_since(transcript: Path, after: datetime | None):
    """What each user or system local-command record newer than `after` (or all, when None) holds, newest first.

    A subagent's records are not the pane's."""
    for raw in _lines_backwards(transcript):
        if (b"<command-name>/" not in raw and b"<local-command-stdout>" not in raw
                and b'"local_command"' not in raw and b'"assistant"' not in raw):
            continue
        try:
            record = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(record, dict) or record.get("isSidechain"):
            continue
        when = _parse_time(record.get("timestamp"))
        if after is not None and when is not None and when <= after:
            return
        if record.get("type") == "system" and record.get("subtype") == "local_command":
            sys_content = record.get("content")
            if isinstance(sys_content, str):
                yield (sys_content if sys_content.startswith("<local-command-stdout>")
                       else f"<local-command-stdout>{sys_content}")
            continue
        message = record.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if record.get("type") == "user" and isinstance(content, str):
            yield content


def _says_it_set(content: str) -> bool:
    return content.startswith("<local-command-stdout>") and any(said in content for said in _PICKED)


def _picked_in_pane(transcript: Path, after: datetime | None) -> bool:
    """Whether a model or effort was picked by a command in the conversation after `after`: `/model` or `/effort`
    typed, or any command, `/config` among them, that says it set one."""
    return any(said.startswith(_PICKS) or _says_it_set(said) for said in _said_since(transcript, after))


def _launch_assessment(
    target: str,
    session_dir: Path,
    *,
    turn: LastTurn,
    transcript: Path,
    after_selected: datetime | None,
    running_model: str,
    running_effort: str,
    model_differs: bool,
    effort_differs: bool,
    others: Callable[[], Sequence[Path]],
) -> tuple[bool, bool]:
    """`(hand_switched, launched_on_running)` from the pane's resume history and transcript (SYRD-1118).

    Checks the latest launcher start in `resume_history`: if Switchyard launched
    the pane on one model/effort and a later turn ran another, or a pick command
    ran in the pane since that launch, or the account's saved defaults changed
    without another pane accounting for it, it is a hand switch. Otherwise
    `launched_on_running` is True when that launch itself passed the exact
    running model/effort. Without a launch record, falls back to checking the
    transcript for pick commands.
    """
    from scripts.resume_history import resume_history_path, saved_picks

    ran = _parse_time(turn.at)
    for raw in _lines_backwards(resume_history_path(target, session_dir)):
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(entry, dict) or entry.get("by") != "launcher" or entry.get("event") not in STARTED_EVENTS:
            continue
        stamp = entry.get("time")
        if entry.get("cli") != "claude" or not isinstance(stamp, (int, float)):
            break
        started = datetime.fromtimestamp(stamp, timezone.utc)
        launch_model = str(entry.get("model") or "").strip()
        launch_effort = str(entry.get("effort") or "").strip()
        if ran is not None and started <= ran:
            if launch_model and turn.model and not same_model(launch_model, turn.model):
                return True, False
            if launch_effort and turn.effort and launch_effort != turn.effort:
                return True, False
        if _picked_in_pane(transcript, started):
            return True, False
        saved, now = entry.get("saved"), saved_picks(session_dir)
        if isinstance(saved, dict) and now is not None and saved != now and not _saved_by_others(
            saved, now, others(), started
        ):
            return True, False
        model_ok = (not model_differs) or (bool(launch_model) and same_model(launch_model, running_model))
        effort_ok = (not effort_differs) or (bool(launch_effort) and launch_effort == running_effort)
        return False, bool(launch_model or launch_effort) and model_ok and effort_ok
    return _picked_in_pane(transcript, after_selected), False


def _saved_by_others(before: Mapping[str, Any], now: Mapping[str, Any], transcripts: Sequence[Path],
                     after: datetime) -> bool:
    """Whether every saved default that differs between `before` and `now` is one that another pane's transcript says
    a command saved after `after`, so that pick was made there and not here."""
    changed = [(word, now.get(word)) for word in ("model", "effort") if before.get(word) != now.get(word)]
    old, new = before.get("efforts") or {}, now.get("efforts") or {}
    changed += [("effort", new.get(model)) for model in sorted({*old, *new}) if old.get(model) != new.get(model)]
    printed = [re.sub(r"\x1b\[[0-9;]*m", "", said).casefold() for transcript in transcripts
               for said in _said_since(transcript, after)
               if _says_it_set(said) and "for this session only" not in said]
    return bool(changed) and all(
        value and any(
            (f"set {word} " in text if word == "model" else word in text)
            and re.search(rf"(?<![\w-]){re.escape(str(value).split('[', 1)[0].casefold())}(?!\w)", text)
            for text in printed
        )
        for word, value in changed
    )


def _started_on(target: str, session_dir: Path, *, turn: LastTurn, transcript: Path,
                others: Callable[[], Sequence[Path]]) -> tuple[str, str, bool] | None:
    """(model, effort, default_changed) of the pane's latest launch, when it is a Claude pane Switchyard started after
    `turn` and no command in its transcript picked anything since; else None.

    `default_changed` says the account's saved default differs from what it was at that launch and no other pane's
    transcript (`others`) accounts for it: the only sign there is of an Alt+P pick, which may have been made here.

    The saved default (`resume_history.saved_picks`) is the account's, which the roles share. A pick that saves nothing and prints only to the screen -- Alt+P
    for this session only, or Alt+P of the model already saved -- cannot be told from no pick before its first turn.

    Only the latest launch counts: what an earlier one was given is not what the pane ran last."""
    from scripts.resume_history import resume_history_path, saved_picks

    ran = _parse_time(turn.at)
    if ran is None:
        return None
    for raw in _lines_backwards(resume_history_path(target, session_dir)):
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(entry, dict) or entry.get("by") != "launcher" or entry.get("event") not in STARTED_EVENTS:
            continue
        stamp = entry.get("time")
        if entry.get("cli") != "claude" or not isinstance(stamp, (int, float)):
            return None
        started = datetime.fromtimestamp(stamp, timezone.utc)
        if started <= ran or _picked_in_pane(transcript, started):
            return None
        saved, now = entry.get("saved"), saved_picks(session_dir)
        if not isinstance(saved, dict) or now is None:
            return None  # a default that cannot be compared
        changed = saved != now and not _saved_by_others(saved, now, others(), started)
        return str(entry.get("model") or ""), str(entry.get("effort") or ""), changed
    return None


def same_model(configured: str, running: str) -> bool:
    """Whether a configured name means the model a turn ran on.

    A transcript names the model itself ("claude-opus-5-5"); a configuration may
    name an alias ("opus", "opus[1m]") that Claude resolves to the newest model
    of that family, which is still the configured choice.
    """
    want = configured.split("[", 1)[0].strip().lower()
    got = running.split("[", 1)[0].strip().lower()
    if want == got:
        return True
    if want and not any(character.isdigit() for character in want):
        return want in got.split("-")
    return False


def _selected_at(config_path: Path) -> dict[str, datetime]:
    from scripts import team_launcher as launcher

    raw, _problem = launcher.read_tenant_document_no_follow(config_path, what="the project configuration")
    stamps: dict[str, datetime] = {}
    for entry in (raw or {}).get("roles") or []:
        if isinstance(entry, dict):
            when = _parse_time(entry.get(SELECTED_AT_KEY)) if entry.get(SELECTED_AT_KEY) else None
            if when is not None:
                stamps[str(entry.get("role") or "")] = when
    return stamps


def _moved(config_path: Path) -> dict[str, tuple[str, str, datetime]]:
    """Each role an upgrade moved off a retired default: (the retired model, target or '', when)."""
    from scripts import team_launcher as launcher

    raw, _problem = launcher.read_tenant_document_no_follow(config_path, what="the project configuration")
    moved: dict[str, tuple[str, str, datetime]] = {}
    for entry in (raw or {}).get("roles") or []:
        record = entry.get(ROLE_MOVED_KEY) if isinstance(entry, dict) else None
        if isinstance(record, dict) and isinstance(record.get("from"), str):
            when = _parse_time(record.get("at"))
            if when is not None:
                target = record.get("to") if isinstance(record.get("to"), str) else ""
                moved[str(entry.get("role") or "")] = (record["from"], target, when)
    return moved


def role_model_drift(
    config: ProjectConfig,
    *,
    config_path: Path,
    roles: Sequence[RoleConfig] | None = None,
    moving: Mapping[str, tuple[str, str]] | None = None,
    board_opener: Callable[[str], Any] | None = None,
    unverified: list[RoleDrift] | None = None,
    exempt: set[str] | None = None,
    fresh_too: bool = False,
) -> list[RoleDrift]:
    """Claude roles whose own session last ran a model or effort other than the configured one.

    `moving` names roles an upgrade is about to move off a retired default, (old, new), judged as moved now.
    Models the board itself applied for a ticket's complexity (SYRD-1036) or a declared provider fallback
    (SYRD-1025, SYRD-1039) are not drift (SYRD-1118). When the board cannot be reached, ephemeral roles
    without a hand switch are appended to `unverified` (when given) instead of being treated as drift.

    A start passes over a role that begins each ticket afresh; `fresh_too` judges it too, for a restart of its pane
    in the middle of one (SYRD-1136).
    """
    from scripts import board_applied_models, team_launcher as launcher
    from scripts.provider_resume import claude_session_store_exists

    stamps = _selected_at(config_path)
    now = datetime.now(timezone.utc)
    moved = {**_moved(config_path), **{name: (old, new, now) for name, (old, new) in (moving or {}).items()}}
    drifts: list[RoleDrift] = []
    cached_board: list[board_applied_models.BoardModelState] = []

    def get_board() -> board_applied_models.BoardModelState:
        if not cached_board:
            cached_board.append(board_applied_models.fetch_board_model_state(config, opener=board_opener))
        return cached_board[0]

    def transcript_of(role: RoleConfig) -> Path | None:
        session_dir = launcher.role_session_dir(config, role)
        session_id = launcher.session_id_for_role(role, session_dir)
        if not session_id:
            return None
        found, location = claude_session_store_exists(
            role, session_id, session_dir=session_dir, record=launcher._session_record_for_role(role, session_dir)
        )
        return Path(location) if found else None

    for role in config.roles if roles is None else roles:
        if launcher._role_cli_name(role) != "claude" or (
                launcher._uses_fresh_session_per_ticket(role) and not fresh_too):
            continue
        configured_model, configured_effort = (role.model or "").strip(), (role.effort or "").strip()
        # Nothing on the command line, so the provider's own choice already stands.
        if not configured_model and not configured_effort:
            continue
        session_dir = launcher.role_session_dir(config, role)
        transcript = transcript_of(role)
        turn = last_turn(transcript, after=stamps.get(role.role)) if transcript else None
        if turn is None:
            continue
        model_differs = bool(configured_model) and not same_model(configured_model, turn.model)
        # A role an upgrade moved off a retired default whose process from before still runs it takes the
        # replacement at its next restart -- until it has run the replacement since, after which the retired
        # model is a pick like any other (SYRD-886). Older move records without `to` also match prior retired-default
        # targets (e.g. SYRD-886's move from Opus 5 to Opus 5.5) so a later default bump never blocks them (SYRD-1042).
        if model_differs and role.role in moved:
            old, target, at = moved[role.role]
            if target:
                matches_move = configured_model == target
            else:
                matches_move = configured_model in (
                    launcher.runtime_catalog.retired_default_replacement("claude", old),
                    *launcher.runtime_catalog.PRIOR_RETIRED_DEFAULT_TARGETS.get("claude", ()),
                )
            model_differs = not (
                turn.model == old
                and matches_move
                and not ran_since(transcript, configured_model, at)
            )
        effort_differs = bool(configured_effort and turn.effort) and configured_effort != turn.effort
        default_changed = False
        started: tuple[str, str, bool] | None = None
        if model_differs or effort_differs:
            def others() -> list[Path]:  # this role's own says nothing by then: a pick there has already held it
                return [path for other in config.roles
                        if launcher._role_cli_name(other) == "claude" and (path := transcript_of(other)) is not None]

            started = _started_on(role.target, session_dir, turn=turn, transcript=transcript, others=others)
            if started is not None:  # the pane already runs what that launch gave it (SYRD-1094)
                left_model = model_differs and not (started[0] and same_model(configured_model, started[0]))
                left_effort = effort_differs and configured_effort != started[1]
                if not started[2]:
                    model_differs, effort_differs = left_model, left_effort
                else:  # the launch would have settled it, but for the changed default
                    default_changed = not (left_model or left_effort)
        if model_differs or effort_differs:
            # SYRD-1118: a model the board itself applied for a ticket's complexity, model tries, or a declared
            # provider fallback is not drift; a hand switch in the pane still is. When the board is down (or
            # cannot answer its complexity mappings), an ephemeral role without a hand switch does not stop a start.
            drift_item = RoleDrift(role.role, configured_model, configured_effort, turn, model_differs,
                                   effort_differs, default_changed)
            if not default_changed and (board_applied_models.role_is_ephemeral(role) or bool(getattr(config, "board_url", ""))):
                running_model = (started[0] if started is not None and not started[2] and started[0] else turn.model)
                running_effort = (started[1] if started is not None and not started[2] and started[1] else turn.effort)
                hand_switched, launched_on_running = _launch_assessment(
                    role.target, session_dir, turn=turn, transcript=transcript, after_selected=stamps.get(role.role),
                    running_model=running_model, running_effort=running_effort, model_differs=model_differs,
                    effort_differs=effort_differs, others=others,
                )
                if not hand_switched:
                    board = get_board()
                    if board.reachable and board_applied_models.matches_board_applied_model(
                        role, configured_model=configured_model, configured_effort=configured_effort,
                        running_model=running_model, running_effort=running_effort, model_differs=model_differs,
                        effort_differs=effort_differs, session_dir=session_dir, board=board, same_model=same_model,
                        launched_on_running=launched_on_running,
                    ):
                        if exempt is not None:
                            exempt.add(role.role)
                        continue
                    if (
                        (not board.reachable and board_applied_models.role_is_ephemeral(role))
                        or (board.reachable and not board.complexity_reachable
                            and board_applied_models.role_is_ephemeral_implementer(role, board))
                    ):
                        if unverified is not None:
                            unverified.append(drift_item)
                        if exempt is not None:
                            exempt.add(role.role)
                        continue
            drifts.append(drift_item)
    return drifts


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def record_role_selections(
    config: ProjectConfig,
    *,
    config_path: Path,
    selections: Mapping[str, tuple[str | None, str | None]],
    now: str = "",
) -> None:
    """Write each role's chosen model and effort (None keeps the field) and when it was chosen.

    The project artifact's `role_models` and `role_efforts`, which recorded what
    `switchyard new` was given, follow where they name the role. A recorded
    choice ends a retired default's move record (SYRD-886).
    """
    from scripts import team_launcher as launcher

    when = now or _now()
    owner = config.run_as_user or ""
    raw, problem = launcher.read_tenant_document_no_follow(config_path, what=f"{config.project}'s configuration")
    if raw is None:
        raise SystemExit(f"switchyard: {problem}. Nothing was changed.")
    entries = {str(entry.get("role")): entry for entry in raw.get("roles") or [] if isinstance(entry, dict)}
    missing = sorted(set(selections) - set(entries))
    if missing:
        raise SystemExit(f"switchyard: {config_path} has no role {', '.join(missing)}. Nothing was changed.")
    for role_name, (model, effort) in selections.items():
        for key, value in (("model", model), ("effort", effort)):
            if value is not None:
                entries[role_name].pop(key, None)
                if value:
                    entries[role_name][key] = value
        entries[role_name][SELECTED_AT_KEY] = when
        entries[role_name].pop(ROLE_MOVED_KEY, None)
    launcher._write_json_atomic(config_path, raw, owner_user=owner)
    artifact_path = config_path.parent.parent / f"{config.project}.project.json"
    artifact, _problem = (
        launcher.read_tenant_document_no_follow(artifact_path, what=f"{config.project}'s project artifact")
        if artifact_path.is_file() else (None, "")
    )
    project = (artifact or {}).get("project")
    if not isinstance(project, dict):
        return
    changed = False
    for role_name, chosen in selections.items():
        for index, key in enumerate(("role_models", "role_efforts")):
            table = project.get(key)
            if isinstance(table, dict) and role_name in table and chosen[index] is not None:
                table[role_name] = chosen[index]
                changed = True
    if changed:
        launcher._write_json_atomic(artifact_path, artifact, owner_user=owner)


def _typed(project: str, command: str) -> tuple[str, str]:
    """`command` as it is typed where it works, and where that is: a project in its own VM is changed from the host
    through `switchyard vm`, since the plain command there does not act on it (SYRD-1085, SYRD-1094)."""
    from scripts import vm_placement

    where = vm_placement.on_the_host(project)
    return (f"switchyard vm {project} -- sudo {command}" if where else command), where


def _remedy(project: str, prefix: str, drifts: Sequence[RoleDrift] = ()) -> list[str]:
    """What to type, where it works (`_typed`)."""
    command, where = _typed(project, f"switchyard reconcile-role-models {project}")
    lines = [
        f"{prefix}   keep what each one ran last{where}: {command} --keep running",
        f"{prefix}   or put each back on its configuration{where}: {command} --keep configured",
        # A pick that has had no turn is in neither: `running` is what the last turn ran (SYRD-1136).
        f"{prefix}   or keep a model picked since a role's last turn{where}: {command} --role "
        f"{drifts[0].role if len(drifts) == 1 else '<role>'} --model <model>",
    ]
    changed = [drift.role for drift in drifts if drift.default_changed]
    if changed:
        named = " ".join(f"--role {role}" for role in changed)
        lines.append(f"{prefix}   where only the saved default changed ({', '.join(changed)}) and nobody picked a model "
                     f"there, go on with the configuration{where}: {command} {named} --keep configured")
    return lines


def _note_unverified(
    project: str,
    prefix: str,
    unverified: Sequence[RoleDrift],
    print_func: Callable[[str], None],
) -> None:
    """Report ephemeral roles whose model differed when the board could not say which models it applies (SYRD-1118)."""
    for note in unverified:
        print_func(
            f"{prefix} {note.describe()}; {project}'s board could not say which models it applies, "
            f"and {note.role} is ephemeral, so going on with the saved model"
        )


def check_start_command(
    config: ProjectConfig,
    *,
    config_path: Path,
    print_func: Callable[[str], None] = print,
    board_opener: Callable[[str], Any] | None = None,
) -> int:
    """`switchyard start <project> --check`: whether a start after a stop would be refused over a role's model. It
    changes nothing; what stops a tenant to start it again asks first (SYRD-1094).

    Every role counts, running or not: after the stop none runs."""
    unverified: list[RoleDrift] = []
    drifts = role_model_drift(config, config_path=config_path, board_opener=board_opener, unverified=unverified)
    _note_unverified(config.project, "switchyard:", unverified, print_func)
    if not drifts:
        return 0
    for drift in drifts:
        print_func(f"switchyard: {drift.describe()}")
    print_func(f"switchyard: nothing was stopped: {config.project} would not start again, because the flags would "
               "replace what those roles chose. Say which each keeps, then run this again:")
    for line in _remedy(config.project, "switchyard:", drifts):
        print_func(line)
    return START_REFUSED


def refuse_restart_on_another_model(
    config: ProjectConfig,
    *,
    config_path: Path,
    mode: str,
    runner: Callable[..., subprocess.CompletedProcess[Any]],
    print_func: Callable[[str], None] = print,
    board_opener: Callable[[str], Any] | None = None,
) -> bool:
    """Whether a launch must stop because a role it would (re)start last ran on another model.

    `start` restarts only the roles that are down, so a running role keeps
    whatever it runs; `reload` restarts them all.
    """
    from scripts import team_launcher as launcher

    if mode == "attach":
        return False
    unverified: list[RoleDrift] = []
    drifts = role_model_drift(config, config_path=config_path, board_opener=board_opener, unverified=unverified)
    if (drifts or unverified) and mode != "reload":
        running = {role.role for role in launcher._running_project_roles(config, runner=runner)}
        drifts = [drift for drift in drifts if drift.role not in running]
        unverified = [note for note in unverified if note.role not in running]
    _note_unverified(config.project, "team-launcher:", unverified, print_func)
    if not drifts:
        return False
    for drift in drifts:
        print_func(f"team-launcher: not restarting {drift.describe()}")
    print_func(
        f"team-launcher: refusing to launch {config.project}: the flags would replace what "
        "those roles chose. Nothing was started. Say which each keeps:"
    )
    for line in _remedy(config.project, "team-launcher:", drifts):
        print_func(line)
    return True


def _role_selections(config_path: Path) -> dict[str, tuple[str, str, str]]:
    from scripts import team_launcher as launcher

    raw, _problem = launcher.read_tenant_document_no_follow(config_path, what="the project configuration")
    selections: dict[str, tuple[str, str, str]] = {}
    for entry in (raw or {}).get("roles") or []:
        if isinstance(entry, dict):
            cli = entry.get("cli")
            selections[str(entry.get("role") or "")] = (
                str(cli[0]) if isinstance(cli, list) and cli else "",
                str(entry.get("model") or ""),
                str(entry.get("effort") or ""),
            )
    return selections


def _tenant_retired_state(config_path: Path) -> tuple[dict[str, Any], int, dict[str, Any] | None, Path]:
    """The configuration, its artifact's catalog version (0 for none), the artifact, and its path."""
    from scripts import team_launcher as launcher

    raw, problem = launcher.read_tenant_document_no_follow(config_path, what="the project configuration")
    if raw is None:
        raise SystemExit(f"switchyard: {problem}. Nothing was changed.")
    artifact_path = config_path.parent.parent / f"{raw.get('project')}.project.json"
    artifact, _problem = (launcher.read_tenant_document_no_follow(artifact_path, what="the project artifact")
                          if artifact_path.is_file() else (None, ""))
    project = (artifact or {}).get("project")
    version = project.get("catalog_version") if isinstance(project, dict) else 0
    return raw, version if isinstance(version, int) and not isinstance(version, bool) else 0, artifact, artifact_path


def retired_default_moves(config_path: Path) -> dict[str, tuple[str, str]]:
    """Each active or disabled (`retired_workflow_roles`) role on a retired model or a stale retired default, and the
    model that replaced it (SYRD-886, SYRD-1034).

    Two distinct cases:
    - **Retired model** (`RETIRED_MODELS`): superseded outright, never selectable again. Moves even when chosen
      explicitly (`model_selected_at`), at a current catalog version (`RETIRED_DEFAULT_SINCE_CATALOG` does not
      exempt it), after an earlier upgrade marked `TENANT_MOVED_KEY`, or when saved disabled in
      `retired_workflow_roles` (so re-enabling the role brings it back on the replacement, never on the retired model).
    - **Retired default** (`RETIRED_DEFAULT_MODELS`, not in `RETIRED_MODELS`): stays selectable explicitly, and
      moves only when stale -- made before `RETIRED_DEFAULT_SINCE_CATALOG`, no upgrade has moved this tenant off
      it before (`TENANT_MOVED_KEY`), and nothing recorded it as the role's choice (`model_selected_at`).
    """
    from scripts import team_launcher as launcher

    catalog = launcher.runtime_catalog
    raw, version, _artifact, _path = _tenant_retired_state(config_path)
    done = raw.get(TENANT_MOVED_KEY)
    done = set(done) if isinstance(done, list) else set()
    moves: dict[str, tuple[str, str]] = {}
    for entry in raw.get("roles") or []:
        if not isinstance(entry, dict):
            continue
        cli = entry.get("cli")
        runtime = str(cli[0]) if isinstance(cli, list) and cli else ""
        model = str(entry.get("model") or "").strip()
        retired = catalog.retired_model_replacement(runtime, model)
        if retired:
            moves[str(entry.get("role") or "")] = (model, retired)
            continue
        if entry.get(SELECTED_AT_KEY):
            continue
        replacement = catalog.retired_default_replacement(runtime, model)
        if replacement and model not in done and version < catalog.RETIRED_DEFAULT_SINCE_CATALOG.get(model, 0):
            moves[str(entry.get("role") or "")] = (model, replacement)
    retired_roles = raw.get("retired_workflow_roles")
    if isinstance(retired_roles, dict):
        for role_name, entry in retired_roles.items():
            if not isinstance(entry, dict) or role_name in moves:
                continue
            cli = entry.get("cli")
            runtime = str(cli[0]) if isinstance(cli, list) and cli else ""
            model = str(entry.get("model") or "").strip()
            retired = catalog.retired_model_replacement(runtime, model)
            if retired:
                moves[str(role_name)] = (model, retired)
    return moves


def retired_fallback_moves(config_path: Path) -> list[tuple[str, str, str, str]]:
    """Each stored workflow fallback naming a retired model across the tenant's local workflow files (SYRD-1034)."""
    from scripts import team_launcher as launcher
    from scripts.ticket_board import provider_fallback

    raw, _version, artifact, _artifact_path = _tenant_retired_state(config_path)
    docs: list[Any] = [raw.get("workflow"), (artifact or {}).get("workflow")]
    for sibling, key in ((config_path.parent / "workflow.json", None), (config_path.parent / "plan.json", "workflow")):
        if sibling.is_file():
            loaded, _problem = launcher.read_tenant_document_no_follow(sibling, what=f"{sibling.name}")
            if isinstance(loaded, dict):
                docs.append(loaded if key is None else loaded.get(key))
    seen: set[tuple[str, str, str, str]] = set()
    moves: list[tuple[str, str, str, str]] = []
    for doc in docs:
        if not isinstance(doc, Mapping):
            continue
        for move in provider_fallback.retired_fallback_moves(doc):
            if move not in seen:
                seen.add(move)
                moves.append(move)
    return moves


class HeldRoleSelections(dict):
    """Each role's (cli, model, effort) before an upgrade, and the retired-model/default moves it makes once it succeeds.

    A dict, so every reader of the selections reads them as before. `moves` and `fallback_moves` are written only by
    `role_selections_after_upgrade`, after the upgrade's phases succeeded and only when `apply` (not a dry run): a
    failed upgrade leaves the tenant's configuration as it was (SYRD-886, SYRD-1034).
    """

    moves: Mapping[str, tuple[str, str]] = {}
    fallback_moves: tuple[tuple[str, str, str, str], ...] = ()
    apply: bool = False


def _held(
    config_path: Path,
    moves: Mapping[str, tuple[str, str]],
    *,
    fallback_moves: Sequence[tuple[str, str, str, str]] = (),
    apply: bool,
) -> HeldRoleSelections:
    held = HeldRoleSelections(_role_selections(config_path))
    held.moves, held.fallback_moves, held.apply = dict(moves), tuple(fallback_moves), apply
    return held


def _record_retired_moves(
    config: ProjectConfig | None,
    *,
    config_path: Path,
    moves: Mapping[str, tuple[str, str]],
    fallback_moves: Sequence[tuple[str, str, str, str]] = (),
) -> bool:
    """Move each role, disabled role (`retired_workflow_roles`), and stored workflow fallback to its replacement,
    mark the tenant moved for retired defaults, and say whether anything was written.

    `model_selected_at` is left alone: the move is nobody's choice, so turns before it still count as drift.
    Models retired outright (`RETIRED_MODELS`) are never recorded in `TENANT_MOVED_KEY`, because they are never
    exempt from moving. Both `project.role_models`, detached role blocks (`project.research`, etc.), and stored
    workflow copies (`raw["workflow"]`, `workflow.json`, `plan.json`, `artifact["workflow"]`) follow.
    """
    from scripts import runtime_projection, team_launcher as launcher
    from scripts.ticket_board import provider_fallback

    catalog = launcher.runtime_catalog
    raw, _version, artifact, artifact_path = _tenant_retired_state(config_path)
    retired_defaults = sorted(
        model
        for rt, table in catalog.RETIRED_DEFAULT_MODELS.items()
        for model in table
        if not catalog.retired_model_replacement(rt, model)
    )
    done = raw.get(TENANT_MOVED_KEY) if isinstance(raw.get(TENANT_MOVED_KEY), list) else []
    if not moves and not fallback_moves and set(retired_defaults) <= set(done):
        return False
    when = _now()
    for entry in raw.get("roles") or []:
        name = str(entry.get("role") or "") if isinstance(entry, dict) else ""
        if name in moves:
            entry["model"] = moves[name][1]
            entry[ROLE_MOVED_KEY] = {"from": moves[name][0], "to": moves[name][1], "at": when}
    retired_roles = raw.get("retired_workflow_roles")
    if isinstance(retired_roles, dict):
        for name, entry in retired_roles.items():
            if isinstance(entry, dict) and name in moves:
                old, new = moves[name]
                if str(entry.get("model") or "").strip() == old:
                    entry["model"] = new
                    entry[ROLE_MOVED_KEY] = {"from": old, "to": new, "at": when}
    recorded_fb: list[tuple[str, str, str, str]] = []
    if isinstance(raw.get("workflow"), dict):
        migrated_wf, wf_moves = provider_fallback.migrate_retired_fallbacks(raw["workflow"])
        if wf_moves:
            raw["workflow"] = migrated_wf
            recorded_fb.extend(wf_moves)
    if fallback_moves or recorded_fb:
        all_fb = list(dict.fromkeys([*recorded_fb, *fallback_moves]))
        prior_log = raw.get(FALLBACKS_MOVED_KEY)
        log = list(prior_log) if isinstance(prior_log, list) else []
        for role_name, rt, old, new in all_fb:
            log.append({"role": role_name, "runtime": rt, "from": old, "to": new, "at": when})
        raw[FALLBACKS_MOVED_KEY] = log
    raw[TENANT_MOVED_KEY] = sorted(set(done) | set(retired_defaults))
    owner = str(raw.get("run_as_user") or "") if config is None else (config.run_as_user or "")
    launcher._write_json_atomic(config_path, raw, owner_user=owner)
    for sibling, key in ((config_path.parent / "workflow.json", None), (config_path.parent / "plan.json", "workflow")):
        if not sibling.is_file():
            continue
        loaded, _problem = launcher.read_tenant_document_no_follow(sibling, what=sibling.name)
        if not isinstance(loaded, dict):
            continue
        target_wf = loaded if key is None else loaded.get(key)
        if isinstance(target_wf, dict):
            migrated_wf, wf_moves = provider_fallback.migrate_retired_fallbacks(target_wf)
            if wf_moves:
                if key is None:
                    loaded = migrated_wf
                else:
                    loaded[key] = migrated_wf
                launcher._write_json_atomic(sibling, loaded, owner_user=owner)
    if isinstance(artifact, dict):
        artifact_changed = False
        project = artifact.get("project")
        if isinstance(project, dict):
            table = project.get("role_models")
            if isinstance(table, dict):
                for name, (old, new) in moves.items():
                    if table.get(name) == old:
                        table[name] = new
                        artifact_changed = True
            for name, (old, new) in moves.items():
                block_spec = runtime_projection.ARTIFACT_ROLE_BLOCKS.get(name)
                if block_spec is None:
                    continue
                block_key, marker_key, marker_value = block_spec
                block = project.get(block_key)
                if isinstance(block, dict) and block.get(marker_key) == marker_value and block.get("model") == old:
                    block["model"] = new
                    artifact_changed = True
        if isinstance(artifact.get("workflow"), dict):
            migrated_wf, wf_moves = provider_fallback.migrate_retired_fallbacks(artifact["workflow"])
            if wf_moves:
                artifact["workflow"] = migrated_wf
                artifact_changed = True
        if artifact_changed:
            launcher._write_json_atomic(artifact_path, artifact, owner_user=owner)
    return True


def _is_retired_model(model: str) -> bool:
    from scripts import team_launcher as launcher

    return any(model in table for table in launcher.runtime_catalog.RETIRED_MODELS.values())


def _move_text(project: str, role_name: str, old: str, new: str) -> str:
    kind = "a retired model" if _is_retired_model(old) else "a retired default"
    return (f"{project}'s {role_name} from {old}, {kind}, to {new}; its effort, runtime and conversation "
            "stay as they are, and nothing restarts it for this")


def _fallback_move_text(project: str, role_name: str, runtime: str, old: str, new: str) -> str:
    return f"{project}'s {role_name} fallback ({runtime}) from {old}, a retired model, to {new}"


def hold_role_selections_for_upgrade(
    config: ProjectConfig,
    *,
    config_path: Path,
    keep: str = "",
    dry_run: bool = False,
    print_func: Callable[[str], None] = print,
    board_opener: Callable[[str], Any] | None = None,
) -> dict[str, tuple[str, str, str]] | None:
    """Before an upgrade changes anything: settle any drift, then each role's (cli, model, effort).

    None means the upgrade must not go on. A drift with nothing said about it
    is refused, because every later phase that restarts a role would settle it
    by putting the configured model back.

    A role on a stale retired default is judged as if already on its
    replacement. The selections returned carry the moves, which
    `role_selections_after_upgrade` writes once the upgrade has succeeded; the
    tenant is then marked so it never moves again (SYRD-886). The dry run, and a
    refusal, list what would move.
    """
    moves = retired_default_moves(config_path)
    fallback_moves = retired_fallback_moves(config_path)
    judged = replace(config, roles=tuple(
        replace(role, model=moves[role.role][1]) if role.role in moves else role for role in config.roles))
    unverified: list[RoleDrift] = []
    drifts = role_model_drift(judged, config_path=config_path, moving=moves, board_opener=board_opener,
                              unverified=unverified)
    _note_unverified(config.project, "switchyard:", unverified, print_func)
    refused = bool(drifts and not keep)
    if dry_run or refused:
        for role_name, (old, new) in moves.items():
            print_func(f"switchyard: would move {_move_text(config.project, role_name, old, new)}")
        for role_name, rt, old, new in fallback_moves:
            print_func(f"switchyard: would move {_fallback_move_text(config.project, role_name, rt, old, new)}")
    for drift in drifts:
        print_func(f"switchyard: {drift.describe()}")
    if drifts and not keep:
        if dry_run:
            print_func(
                f"switchyard: an upgrade of {config.project} would refuse here: restarting those roles "
                "would replace what they chose. Name which each keeps with --role-models running|configured."
            )
            return _held(config_path, moves, fallback_moves=fallback_moves, apply=False)
        print_func(
            f"switchyard: refusing to upgrade {config.project}: restarting those roles would replace "
            "what they chose. Nothing was stopped or written. Re-run with --role-models running to keep "
            "what each ran last, or --role-models configured to keep the configuration, or first:"
        )
        for line in _remedy(config.project, "switchyard:", drifts):
            print_func(line)
        return None
    if drifts:
        # Keeping the configuration of a role about to move keeps what it moves to: the retired default is no choice.
        selections = {
            drift.role: drift.running_selection() if keep == KEEP_RUNNING
            else ((moves[drift.role][1], None) if drift.role in moves else (None, None))
            for drift in drifts
        }
        verb = "would record" if dry_run else "recorded"
        for role_name, (model, effort) in selections.items():
            kept = " and ".join(f"{name} {value}" for name, value in (("model", model), ("effort", effort)) if value)
            print_func(f"switchyard: {verb} {role_name}'s {kept or 'configured model and effort'} as its choice")
        if not dry_run:
            record_role_selections(judged, config_path=config_path, selections=selections)
    return _held(config_path, moves, fallback_moves=fallback_moves, apply=not dry_run)


def role_selections_after_upgrade(
    before: Mapping[str, tuple[str, str, str]],
    *,
    config_path: Path,
    code: int,
    print_func: Callable[[str], None] = print,
) -> int:
    """The upgrade's exit code, or 1 when its phases changed a role's model or effort.

    A role whose runtime changed was asked to: the model belongs to the runtime.
    """
    changed = 0
    for role_name, (cli, model, effort) in _role_selections(config_path).items():
        was = before.get(role_name)
        if was is None or was[0] != cli:
            continue
        for name, old, new in (("model", was[1], model), ("effort", was[2], effort)):
            if old != new:
                changed += 1
                print_func(
                    f"switchyard: the upgrade changed {role_name}'s {name} from {old or 'unset'} to "
                    f"{new or 'unset'}, which nothing asked it to do"
                )
    result = 1 if changed else code
    # Only now, after every phase succeeded: a failed upgrade leaves the configuration as it was (SYRD-886).
    if isinstance(before, HeldRoleSelections) and before.apply:
        moves = retired_default_moves(config_path) if result == 0 else before.moves
        fallback_moves = retired_fallback_moves(config_path) if result == 0 else list(before.fallback_moves)
        project = str(_tenant_retired_state(config_path)[0].get("project") or config_path.stem)
        if result == 0:
            _record_retired_moves(None, config_path=config_path, moves=moves, fallback_moves=fallback_moves)
        for role_name, (old, new) in moves.items():
            print_func(f"switchyard: {'moved' if result == 0 else 'did not move'} "
                       f"{_move_text(project, role_name, old, new)}"
                       + ("" if result == 0 else ": the upgrade did not succeed, so the next one moves it"))
        for role_name, rt, old, new in fallback_moves:
            print_func(f"switchyard: {'moved' if result == 0 else 'did not move'} "
                       f"{_fallback_move_text(project, role_name, rt, old, new)}"
                       + ("" if result == 0 else ": the upgrade did not succeed, so the next one moves it"))
    return result


def reconcile_role_models_command(
    config: ProjectConfig,
    *,
    config_path: Path,
    roles: Sequence[str] = (),
    keep: str = KEEP_RUNNING,
    model: str | None = None,
    dry_run: bool = False,
    runner: Callable[..., subprocess.CompletedProcess[Any]] = subprocess.run,
    print_func: Callable[[str], None] = print,
    board_opener: Callable[[str], Any] | None = None,
) -> int:
    """Record which model each role keeps, and restart only the live roles not running it.

    `--keep running` records what each drifted role's session last ran;
    `--keep configured` records the configuration as chosen; `--model` names a
    model for the named roles outright. A restart is the ordinary reload, which
    resumes the recorded conversation. A role that is down takes the choice at
    its next start, and a busy one is left running and named.
    """
    from scripts import team_launcher as launcher
    from scripts import role_runtime
    from scripts.model_validation import _validate_model_identifier

    known = {role.role: role for role in config.roles}
    unknown = sorted(set(roles) - set(known))
    if unknown:
        raise SystemExit(f"switchyard: {config.project} has no role {', '.join(unknown)}. Nothing was changed.")
    if keep not in KEEP_CHOICES:
        raise SystemExit(f"switchyard: --keep takes {' or '.join(KEEP_CHOICES)}. Nothing was changed.")
    targets = [known[name] for name in roles] if roles else list(config.roles)
    if model is not None:
        if not roles:
            raise SystemExit("switchyard: --model names a model for the roles given with --role. Nothing was changed.")
        try:
            model = _validate_model_identifier(model)
        except ValueError as exc:
            raise SystemExit(f"switchyard: --model {model!r}: {exc}. Nothing was changed.") from exc
        for target in targets:
            refusal = launcher.runtime_catalog.retired_model_refusal(launcher._role_cli_name(target), model)
            if refusal:
                raise SystemExit(f"switchyard: --model {refusal}. Nothing was changed.")
        selections: dict[str, tuple[str | None, str | None]] = {role.role: (model, None) for role in targets}
    else:
        unverified: list[RoleDrift] = []
        exempt: set[str] = set()
        drifts = role_model_drift(config, config_path=config_path, roles=targets, board_opener=board_opener,
                                  unverified=unverified, exempt=exempt)
        _note_unverified(config.project, "switchyard:", unverified, print_func)
        for drift in drifts:
            print_func(f"switchyard: {drift.describe()}")
        selections = {
            drift.role: drift.running_selection() if keep == KEEP_RUNNING else (None, None) for drift in drifts
        }
    # SYRD-1092, SYRD-1180: what it records is a choice, the running model's included.
    from scripts import training_accounts
    from scripts.ticket_board import model_policy

    refused = model_policy.violations(model_policy.read_policy(config.project), [
        model_policy.Choice(
            launcher._role_cli_name(known[name]), chosen_model, where=f"role {name}",
            local=getattr(known[name], "hermes_local", None) is not None,
            accounts=training_accounts.of_role(config, known[name]),
            endpoint=str((getattr(known[name], "env", None) or {}).get("SWITCHYARD_GLM_ENDPOINT") or ""))
        for name, (chosen_model, _effort) in selections.items() if chosen_model
    ])
    if refused:
        raise SystemExit(f"switchyard: {'; '.join(refused)}. Nothing was changed.")
    for role_name, chosen in selections.items():
        kept = " and ".join(f"{name} {value}" for name, value in zip(("model", "effort"), chosen) if value)
        print_func(f"switchyard: {'would record' if dry_run else 'recorded'} {role_name}'s "
                   f"{kept or 'configured model and effort'} as its choice")
    if selections and not dry_run:
        record_role_selections(config, config_path=config_path, selections=selections)
        config = launcher.load_project_config(config.project, config_path)
    pane_state_dir = launcher.default_pane_state_dir_for_user(
        config.run_as_user or launcher.current_user_name(), project=config.project
    )
    from scripts import board_applied_models

    named = {target.role for target in targets}
    restarted = would_restart = failed = 0
    left_alone: set[str] = set()
    board_cache: list[board_applied_models.BoardModelState] = []
    if model is not None:
        exempt = set()

    def get_board() -> board_applied_models.BoardModelState:
        if not board_cache:
            board_cache.append(board_applied_models.fetch_board_model_state(config, opener=board_opener))
        return board_cache[0]

    for role in (role for role in config.roles if role.role in named):
        # What it runs from now on: a dry run has recorded nothing yet.
        wanted = selections.get(role.role, (None, None))[0] or role.model
        if not wanted:
            continue
        role_runner = launcher.role_process_runner_for(config, role, runner=runner)
        alive = role_runner(launcher.tmux_has_session_args(role), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if alive.returncode != 0:
            continue
        session_dir = launcher.role_session_dir(config, role)
        live = launcher.live_model_for_role(role, session_dir=session_dir, runner=role_runner)
        # A session that chose another model in the provider keeps it until it restarts.
        back_to_configured = role.role in selections and keep == KEEP_CONFIGURED and model is None
        if (same_model(wanted, live) if live else role.role not in selections) and not back_to_configured:
            continue
        # SYRD-1118: without --model, do not reload the live pane of an ephemeral role with no selection;
        # the board starts it on its ticket's model or fallback, and the saved configuration is untouched.
        if (
            model is None
            and role.role not in selections
            and (
                role.role in exempt
                or board_applied_models.role_is_ephemeral(role)
                or (bool(getattr(config, "board_url", "")) and board_applied_models.role_is_ephemeral(role, get_board()))
            )
        ):
            left_alone.add(role.role)
            continue
        if dry_run:
            would_restart += 1
            print_func(
                f"switchyard: would restart {role.role} on {wanted}; "
                "its recorded conversation resumes where it still exists"
            )
            continue
        if role_runtime._is_busy(role, pane_state_dir=pane_state_dir, runner=role_runner):
            print_func(
                f"switchyard: {role.role} is busy, so it was left running; it takes {wanted} at its next "
                "restart, or run this again when it is idle"
            )
            continue
        result = launcher.ensure_visible_role_session_for_viewer(
            role, mode="reload", session_dir=session_dir, pane_state_dir=pane_state_dir,
            bin_user=config.run_as_user, runner=role_runner,
        )
        now_running = (
            launcher.live_model_for_role(role, session_dir=session_dir, runner=role_runner) if result == 0 else ""
        )
        if result != 0 or not same_model(wanted, now_running):
            failed += 1
            print_func(
                f"switchyard: {role.role} did not come back on {wanted} "
                f"(exit {result}, running {now_running or 'nothing'})"
            )
            continue
        restarted += 1
        print_func(
            f"switchyard: restarted {role.role} on {now_running}; "
            "its recorded conversation resumes where it still exists"
        )
    if not (selections or restarted or would_restart or failed):
        if left_alone:
            names = ", ".join(sorted(left_alone))
            print_func(
                f"switchyard: nothing to reconcile for {config.project} "
                f"(left {names} running on its board-applied model)"
            )
        elif exempt:
            print_func(f"switchyard: nothing to reconcile for {config.project}")
        else:
            print_func(
                f"switchyard: every named role of {config.project} ran its configured model last; nothing to reconcile"
            )
    return 1 if failed else 0
