#!/usr/bin/env python3
"""SYRD-1289: a listener round reads what was added to a transcript once, and its sweeps look at each pane once.

On syrd, rounds over 30 s spent 56% of their time reading the Director's 224 MB conversation again for each of its rounds,
21% looking at one idle pane after another for the stall digest, and 15% on two or three sweeps over the same panes.

* `Transcript`: what is kept of a transcript gives the same count as reading it whole, whatever was done to the file.
* `Sweeps`: when a look is shared and when not, and what the stall digest says of each role.
* `Round`: a production-built board, the real listener, gate and hook files, eight registered panes; only tmux and
  directorctl are stood in for.

`listener_round_waits_test.py --measure TREE [MB]` prints what one round of TREE takes, by step, with 8 roles, 3 deliveries
and a grown conversation of MB megabytes that 30 tickets share.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

MEASURED = Path(sys.argv[2]).resolve() if sys.argv[1:2] == ["--measure"] else None
ROOT = MEASURED or Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

ROLES = ("director", "main", "app", "ops", "audit", "inspector", "perf", "research")
TARGETS = {role: f"pgu-{role}:0.0" for role in ROLES}
TOLD = ("main", "app", "ops")
TICKETS_OF_ONE_TALK = 30
T0 = 1_800_000_000.0


def stamp(at: float) -> str:
    return datetime.fromtimestamp(at, timezone.utc).isoformat()


def answer(at: float | None, number: object, *, out: int = 5, model: str = "claude-opus-5-6", effort: str = "high") -> str:
    record = {"type": "assistant", "effort": effort, "message": {"id": f"m{number}" if number is not None else None, "model": model, "usage": {
        "input_tokens": 2, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 10, "output_tokens": out}}}
    return json.dumps(record if at is None else {**record, "timestamp": stamp(at)}) + "\n"


def output(at: float, size: int = 200) -> str:
    return json.dumps({"type": "user", "timestamp": stamp(at), "message": {"role": "user", "content": "x" * size}}) + "\n"


def plainly(path: Path, *, since: float | None = None, until: float | None = None, allow_untimed: bool = True) -> tuple | None:
    """(answers, output tokens, all tokens, last model, last effort) of a conversation's round, each file read whole."""
    records = []
    for file in (path, *sorted(path.with_suffix("").rglob("*.jsonl"))):
        for line in file.read_bytes().split(b"\n"):
            try:
                record = json.loads(line.decode("utf-8", "replace"))
            except ValueError:
                continue
            if isinstance(record, dict):
                records.append((file == path, record))
    dated = any("timestamp" in record for _own, record in records)
    used: dict[object, dict] = {}
    model = effort = ""
    for own, record in records:
        said, at = record["message"], datetime.fromisoformat(record["timestamp"]).timestamp() if "timestamp" in record else None
        if "usage" not in said or said["model"] == "<synthetic>":
            continue
        if since is not None or until is not None:
            if (at is None or since is not None and at < since or until is not None and at > until) if dated else not allow_untimed:
                continue
        used[said["id"] or object()] = said["usage"]
        if own:
            model, effort = said["model"], record["effort"] or effort
    if not used and not (dated and until is not None):
        return None
    total = sum(sum(usage.values()) for usage in used.values())
    return len(used), sum(usage["output_tokens"] for usage in used.values()), total, model, effort


class Transcript(unittest.TestCase):
    def setUp(self) -> None:
        from scripts.ticket_board import claude_transcript, complexity_usage

        self.kept, self.usage = claude_transcript, complexity_usage
        folder = tempfile.TemporaryDirectory(prefix="syrd1289-talk.")
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "talk.jsonl"
        self.kept._KEPT.clear()

    def count(self, **window: object) -> dict | None:
        return self.usage.parse_claude_usage(self.path, **window)

    def check(self, **window: object) -> None:
        """The count is what the files as they are now give, added up here in the plainest way."""
        counted = self.count(**window)
        self.assertEqual(None if counted is None else tuple(counted[key] for key in (
            "model_calls", "output_tokens", "total_tokens", "model", "effort")), plainly(self.path, **window), f"{window}")

    def lines_read(self, act) -> int:
        real, read = self.kept._entry, []
        with mock.patch.object(self.kept, "_entry", lambda *args: read.append(1) or real(*args)):
            act()
        return len(read)

    def test_only_what_was_added_is_read_and_once_for_all_rounds(self) -> None:
        self.path.write_text("".join(output(T0 + n) + answer(T0 + n, n) for n in range(500)))
        windows = [{"since": T0 + 10 * n, "until": T0 + 10 * n + 9.5, "allow_untimed": False} for n in range(30)]
        self.assertEqual(self.lines_read(lambda: [self.count(**one) for one in windows]), 1000)
        with self.path.open("a") as handle:
            handle.write(output(T0 + 600) + answer(T0 + 600, 600, out=7))
        self.assertEqual(self.lines_read(lambda: [self.count(**one) for one in windows]), 2)
        self.assertEqual([self.count(**one)["model_calls"] for one in windows], [10] * 30)
        last = self.count(since=T0 + 499.5)
        self.assertEqual((last["model_calls"], last["output_tokens"], last["total_tokens"]), (1, 7, 119))
        with self.path.open("a") as handle:
            handle.write(answer(T0 + 601, 601)[:-1])
        self.assertEqual(self.lines_read(lambda: [self.count(**one) for one in windows]), 1, "nor is a line without its end")

    def test_a_line_still_being_written_is_counted_once_it_is_whole(self) -> None:
        line = answer(T0 + 1, 1)
        self.path.write_text(answer(T0, 0) + line[:60])
        self.assertEqual(self.count()["model_calls"], 1)
        with self.path.open("a") as handle:
            handle.write(line[60:-1])  # all of it but its end
        self.assertEqual(self.count()["model_calls"], 2)
        with self.path.open("a") as handle:
            handle.write("\n" + answer(T0 + 2, None) + answer(T0 + 3, None))
        self.assertEqual(self.count()["model_calls"], 4, "and not twice; answers without an id are one each")
        with self.path.open("a") as handle:
            handle.write(answer(T0 + 4, None)[:-1])
        self.assertEqual(self.count()["model_calls"], 5)
        with self.path.open("a") as handle:
            handle.write("\n" + answer(T0 + 5, 5))
        self.assertEqual(self.count()["model_calls"], 6, "nor is one of those once it has its end")
        self.check()

    def test_a_last_line_that_is_cut_back_leaves_nothing_behind(self) -> None:
        """Without its end a line may yet go, and with it the only time the conversation had."""
        round_ = {"since": T0, "until": T0 + 9}
        for left in (9, 0):
            self.path.write_text(answer(None, 1) + output(T0 + 1)[:-1])
            self.assertEqual(self.count(**round_)["model_calls"], 0, "one line has a time, so the other is in no round")
            os.truncate(self.path, len(answer(None, 1)) + left)
            self.assertEqual(self.count(**round_)["model_calls"], 1)
            self.check(**round_)

    def test_lines_without_a_time_count_in_no_round_unless_asked_for(self) -> None:
        round_ = {"since": T0, "until": T0 + 9}
        self.path.write_text(answer(None, 1) + answer(None, 2, model="<synthetic>"))
        self.assertEqual(self.count(**round_)["model_calls"], 1, "Claude Code's own note is no answer")
        self.assertIsNone(self.count(**round_, allow_untimed=False))
        agent = self.path.with_suffix("") / "subagents/a.jsonl"
        agent.parent.mkdir(parents=True)
        agent.write_text(answer(T0 + 1, 3) + answer(T0 + 20, 4))
        self.assertEqual(self.count(**round_)["model_calls"], 1, "with any time in the conversation, only what has one")
        self.check(**round_)

    def test_a_transcript_that_is_not_simply_longer_is_read_again(self) -> None:
        first = [answer(T0 + n, n) for n in range(6)]
        for name, now in {
            "its last answer taken back, and others given": [*first[:5], *(answer(T0 + 50 + n, f"new{n}") for n in range(4))],
            "one in the middle taken out": [*first[:2], *first[3:], *(answer(T0 + 50 + n, f"new{n}") for n in range(4))],
            "shorter": first[:3],
            "of the same length, later": [answer(T0 + n, n, out=9) for n in range(6)],
        }.items():
            with self.subTest(name):
                self.kept._KEPT.clear()
                self.path.write_text("".join(first))
                self.count()
                self.path.write_text("".join(now))
                os.utime(self.path, ns=(1, time.time_ns()))
                self.check()
                self.assertEqual(self.count()["model_calls"], len(now))
        with self.subTest("another file in its place, which has all of the first at its start but was not read"):
            self.path.write_text("".join(first))
            self.count()
            other = self.path.with_suffix(".new")
            other.write_text("".join(first) + answer(T0 + 9, 9))
            other.replace(self.path)
            self.assertEqual(self.lines_read(self.count), 7)

    def test_gone_and_back(self) -> None:
        self.path.write_text(answer(T0, 0))
        self.count()
        self.path.unlink()
        self.assertIsNone(self.count())
        self.path.write_text(answer(T0, 0) + answer(T0 + 1, 1))
        self.assertEqual(self.count()["model_calls"], 2)

    def test_a_subagent_counts_and_names_no_model(self) -> None:
        self.path.write_text(answer(T0, 0))
        self.assertEqual(self.count()["model_calls"], 1)
        agent = self.path.with_suffix("") / "subagents/a.jsonl"
        agent.parent.mkdir(parents=True)
        agent.write_text(answer(T0 + 1, 1, model="claude-haiku-5-5", effort="low"))
        counted = self.count()
        self.assertEqual((counted["model_calls"], counted["model"], counted["effort"], counted["models"]),
                         (2, "claude-opus-5-6", "high", [{"model": "claude-opus-5-6", "effort": "high"}]))
        with agent.open("a") as handle:
            handle.write(answer(T0 + 2, 2, model="claude-haiku-5-5"))
        self.assertEqual(self.count()["model_calls"], 3)
        self.check()

    def test_a_round_costs_what_its_answers_say(self) -> None:
        """Nothing the price is worked out from is lost on the way: how long the cache is kept, and whether it was a fast answer."""
        def dear(at: float, number: int, **more: object) -> str:
            record = json.loads(answer(at, number))
            record["message"]["usage"].update({"cache_creation_input_tokens": 1000, "output_tokens_details": {"thinking_tokens": 3}, "cache_creation": {
                "ephemeral_5m_input_tokens": 400, "ephemeral_1h_input_tokens": 600}}, **more)
            return json.dumps(record) + "\n"

        # Claude Opus 5.6, dollars per million: 2 in at 4, 100 read at 0.20, 400 kept 5 minutes at 5, 600 an hour at 8, 5 out at 20.
        one = (2 * 4 + 100 * 0.20 + 400 * 5 + 600 * 8 + 5 * 20) * 1e-6
        self.path.write_text(dear(T0, 1, speed="standard"))
        self.assertAlmostEqual(self.count()["rated_usd"], one, places=12)
        self.assertEqual(self.count()["reasoning_tokens"], 3)
        with self.path.open("a") as handle:
            handle.write(dear(T0 + 1, 2))
        self.assertAlmostEqual(self.count()["rated_usd"], 2 * one, places=12)
        with self.path.open("a") as handle:
            handle.write(dear(T0 + 2, 3, speed="fast"))
        self.assertIsNone(self.count()["rated_usd"], "a fast answer has a price of its own, which is not known")
        self.assertAlmostEqual(self.count(until=T0 + 1)["rated_usd"], 2 * one, places=12, msg="and only its own round has it")

    def test_few_conversations_are_kept(self) -> None:
        for n in range(self.kept.KEPT_CONVERSATIONS + 5):
            path = self.path.with_name(f"{n}.jsonl")
            path.write_text(answer(T0, n))
            self.usage.parse_claude_usage(path)
        self.assertEqual(list(self.kept._KEPT), [str(self.path.with_name(f"{n}.jsonl")) for n in range(5, self.kept.KEPT_CONVERSATIONS + 5)])

    def test_whatever_is_done_to_it_the_count_is_that_of_the_whole(self) -> None:
        """Random writes, each followed by the counts of several rounds."""
        seed = random.randrange(1 << 30)
        chance = random.Random(seed)
        for _life in range(25):
            self.kept._KEPT.clear()
            agents = self.path.with_suffix("") / "subagents"
            for old in [self.path, *agents.glob("*.jsonl")]:
                old.unlink(missing_ok=True)
            self.path.write_text("")
            at, number = T0, 0
            for _step in range(20):
                at, number = at + chance.random() * 5, number + 1
                file = self.path if chance.random() < 0.7 else agents / f"{chance.randrange(2)}.jsonl"
                file.parent.mkdir(parents=True, exist_ok=True)
                line = chance.choice([
                    output(at), answer(at, number, out=number), answer(at, chance.randrange(number), model="claude-sonnet-5-6", effort=""),
                    answer(None, number), answer(at, None), answer(at, number, model="<synthetic>"), "not json\n", "[1]\n", "\n"])
                act = chance.random()
                with file.open("ab") as handle:
                    if act < 0.15 and handle.tell():
                        handle.truncate(chance.randrange(handle.tell()))
                    handle.write(line.encode()[:chance.randrange(len(line))] if act > 0.85 else line.encode())
                for window in ({}, {"since": at - 9}, {"until": at - 4}, {"since": at - 20, "until": at - 2, "allow_untimed": False}):
                    with self.subTest(seed=seed):
                        self.check(**window)


class Panes:
    """Eight tmux panes at an idle prompt. `moving` names those whose screen changes at each capture."""

    def __init__(self) -> None:
        self.moving: set[str] = set()
        self.captures = 0

    def tmux(self, argv, **_kwargs):
        target = argv[argv.index("-t") + 1].lstrip("=")
        said = "700\n" if argv[-1] == "#{pane_pid}" else "0\n"
        if argv[1] == "capture-pane":
            self.captures += 1
            said = f"  ready {self.captures if target in self.moving else ''}\n› \n"
        elif "cursor_x" in argv[-1]:
            said = "2 1 40\n"
        return subprocess.CompletedProcess(argv, 0, said, "")


def gate_on(panes: Panes, store, looks: list, **settings):
    """The real gate on those panes, writing down each look at reminder or send strength: (began, ended, pane)."""
    from scripts.ticket_board import notify_listener as nl

    gate = nl.PaneActivityGate(state_store=store, cursor_position_runner=panes.tmux, capture_pane_runner=panes.tmux,
                               pane_pid_runner=panes.tmux, process_table_reader=lambda: [(700, 1, 50, 700, 1.0)],
                               role_runtimes={role: "codex" for role in ROLES}, **settings)
    gate.role_targets = dict(TARGETS)
    look = gate.pre_send_busy

    def noted(target: str) -> bool:
        began = time.monotonic()
        try:
            return look(target)
        finally:
            looks.append((began, time.monotonic(), target))

    gate.pre_send_busy = noted
    return gate


class Sweeps(unittest.TestCase):
    def setUp(self) -> None:
        from scripts.ticket_board import notify_listener as nl, pane_sweep

        self.sweep = pane_sweep
        folder = tempfile.TemporaryDirectory(prefix="syrd1289-state.")
        self.addCleanup(folder.cleanup)
        self.store = nl.PaneHookStateStore(Path(folder.name))
        for target in TARGETS.values():
            self.store.write(target, "idle", source="codex.Stop", now=time.time() - 600)
        self.panes, self.looks, self.now = Panes(), [], [100.0]
        self.gate = gate_on(self.panes, self.store, self.looks, sleeper=lambda _s: None, monotonic=lambda: self.now[0])

    def looked(self, roles=ROLES) -> list[str]:
        """Which roles' panes a sweep looks at."""
        self.looks.clear()
        self.said = self.sweep.busy_by_role(self.gate, list(roles))
        return sorted(target.split("-")[1].split(":")[0] for _began, _ended, target in self.looks)

    def test_sweeps_of_one_pass_share_a_fresh_look(self) -> None:
        self.panes.moving.add(TARGETS["ops"])
        self.gate.begin_pass()
        self.assertEqual(self.looked(ROLES[1:]), sorted(ROLES[1:]))
        said = self.said
        self.assertEqual([role for role in said if said[role]], ["ops"])
        self.now[0] += 2.0
        self.assertEqual(self.looked(), ["director"], "only the one not looked at yet")
        self.assertEqual(self.said, {**said, "director": self.said["director"]}, "and the same is said of the others, the busy one too")

    def test_an_old_look_is_made_again(self) -> None:
        self.gate.begin_pass()
        self.looked()
        self.now[0] += 2.01
        self.panes.moving.add(TARGETS["app"])
        self.assertEqual(self.looked(), sorted(ROLES))
        self.assertTrue(self.said["app"])

    def test_a_pane_whose_hook_has_written_is_looked_at_again(self) -> None:
        self.gate.begin_pass()
        self.looked()
        self.store.write(TARGETS["main"], "busy", source="codex.UserPromptSubmit")
        self.assertEqual((self.looked(), self.said["main"]), (["main"], True))
        self.store.write(TARGETS["app"], "idle", source="codex.Stop")
        self.assertEqual(self.looked(), ["app"], "a turn has come and gone since: the same word, but not the same record")

    def test_a_turn_that_starts_during_the_look_is_seen_by_the_next_sweep(self) -> None:
        self.gate.begin_pass()
        began = []

        def tmux(argv, **kwargs):  # the last capture of the look at main is followed by a turn
            said = self.panes.tmux(argv, **kwargs)
            if TARGETS["main"] in argv[argv.index("-t") + 1] and argv[-1] == "#{pane_pid}" and not began:
                began.append(1)
                self.store.write(TARGETS["main"], "busy", source="codex.UserPromptSubmit")
            return said

        self.gate.pane_pid_runner = tmux
        self.looked()
        self.assertEqual((began, self.said["main"]), ([1], False))
        self.assertEqual((self.looked(), self.said["main"]), (["main"], True))

    def test_nothing_is_shared_between_passes_or_outside_one(self) -> None:
        self.assertEqual((self.looked(), self.looked()), (sorted(ROLES),) * 2)
        self.gate.begin_pass()
        self.looked()
        self.gate.begin_pass()
        self.assertEqual(self.looked(), sorted(ROLES))
        self.gate.end_pass()
        self.assertEqual(self.looked(), sorted(ROLES))

    def test_a_look_before_typing_or_before_work_is_given_is_never_shared(self) -> None:
        from scripts.ticket_board import pull_pickup

        self.registered()
        self.gate.begin_pass()
        self.looked()
        self.panes.moving.add(TARGETS["main"])  # at work without a word from its hook
        self.looks.clear()
        self.assertEqual(pull_pickup.why_not_eligible(self.gate, "main"), "working")
        self.assertTrue(self.gate.is_working(TARGETS["main"]))
        self.assertTrue(self.gate.pre_send_busy(TARGETS["main"]))
        self.assertEqual(len(self.looks), 2)

    def registered(self) -> None:
        from scripts.ticket_board.peer_identity import SessionIdentity, read_process

        identity = SessionIdentity(os.getpid(), read_process(os.getpid()).start_time)
        self.gate.role_identities = {role: identity for role in ROLES}

    def listener(self):
        roles = [{"name": role, "active": True, "runtime": "codex"} for role in ROLES] + [
            {"name": "publisher", "active": True}, {"name": "gone", "active": True, "runtime": "codex"},
            {"name": "past", "active": False, "runtime": "codex"}]
        return type("Listener", (), {"workflow": {"roles": roles}, "activity_gate": self.gate.is_working})()

    def test_the_stall_digest_looks_at_the_panes_together_and_says_the_same(self) -> None:
        from scripts.ticket_board import board_stall, pull_pickup
        from scripts.ticket_board.background_work import why_not_working as real

        self.registered()
        self.store.write(TARGETS["app"], "busy", source="codex.UserPromptSubmit")
        self.store.write(TARGETS["audit"], "blocked", source="claude.PermissionRequest")
        self.panes.moving.add(TARGETS["ops"])
        working = mock.patch("scripts.ticket_board.notify_listener.background_work.why_not_working", lambda state, *args, **kw: (
            "" if state is not None and state.target == TARGETS["perf"] else real(state, *args, **kw)))
        with working:
            one_by_one = {role: pull_pickup.why_not_eligible(self.gate, role) or "idle" for role in (*ROLES[1:], "gone")}
            self.assertEqual(one_by_one, {
                "main": "idle", "app": "working", "ops": "working", "audit": "stopped on a prompt", "inspector": "idle",
                "perf": "background work running", "research": "idle", "gone": "no registered provider process"})
            self.looks.clear()
            # Each look waits until all five have begun: one after another they would never meet.
            together, look = threading.Barrier(5), self.gate.pre_send_busy
            self.gate.pre_send_busy = lambda target: together.wait(20) is not None and look(target)
            seen = board_stall.role_evidence(self.listener())
        self.assertEqual(seen, {**{role: {"state": state, "detail": ""} for role, state in one_by_one.items()},
                                "publisher": {"state": "system actor", "detail": "no pane; run by the board's listener"}})
        self.assertEqual(len(self.looks), 5, f"once each, and only where the records leave it open: {self.looks}")

    def test_a_pane_that_cannot_be_looked_at_does_not_take_the_others_with_it(self) -> None:
        from scripts.ticket_board import board_stall

        self.registered()
        look = self.gate.pre_send_busy

        def broken(target: str) -> bool:
            if target == TARGETS["ops"]:
                raise RuntimeError("no such pane")
            return look(target)

        self.gate.pre_send_busy = broken
        seen = board_stall.role_evidence(self.listener())
        self.assertEqual((seen["ops"], seen["main"]), ({"state": "unknown", "detail": "could not be read (RuntimeError)"}, {"state": "idle", "detail": ""}))


class Rig:
    """One board and its listener, whose rounds are run one at a time."""

    def __init__(self, cluster, folder: Path, *, megabytes: float) -> None:
        import fixture_processes
        import ticket_board_write_api_test as fixture
        from assigned_implementation_queue_test import build_board, workflow
        from scripts.ticket_board import notify_listener as nl
        from scripts.ticket_board.peer_identity import read_process

        self.nl, self.admin, self.fixture = nl, build_board(fixture, cluster, ROOT, "board"), fixture
        url = lambda who: fixture.conninfo(cluster.socket_dir, cluster.port, "board", who)  # noqa: E731
        app = fixture.TicketBoardApp(cluster.root / "frames", cluster.root / "assets", project="pgu", ticket_prefix="PGU",
                                     database_url=url(fixture.SERVICE_ROLE))
        document = workflow(ROOT)
        names = [role["name"] for role in document["roles"]]
        pane_of = next(role for role in document["roles"] if role["name"] == "ops")
        document["roles"] += [{**pane_of, "name": role, "label": role.title(), "target": TARGETS[role], "slot": None}
                              for role in ROLES if role not in names]
        for role in document["roles"]:
            if role["name"] in TARGETS:
                role.update(active=True, target=TARGETS[role["name"]], runtime=role.get("runtime") or "codex")
        app.apply_workflow(document, expected_revision=0, dry_run=False, caller_role="director")
        runtimes = {role["name"]: role.get("runtime") for role in document["roles"]}
        self.store = nl.PaneHookStateStore(folder / "state")
        self.providers = [fixture_processes.standin(["sleep", "3600"]) for _role in ROLES]
        for role, pid in zip(ROLES, (provider.pid for provider in self.providers)):
            self.sql("INSERT INTO ticket_board.role_runtime_assignments (role, runtime, actual_target, worktree, session_dir, process_pid, "
                     f"process_start_time, process_uid) VALUES ('{role}', '{runtimes[role]}', '{TARGETS[role]}', '/work/{role}', '/s/{role}', "
                     f"{pid}, {read_process(pid).start_time}, {os.getuid()});")
            self.store.write(TARGETS[role], "idle", source="codex.Stop", now=time.time() - 600)
        self.talk = Path(os.environ["HOME"]) / ".claude/projects/-work/talk.jsonl"
        self.talk.parent.mkdir(parents=True)
        self.converse(megabytes)
        self.panes, self.looks, self.sent = Panes(), [], []
        self.gate = gate_on(self.panes, self.store, self.looks)
        self.listener = nl.TicketBoardNotifyListener(
            conninfo=url("ticket_board_listener"), project="pgu", sender=self.send, activity_gate=self.gate.is_working,
            target_exists=lambda _target: True, poll_seconds=30, submission_confirm_seconds=0.4, submission_poll_seconds=0.05)
        self.listener.delivery_submitter = lambda _target: None
        self.listener._wait_for_notification = self.round_over
        deliver = self.listener.process_due_notifications

        def delivering(conn, **kwargs):
            self.deliveries_began = time.monotonic()
            self.before_deliveries()
            return deliver(conn, **kwargs)

        self.listener.process_due_notifications = delivering
        self.before_deliveries = lambda: None

    def sql(self, statement: str) -> str:
        return self.fixture.psql(self.admin, statement).strip()

    def converse(self, megabytes: float) -> None:
        """The Director's one conversation over its tickets of a day: one answer to five lines of output, as syrd's has."""
        began, lines = time.time() - 3600, max(TICKETS_OF_ONE_TALK * 12, int(megabytes * 1e6 / 2600))
        with self.talk.open("w") as handle:
            for n in range(lines):
                handle.write(output(began + 3000 * n / lines, 2900) if n % 6 else answer(began + 3000 * n / lines, n))
        for n in range(TICKETS_OF_ONE_TALK):
            self.fixture.seed_postgres_ticket(self.admin, f"PGU-{100 + n}", title="T", state="done", assignee="director", commit_exempt=True)
            self.sql("INSERT INTO ticket_board.ticket_role_sessions (ticket_id, role, runtime, model, session_id, recorded_at, updated_at, handed_at) "
                     f"SELECT 'PGU-{100 + n}', 'director', 'claude', 'claude-opus-5-6', 'talk', at, clock_timestamp(), at "
                     f"FROM to_timestamp({began + 3000 * n / TICKETS_OF_ONE_TALK}) at;")
        self.sql("DELETE FROM ticket_board.ticket_notification_queue;")

    def queue(self, roles=TOLD) -> None:
        self.sql("DELETE FROM ticket_board.ticket_notification_queue;")
        for n, role in enumerate(roles):
            if not self.sql(f"SELECT 1 FROM ticket_board.tickets WHERE id = 'PGU-{10 + n}';"):
                self.fixture.seed_postgres_ticket(self.admin, f"PGU-{10 + n}", title="T", state="in_progress", assignee=role)
        self.sql("DELETE FROM ticket_board.ticket_notification_queue;")
        for n, role in enumerate(roles):
            self.sql("INSERT INTO ticket_board.ticket_notification_queue (ticket_id, kind, target_role, message, payload, dedupe_key) VALUES "
                     f"('PGU-{10 + n}', 'transition', '{role}', 'PGU-{10 + n} -- T entered Implementation', "
                     '\'{"kind": "transition", "old_state": "analysis", "new_state": "in_progress"}\', ' f"'k{n}');")

    def send(self, target: str, _message: str) -> dict:
        self.sent.append((time.monotonic(), target))
        self.store.write(target, "busy", source="codex.UserPromptSubmit")
        return {}

    def round_over(self, _conn) -> bool:
        self.took = time.monotonic() - self.began
        self.steps = dict(self.listener.__dict__.get("_round_steps") or {})
        self.listener.stop_event.set()
        return False

    def round(self) -> float:
        """One round, after the conversation has grown by an answer; how long it took."""
        with self.talk.open("a") as handle:
            handle.write(answer(time.time(), f"late{time.time_ns()}"))
        self.listener.__dict__.get("_complexity_usage_state", {})["last_run"] = None  # it is due
        self.looks.clear()
        self.sent.clear()
        self.listener.stop_event.clear()
        self.began = time.monotonic()
        self.listener.listen_once()
        return self.took

    def rest(self) -> None:
        for target in TARGETS.values():
            self.store.write(target, "idle", source="codex.Stop", now=time.time() - 600)


def rigged(act, megabytes: float):
    from tmux_bus_isolation import isolate_tmux_bus
    from temporary_cluster import temporary_cluster

    isolate_tmux_bus()
    with tempfile.TemporaryDirectory(prefix="syrd1289-round.") as folder, temporary_cluster(prefix="syrd1289-pg.", shutdown="immediate") as cluster, \
            mock.patch.dict(os.environ, {"HOME": folder}):
        rig = Rig(cluster, Path(folder), megabytes=megabytes)
        try:
            return act(rig)
        finally:
            for provider in rig.providers:
                provider.kill()
                provider.wait()


class Round(unittest.TestCase):
    def test_a_round_looks_once_and_again_before_each_notice(self) -> None:
        rigged(self.rounds, 0.5)

    def rounds(self, rig: Rig) -> None:
        from scripts.ticket_board import claude_transcript

        rig.round()
        looked = sorted(target for _began, _ended, target in rig.looks)
        self.assertEqual(looked, sorted(TARGETS.values()), "with nothing to deliver, each pane is looked at once")
        self.assertEqual(rig.sent, [])

        rig.rest()
        rig.queue()
        reads, real = [], claude_transcript._entry
        with mock.patch.object(claude_transcript, "_entry", lambda *args: reads.append(1) or real(*args)):
            rig.round()
        self.assertEqual(len(reads), 1, "one line was added to the conversation of thirty rounds, and one is read")
        self.assertEqual(rig.sql("SELECT count(*) || ' ' || sum(model_calls) FROM ticket_board.ticket_token_usage WHERE role = 'director';"),
                         f"{TICKETS_OF_ONE_TALK} {self.answers(rig)}", "and every round is counted")
        self.assertEqual(sorted(target for _at, target in rig.sent), sorted(TARGETS[role] for role in TOLD))
        for at, target in rig.sent:
            last = [(began, ended) for began, ended, one in rig.looks if one == target and ended <= at][-1]
            self.assertGreater(last[0], rig.deliveries_began, f"the last look before typing is made for it: {target}")
            self.assertLess(at - last[1], 1.0, f"just before: {target}")

        # A pane at work since the sweeps, which neither its hook nor anything kept from them says.
        rig.rest()
        rig.queue()
        rig.before_deliveries = lambda: rig.panes.moving.add(TARGETS["app"])
        rig.round()
        self.assertEqual(sorted(target for _at, target in rig.sent), sorted([TARGETS["main"], TARGETS["ops"]]), "nothing is typed into it")
        self.assertEqual(rig.sql("SELECT string_agg(target_role, ',') FROM ticket_board.ticket_notification_queue WHERE target_role IN "
                                 "('main', 'app', 'ops');"), "app", "its notice waits")

    @staticmethod
    def answers(rig: Rig) -> int:
        """Answers from the first hand-over on, those of the seconds the listener takes off between rounds counted in both or neither."""
        from scripts.ticket_board import session_context

        began = [float(at) for at in rig.sql("SELECT string_agg(extract(epoch FROM handed_at)::text, ' ' ORDER BY id) "
                                             "FROM ticket_board.ticket_role_sessions WHERE role = 'director';").split()]
        said = [datetime.fromisoformat(one["timestamp"]).timestamp() for one in map(json.loads, rig.talk.read_text().splitlines())
                if one["type"] == "assistant"]
        skew = session_context.CLEAR_SKEW_SECONDS
        return sum(start - skew <= at <= end - skew for start, end in zip(began, [*began[1:], float("inf")]) for at in said)


def measure(rig: Rig) -> None:
    rig.round()  # a listener that has run before
    rows = {}
    for name, roles in (("nothing to deliver", ()), ("3 deliveries", TOLD)):
        rig.rest()
        rig.queue(roles)
        took = rig.round()
        rows[name] = {"round": round(took, 1), **{step: round(seconds, 1) for step, seconds in sorted(
            rig.steps.items(), key=lambda item: -item[1]) if seconds >= 0.05}, "sent": len(rig.sent), "looks": len(rig.looks)}
    print(json.dumps(rows, indent=1))


if __name__ == "__main__":
    if MEASURED:
        rigged(measure, float(sys.argv[3]) if len(sys.argv) > 3 else 224)
    else:
        unittest.main()
