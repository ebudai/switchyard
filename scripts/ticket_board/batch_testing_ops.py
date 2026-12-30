"""The record of test batches: the Director's commands, and what everybody can read of it (SYRD-1221).

* `batch-start`, `batch-failure`, `batch-judge` and `batch-result` on `ticket-board-write` write the record. The
  database admits the Director, and each write is of one part: the run (a batch, its failures, its result) or the
  judgment of a failure (`ticket_board.test_batch_writer`), which a project's Detective may write too
  (`batch_detective`, SYRD-1231). `batch-ticket` files the ticket for one cause: the board finds the ticket behind the
  commit and gives the repair to its implementer, before what else waits there. On a project that declares its test command the listener writes the run (`batch_runs`, SYRD-1230), and
  `batch-run` asks it for one: also before a release, or of a named commit.
* `ticket-board-read batches`, from `GET /api/test-batches`, shows it. `line` is the one line `ticket-board-read
  director` begins with while a batch is due, running, to be judged or failed.

A batch covers the finished tickets no passed batch covers. One whose commit comes after the batch's own commit was not
in what is tested, so it is left out, named in the answer, and counts for the next batch. The board service can tell
from its copy of the repository; a ticket it cannot tell of is covered.

A batch passes with a failure that is the fault of the product or a test only when it is a known one that is not the
batch's own (SYRD-1265, `ticket_board.finish_test_batch`). What only git knows of that the service says to the database
(`_git_facts`); what it cannot tell counts against passing.
"""

from __future__ import annotations

import argparse
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

try:
    from . import review_trials, ticket_complexity
    from .batch_detective import ROLE as DETECTIVE
except ImportError:  # pragma: no cover - `python write_cli.py` runs outside the package
    import review_trials  # type: ignore[no-redef]
    import ticket_complexity  # type: ignore[no-redef]
    from batch_detective import ROLE as DETECTIVE  # type: ignore[no-redef]

OPERATION = "test_batch"
OPERATIONS = frozenset({OPERATION})
PATH = "/api/test-batches"
#: The write command, as argparse gives it -> what it asks for, and the fields it takes.
COMMANDS = {"batch_run": "run", "batch_start": "start", "batch_failure": "failure", "batch_judge": "judge",
            "batch_ticket": "ticket", "batch_result": "result"}
FIELDS = {"run": ("commit", "reason"), "start": ("commit", "reason"), "failure": ("batch", "suite", "runs", "by_chance", "blamed", "log"),
          "judge": ("batch", "suite", "fault", "commit", "by_chance", "ticket", "note"),
          "ticket": ("batch", "suites", "title", "body", "caused_by", "undo", "complexity", "complexity_reason"),
          "result": ("batch", "state", "note", "log")}
REASONS = ("due", "no-work", "release", "by-hand")
#: How a batch's reason reads, where its name does not say it (SYRD-1244).
REASON_WORDS = {"no_work": "nothing left to work on"}
OUTCOMES = ("red", "green", "none")
FAULTS = ("product", "test", "surroundings")
RESULTS = ("passed", "to-judge", "failed")
#: What the program that ran the batch says of a failure it left over (SYRD-1230).
FINDINGS = {"red_before": "red on the base too", "no_result": "came to no result, twice", "not_run": "not run"}
COMMIT = re.compile(r"[0-9A-Fa-f]{7,40}")
TICKET = re.compile(r"[A-Za-z][A-Za-z0-9]*-[0-9]+")


def _result(row: Any) -> Any:
    value = next(iter(row.values())) if isinstance(row, dict) else row[0]
    return json.loads(value) if isinstance(value, (str, bytes, bytearray)) else value


def _commit(app: Any, value: Any, what: str, *also: str) -> str | None:
    """The whole commit where the board's copy of the repository knows it, so that one commit always reads the same."""
    if value in (None, "") or value in also:
        return value or None
    if not isinstance(value, str) or not COMMIT.fullmatch(value):
        raise ValueError(f"{what} is a 7-40 character hex commit" + (f", {' or '.join(also)}" if also else ""))
    return (app._resolve_known_commit(value)[0] or value).lower()


def _choice(value: Any, what: str, choices: tuple[str, ...]) -> str | None:
    if value in (None, ""):
        return None
    if value not in choices:
        raise ValueError(f"{what} is {', '.join(choices[:-1])} or {choices[-1]}")
    return value.replace("-", "_")


def _text(payload: dict[str, Any], key: str) -> str:
    value = payload.get(key)
    if value is not None and not isinstance(value, str):
        raise ValueError(f"{key} is text")
    return (value or "").strip()


def perform(app: Any, operation: str, payload: dict[str, Any], *, caller_role: str,
            ticket_id: str | None = None) -> dict[str, Any]:
    from . import batch_runs

    action = payload.get("do")
    if ticket_id is not None or action not in FIELDS:
        raise ValueError(f"{operation} is the project's, and does one of {', '.join(FIELDS)}")
    unknown = set(payload) - {"do", *FIELDS[action]}
    if unknown:
        raise ValueError(f"{operation} {action} does not take {', '.join(sorted(unknown))}")
    batch, by_chance = payload.get("batch"), payload.get("by_chance")
    if batch is not None and type(batch) is not int:
        raise ValueError("batch is a batch's number")
    if by_chance is not None and type(by_chance) is not bool:
        raise ValueError("by_chance is true or false")
    left_out: list[str] = []
    if action == "run":
        return _ask(app, payload, caller_role)
    if action == "start":
        reason = _choice(payload.get("reason"), "reason", REASONS)
        if not _text(payload, "commit"):
            raise ValueError("a batch is started on a commit")
        commit = app._validate_commit_hash(payload["commit"]).lower()  # before the transaction: it may ask the listener
    elif action == "failure":
        runs = payload.get("runs") or []
        if not isinstance(runs, list) or any(not isinstance(run, dict) or set(run) != {"commit", "outcome"}
                                             or run["outcome"] not in OUTCOMES or not run["commit"] for run in runs):
            raise ValueError("a run is a commit and its outcome: red, green, or none when it came to no result")
        runs = [{"commit": _commit(app, run["commit"], "a run's commit"), "outcome": run["outcome"]} for run in runs]
        call = ("record_test_batch_failure(%s, %s, %s::jsonb, %s, %s, %s)", (
            batch, _suite(payload), json.dumps(runs), by_chance, _commit(app, payload.get("blamed"), "the blamed commit"),
            _text(payload, "log")))
    elif action == "judge":
        ticket = _text(payload, "ticket")
        if ticket and not TICKET.fullmatch(ticket):
            raise ValueError(f"{ticket} is no ticket id")
        call = ("judge_test_batch_failure(%s, %s, %s, %s, %s, %s, %s)", (
            batch, _suite(payload), _choice(payload.get("fault"), "fault", FAULTS),
            _commit(app, payload.get("commit"), "commit", "same", "none"), by_chance, ticket, _text(payload, "note")))
    elif action == "ticket":
        suites, cause = payload.get("suites"), _text(payload, "caused_by")
        if not isinstance(suites, list) or not suites or any(not isinstance(suite, str) for suite in suites):
            raise ValueError("a repair ticket names the suites its cause broke")
        if cause and not TICKET.fullmatch(cause):
            raise ValueError(f"{cause} is no ticket id")
        level, level_reason = payload.get("complexity"), _text(payload, "complexity_reason")
        if level is not None:
            ticket_complexity.validate_level(level)
            ticket_complexity.validate_reason(level_reason, required=True)
        elif level_reason:
            raise ValueError("complexity_reason requires complexity (1, 2, or 3)")
        filing = (batch, suites, _text(payload, "title"), _text(payload, "body"), cause, _text(payload, "undo"))
        call = ("file_test_batch_ticket(%s, %s::text[], %s, %s, %s, %s)", filing)  # takes the cause's level (SYRD-1253)
        if level is not None:
            call = ("file_test_batch_ticket(%s, %s::text[], %s, %s, %s, %s, %s, %s)", (*filing, level, level_reason))
    else:
        call = ("finish_test_batch(%s, %s, %s, %s)", (
            batch, _choice(payload.get("state"), "a batch's result", RESULTS), _text(payload, "note"), _text(payload, "log")))
    with app._pg_connect() as conn:
        with conn.transaction():
            app._pg_set_caller_role(conn, caller_role)
            if action == "start":
                before = _result(conn.execute("SELECT ticket_board.test_batch_status()").fetchone())
                rows = conn.execute("SELECT ticket_id, commit_hash FROM ticket_board.test_batch_pending('passed')").fetchall()
                pending = [tuple(row.values()) if isinstance(row, dict) else tuple(row) for row in rows]
                left_out = [ticket for ticket, at in pending
                            if batch_runs.comes_after(getattr(app, "commit_git_dirs", ()), commit, at)]
                call = ("start_test_batch(%s, %s, %s)", (commit, reason, [t for t, _ in pending if t not in left_out]))
            if action == "result":
                before = _result(conn.execute("SELECT ticket_board.test_batch_status()").fetchone())
                conn.execute("SELECT set_config('ticket_board.known_fault_commits', %s, true)",
                             (json.dumps(_git_facts(app, before["open"])),))
            number = _result(conn.execute(f"SELECT ticket_board.{call[0]}", call[1]).fetchone())
            if action == "ticket":
                filed, number = number["ticket"], number["batch"]
            answer = {"test_batch": _result(conn.execute("SELECT ticket_board.test_batch(%s)", (number,)).fetchone())}
    if action == "start":
        answer.update(replaced=(before["open"] or {}).get("id"), left_out=left_out)
    elif action == "ticket":
        answer["ticket"] = next(repair for repair in answer["test_batch"]["repairs"] if repair["ticket"] == filed)
    return answer


def _git_facts(app: Any, batch: dict[str, Any] | None) -> dict[str, list[str]]:
    """Of the open batch's failures, the commits of their Done tickets that the tested commit lacks, and the blamed commits
    the last version that passed has. Only what the account's copy of the repository shows is in either."""
    from . import batch_runs

    facts: dict[str, list[str]] = {"lacked": [], "older": []}
    dirs = getattr(app, "commit_git_dirs", ())
    for failure in (batch or {}).get("failures") or []:
        fixed, blamed = failure.get("ticket_commit"), failure.get("commit")
        if failure.get("ticket_state") == "done" and fixed and batch_runs.has_commit(dirs, batch["commit"], fixed) is False:
            facts["lacked"].append(fixed)
        if blamed and batch["base"] and batch_runs.has_commit(dirs, batch["base"], blamed):
            facts["older"].append(blamed)
    return facts


def _ask(app: Any, payload: dict[str, Any], caller_role: str) -> dict[str, Any]:
    """`batch-run`: the listener starts it on its next pass, or on the first one after a pause."""
    from . import batch_runs

    reason = _choice(payload.get("reason"), "reason", REASONS)
    commit = _text(payload, "commit")
    if commit:
        commit = app._validate_commit_hash(commit).lower()
    elif not batch_runs.main_tip(getattr(app, "commit_git_dirs", ()))[0]:
        raise ValueError("the board's copy of the repository has no main branch: name the commit with --commit")
    with app._pg_connect() as conn:
        with conn.transaction():
            app._pg_set_caller_role(conn, caller_role)
            before = _result(conn.execute("SELECT ticket_board.test_batch_status()").fetchone())
            passed = (before["last_passed"] or {}).get("commit") or ""
            if commit and passed and batch_runs.comes_after(getattr(app, "commit_git_dirs", ()), commit, passed):
                raise ValueError(f"{commit[:12]} is older than {passed[:12]}, the last one that passed: passing now, it would "
                                 "take that one's place as the version to offer")
            conn.execute("SELECT ticket_board.request_test_batch_run(%s, %s)", (commit, reason))
            after = _result(conn.execute("SELECT ticket_board.test_batch_status()").fetchone())
            paused = _result(conn.execute("SELECT EXISTS (SELECT FROM ticket_board.work_pauses WHERE ended_at IS NULL) AS paused").fetchone())
    starts = "after the resume: work is paused" if paused else "within a few seconds, or you are told why it cannot"
    if after.get("cannot"):
        starts = f"not as things are: {after['cannot']}. Put that right and it starts by itself, or run the batch yourself"
    return {"asked": after["asked"], "replaces": (before["open"] or {}).get("id"), "starts": starts}


def _suite(payload: dict[str, Any]) -> str:
    suite = _text(payload, "suite")
    if not suite or len(suite) > 300:
        raise ValueError("a failure names its suite, in at most 300 characters")
    return suite


def _judged_hold(app: Any, payload: dict[str, Any]) -> dict[str, Any] | None:
    """When a due batch waits for main to move because main's commit was already judged (SYRD-1301, SYRD-1326)."""
    from . import batch_runs

    tip = batch_runs.main_tip(getattr(app, "commit_git_dirs", ()))[0].lower()
    if not tip:
        return None
    batches = list(payload.get("batches") or ())
    if payload.get("last_passed"):
        batches.append(payload["last_passed"])
    for batch in batches:
        if (batch.get("commit") == tip and batch.get("state") in ("passed", "failed")
                and not batch.get("cut_short")):
            return {"commit": tip, "batch": batch["id"], "state": batch["state"],
                    "reason": f"main is at {_short(tip)}, already judged by batch {batch['id']} ({batch['state']})"}
    return None


def status(app: Any, _query: Any = None) -> dict[str, Any]:
    """The record, read-only; "not available" on a board older than it."""
    with app._pg_connect() as conn:
        if not _result(conn.execute("SELECT to_regprocedure('ticket_board.test_batch_status()') IS NOT NULL AS present").fetchone()):
            return {"available": False}
        payload = {"available": True, **_result(conn.execute("SELECT ticket_board.test_batch_status() AS status").fetchone())}
        if (payload.get("runs") and not payload.get("cannot") and not payload.get("asked")
                and payload.get("due") and not payload.get("open")
                and not _result(conn.execute(
                    "SELECT EXISTS (SELECT FROM ticket_board.work_pauses WHERE ended_at IS NULL) AS paused").fetchone())):
            payload["judged_hold"] = _judged_hold(app, payload)
        else:
            payload["judged_hold"] = None
        return payload


def _count(number: int, noun: str, plural: str = "") -> str:
    return f"{number} {noun if number == 1 else plural or noun + 's'}"


def _when(value: str) -> str:
    return datetime.fromisoformat(value).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%MZ")


def _reason(name: str) -> str:
    return REASON_WORDS.get(name, name.replace("_", " "))


def _short(commit: str | None) -> str:
    return (commit or "")[:12]


def _unjudged(batch: dict[str, Any]) -> int:
    return sum(1 for failure in batch["failures"] if not failure["fault"])


def _state(batch: dict[str, Any]) -> str:
    if batch["state"] == "to_judge":
        left, who = _unjudged(batch), "" if batch.get("judge") in (None, "director") else f", with the {batch['judge'].capitalize()}"
        return f"to be judged ({left} of {_count(len(batch['failures']), 'failure')} left){who}" if left \
            else f"judged, its result not recorded yet{who}"
    if batch["state"] == "passed" and batch.get("known_faults"):
        return "passed, with known faults"
    return f"replaced by batch {batch['replaced_by']}" if batch["state"] == "replaced" else batch["state"]


def _known_faults(batch: dict[str, Any]) -> str:
    """Each suite it passed with and its ticket: "a_test (PGU-7), b_test (PGU-9)"; "" for none."""
    return ", ".join(f"{fault['suite']} ({fault['ticket'] or 'no ticket'})" for fault in batch.get("known_faults") or [])


def _counted(payload: dict[str, Any], which: str = "since_started") -> list[str]:
    """The tickets a batch of main would cover: not those whose commit main does not have yet (SYRD-1244)."""
    return [ticket for ticket in payload[which] if ticket not in (payload.get("ahead") or ())]


def line(payload: dict[str, Any]) -> str:
    """The Director's one line while a batch is due, running, to be judged or failed; "" when there is nothing to say."""
    if not payload.get("available"):
        return ""
    parts, latest = [], payload["open"] or next((b for b in payload["batches"] if b["state"] != "replaced"), None)
    cannot, held = payload.get("cannot"), payload.get("judged_hold")
    if payload.get("asked"):
        parts.append(f"the one asked for cannot start: {cannot}" if cannot else "one asked for starts by itself")
    if payload["due"] and (cannot or not payload.get("asked")):
        waiting = f", waiting for main to move past {_short(held['commit'])} (batch {held['batch']} {held['state']})" if held else ""
        parts.append(f"due ({_count(len(_counted(payload)), 'ticket')} Done since the last was started"
                     + (f", {REASON_WORDS['no_work']}" if payload.get("due_reason") == "no_work" else "")
                     + f"{waiting})")
    if latest and latest["state"] != "passed":
        parts.append(f"batch {latest['id']} on {latest['commit'][:12]} {_state(latest)}")
    if not parts:
        return ""
    passed = payload["last_passed"]
    offered = "none yet" if not passed else passed["commit"][:12] + (", with known faults" if passed.get("known_faults") else "")
    return f"Test batch: {'; '.join(parts)}. Last passed: {offered} (ticket-board-read batches)"


def _known_lines(known: list[dict[str, Any]]) -> list[str]:
    """What the record says of one suite in the batches before, the latest first."""
    lines = []
    for was in known:
        broke = f", broken by {_short(was['broke'])}" if was["broke"] else ""
        ticket = f", ticket {was['ticket']} ({was['ticket_state']})" if was["ticket"] else ""
        said = f"noise: {was['noise']}" if not was["fault"] and was["noise"] else \
            f"{was['fault']} at fault{broke}{ticket}" if was["fault"] else "left over, not judged"
        lines.append(f"        batch {was['batch']} on {_short(was['commit'])}: {said}" + (" (fails now and then)" if was["by_chance"] else "")
                     + (f" -- {was['judgment']}" if was["judgment"] else ""))
    return ["      before:", *lines] if lines else ["      before: the record knows nothing of this suite"]


def _repair_lines(repairs: list[dict[str, Any]]) -> list[str]:
    lines = ["    tickets filed for it, each first in its implementer's queue:"] if repairs else []
    for repair in repairs:
        cause = f"caused by {repair['cause']}" + (f" at {_short(repair['commit'])}" if repair["commit"] else "") if repair["cause"] \
            else f"caused by {_short(repair['commit'])}, which no ticket records" if repair["commit"] else "no known cause"
        lines.append(f"      {repair['ticket']} ({repair['state']}, {repair['assignee']}): {repair['title']} -- {cause}")
        if repair["undo"]:
            # The commit it was given for (SYRD-1254), not the one the cause names now.
            given, now = repair.get("undo_commit"), repair["commit"]
            what = _short(given) if given else "the blamed commit"
            lines.append(f"        undoing {what} is recommended, for the Director to decide: {repair['undo']}")
            if given and not (now and (now.startswith(given) or given.startswith(now))):
                names = f"names {_short(now)} now" if now else "names no commit now"
                lines.append(f"        the cause {names}: the recommendation was for {what}, the earlier one")
    return lines


def _failure_lines(failure: dict[str, Any], known: list[dict[str, Any]] | None = None) -> list[str]:
    runs = ", ".join(f"{run['outcome']}@{run['commit'][:12]}" for run in failure["runs"])
    found = FINDINGS.get(failure.get("finding") or "", "")
    lines = [f"    {failure['suite']}" + (" (fails now and then)" if failure["by_chance"] else f" ({found})" if found else "")
             + (f": blamed {failure['blamed'][:12]}" if failure["blamed"] else ": no commit blamed")]
    if runs:
        lines.append(f"      runs: {runs}")
    if failure["log"]:
        lines.append(f"      log: {failure['log']}")
    if failure["fault"]:
        commit = {"confirmed": "the blamed commit is right", "none": "no commit"}.get(
            failure["commit_verdict"], f"the commit is {(failure['commit'] or '')[:12]}")
        lines.append(f"      judged by {failure['judged_by']}: {failure['fault']} at fault, {commit}, ticket "
                     f"{failure['ticket'] or 'none'}" + (f" -- {failure['judgment']}" if failure["judgment"] else ""))
    else:
        lines.append("      not judged" + (f" -- {failure['judgment']}" if failure["judgment"] else ""))
    before = failure.get("known_before")
    if before:
        lines.append(f"      known, not new: batch {before['batch']} passed with it, ticket {before['ticket'] or 'none'}")
    return lines + (_known_lines(known) if known is not None else [])


def _batch_lines(batch: dict[str, Any], *, whole: bool = True, known: dict[str, Any] | None = None) -> list[str]:
    tickets = ", ".join(ticket["id"] for ticket in batch["tickets"]) or "no ticket"
    lines = [f"  batch {batch['id']} on {batch['commit'][:12]}: {_state(batch)}; started {_when(batch['started_at'])} by "
             f"{batch['started_by']} ({_reason(batch['reason'])}), compared with "
             f"{batch['base'][:12] if batch['base'] else 'nothing'}; covers {tickets}"]
    lines += [f"    {key}: {batch[key]}" for key in ("note", "log") if batch[key]]
    if _known_faults(batch):
        lines.append(f"    passed with known faults: {_known_faults(batch)}")
    if batch["state"] == "running" and batch.get("long_about"):  # SYRD-1248: what the Director was told, whole
        lines.append(f"    runs long: {batch['long_about']}")
    if whole and batch.get("noise"):
        lines.append(f"    noise, sorted out and not left over ({len(batch['noise'])}):")
        lines += [f"      {noise.get('suite')}: {noise.get('why')}" for noise in batch["noise"]]
    if not whole:
        return lines
    lines += _repair_lines(batch.get("repairs") or [])
    return lines + [text for failure in batch["failures"]
                    for text in _failure_lines(failure, None if known is None else known.get(failure["suite"], []))]


def describe(payload: dict[str, Any]) -> str:
    """`ticket-board-read batches`."""
    if not payload.get("available"):
        return "This board keeps no record of test batches yet."
    every, passed, current = payload["every"], payload["last_passed"], payload["open"]
    lines = [f"Batch testing: on, every {_count(every, 'ticket')}" if every else
             "Batch testing: off (`ticket-board-write batch-testing on` turns it on); a batch can still be recorded"]
    if every:
        lines.append(f"Done since the last batch was started: {len(_counted(payload))} of {every}"
                     + (" -- a batch is DUE" if payload["due"] else "")
                     + (f": {REASON_WORDS['no_work']}" if payload.get("due_reason") == "no_work" else ""))
        if payload.get("ahead"):
            lines.append(f"Done, but not in main as the board's copy of the repository has it: {', '.join(payload['ahead'])}. A batch "
                         "of main leaves out what main does not have, so they count once it does")
    held = payload.get("judged_hold")
    if every or payload.get("runs"):
        lines.append("You run the batches: the project declares no test command (batch_testing.run)" if not payload.get("runs") else
                     f"A program should run the batches, and cannot: {payload['cannot']}. Until that is put right, run them yourself"
                     if payload.get("cannot") else
                     f"A program runs the batches, and waits for main to move: main is at {_short(held['commit'])}, already judged by "
                     f"batch {held['batch']} ({held['state']}). The next one starts when main moves; batch-run starts one now"
                     if held else
                     "A program runs the batches: one that is due starts by itself, and batch-run asks for one")
    asked = payload.get("asked")
    if asked:
        lines.append(f"A run was asked for by {asked['by']} ({_reason(asked['reason'])}), of "
                     f"{asked['commit'][:12] if asked['commit'] else 'main as it is then'}: "
                     + ("it cannot start, see above" if payload.get("cannot") else "it starts when work is not paused"))
    lines.append("The next batch covers, Done since the last one that passed: " + (", ".join(_counted(payload, "since_passed")) or "nothing"))
    faults = _known_faults(passed) if passed else ""
    lines.append(f"Compare it with, and offer until it passes: {passed['commit']}"
                 + (f" (passed, with known faults: {faults})" if faults else "") if passed else
                 "No batch has passed yet, so there is no base: the first complete run that passes becomes it")
    lines += ["", "Open batch:", *(_batch_lines(current, known=payload.get("known")) if current else ["  none"])]
    if passed:
        lines += ["", "Last one that passed:", *_batch_lines(passed)]
    earlier = [b for b in payload["batches"] if b["id"] not in {(current or {}).get("id"), (passed or {}).get("id")}]
    if earlier:
        lines += ["", "Other batches, the latest first:", *(text for b in earlier for text in _batch_lines(b))]
    if payload["by_chance"]:
        lines += ["", "Suites known to fail now and then:"]
        lines += [f"  {c['suite']}: {_count(c['times'], 'batch', 'batches')}, last in "
                  f"batch {c['batch']}; {(c['fault'] + ' at fault') if c['fault'] else 'not judged'}; ticket "
                  + (f"{c['ticket']} ({c['ticket_state']})" if c["ticket"] else "none") for c in payload["by_chance"]]
    return "\n".join(lines)


def _run(value: str) -> dict[str, str]:
    outcome, _, commit = value.partition("@")
    if outcome not in OUTCOMES or not COMMIT.fullmatch(commit):
        raise argparse.ArgumentTypeError(f"{value!r} is not red@<commit>, green@<commit> or none@<commit>")
    return {"commit": commit.lower(), "outcome": outcome}


def add_write_parsers(subparsers: Any, free_text: Callable[..., Any]) -> None:
    if review_trials.offered():
        _add_run_parsers(subparsers, free_text)
    if review_trials.offered() or os.environ.get("TICKET_BOARD_CALLER_ROLE", "").strip().lower() == DETECTIVE:
        _add_judgment_parsers(subparsers, free_text)


def _add_run_parsers(subparsers: Any, free_text: Callable[..., Any]) -> None:
    run = subparsers.add_parser("batch-run", help="have the project's own test batch run now, also before a release; needs the "
                                                  "test command in the workflow document. One to be judged is replaced")
    run.add_argument("--commit", default="", help="the commit to test; default: main as it is when the run starts")
    run.add_argument("--reason", choices=REASONS, default=None, help="why now; default: by-hand")
    start = subparsers.add_parser("batch-start", help="record that a test batch you run yourself runs on a commit of main; an open one is replaced")
    start.add_argument("--commit", required=True, help="the commit that is tested")
    start.add_argument("--reason", choices=REASONS, default=None, help="why now; default: due or no-work when the board said so, else by-hand")
    failure = subparsers.add_parser("batch-failure", help="record one failure the open batch left over; the same suite again "
                                                          "adds runs, and is to be judged again")
    failure.add_argument("suite", help="the suite, as the test run names it")
    _batch_option(failure)
    failure.add_argument("--run", dest="runs", action="append", type=_run, metavar="OUTCOME@COMMIT",
                         help="one run behind it: red@, green@ or none@ (no result) and its commit; repeat it for each run")
    failure.add_argument("--blamed", default="", metavar="COMMIT", help="the commit the test run says broke it")
    _chance_option(failure)
    failure.add_argument("--log", default="", metavar="PATH", help="where the logs are")


def _add_judgment_parsers(subparsers: Any, free_text: Callable[..., Any]) -> None:
    judge = subparsers.add_parser("batch-judge", help="record whose fault a failure is, whether the blamed commit is right, and "
                                                      "the ticket filed for it")
    judge.add_argument("suite", help="the suite, as the test run names it")
    _batch_option(judge)
    judge.add_argument("--fault", choices=FAULTS, default=None, help="what is at fault")
    judge.add_argument("--commit", default="", metavar="COMMIT", help="same when the blamed commit is right, else the right one, or none")
    judge.add_argument("--ticket", default="", help="a ticket there already is for it; batch-ticket files a new one")
    _chance_option(judge)
    free_text(judge, "--note", default="", help="one or two sentences")
    ticket = subparsers.add_parser("batch-ticket", help="file the ticket for one cause of what the batch left over, for one or more "
                                                        "suites judged to be broken by it; it goes to the implementer whose commit "
                                                        "broke them, before what else waits there")
    ticket.add_argument("suites", nargs="+", metavar="suite", help="a suite this cause broke, judged before (batch-judge)")
    _batch_option(ticket)
    free_text(ticket, "--title", required=True, help="the ticket's title: what is broken")
    free_text(ticket, "--body", required=True, help="what is wrong, how it shows, and what repaired means; the batch, the commit, "
                                                    "the runs and the logs are added")
    ticket.add_argument("--caused-by", default="", metavar="TICKET", help="the ticket that broke it, where no ticket records the commit")
    free_text(ticket, "--undo", default="", help="recommend to the Director to undo the commit, and say why: the break is serious and "
                                                 "its repair will take long")
    ticket.add_argument("--complexity", type=int, choices=ticket_complexity.LEVELS, default=None,
                        help="how much reasoning the repair needs, rated as the Router rates a ticket; without it, the level of the "
                             "ticket that caused it, where that one has one")
    free_text(ticket, "--complexity-reason", default="", help="one line about the repair's reasoning demand (required with --complexity)")
    result = subparsers.add_parser("batch-result", help="record the open batch's result; passed is refused while a failure is not "
                                                        "judged, or is the fault of the product or a test and not a known one: "
                                                        "red and green on the tested commit, nothing of what the batch covers "
                                                        "to blame, and a ticket that is open or whose fix is not in that commit")
    result.add_argument("state", choices=RESULTS)
    _batch_option(result)
    result.add_argument("--log", default="", metavar="PATH", help="where the logs are")
    free_text(result, "--note", default="", help="one or two sentences")


def _batch_option(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--batch", type=int, default=None, metavar="N", help="the batch's number; default: the current one, but "
                                                                                "the Detective names the one it was handed")


def _chance_option(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--by-chance", action="store_const", const=True, default=None,
                        help="it fails now and then; red and green runs of one commit say so by themselves")


def run_write(client: Any, args: argparse.Namespace, command: str) -> dict[str, Any]:
    action = COMMANDS[command]
    asked = {field: getattr(args, field) for field in FIELDS[action] if getattr(args, field) not in (None, "")}
    return client._post(f"/actions/{OPERATION}", {"do": action, **asked})
