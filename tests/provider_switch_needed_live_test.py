#!/usr/bin/env python3
"""SYRD-1170: a role is not moved to its fallback when its provider works again, or will within minutes.

On syrd (2026-12-25) Claude's 5-hour limit was reached at 04:09:30, with its reset at 04:10 and the hold's end at 04:12. At
04:10:39 the listener ended the holds, because the Director's turn had been answered, and recorded main's switch to another
provider in the same second.

Whole listener passes over real panes, the real switch helper and a real board, as in `role_session_loss_live_test`. Main
and App are Claude panes with a fallback, and the Director's pane is on the same account.

* `replay`, `replay_reversed`: that morning, with the two roles looked at in either order. Neither is moved, and each is
  told once, in the pane it had, to go on.
* `answered`, `answered_reversed`: a hold of days, so a switch is started. The Director's turn is answered while the helper
  is at work and no listener pass sees it: the old pane is not ended. The Director is in its next turn by then.
* `cleared`: the same, with the hold ended on the board instead. `cleared_on_the_fallback`: and on the way back.
* `not_an_answer`: a turn begun before the refusal, or on another account, stops no switch.
* `ten_minutes`, `three_hours`: waited out, and switched as before. `no_known_end`: a hold that is only looked at again in
  ten minutes is switched away from at once, and so are used-up API credits (`credits`).
* `refused_again`: a hold is waited out once.
* `on_the_fallback`: the fallback's own short hold is waited out as well in the middle of a ticket, but does not keep the
  role from going back to its own provider between two.
* `board_silent`: a helper that cannot ask whether the hold stands leaves the pane alone.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

import role_session_loss_live_test as live  # noqa: E402

rig, check, text, Tenant = live.rig, live.check, live.text, live.Tenant
rig.MODELS["claude-sdk"] = "claude-opus-5-6"
CREDITS = "anthropic_api_credits"
MINUTE = 60.0
GRACE = 2 * MINUTE  # the hold ends this long after the provider's reset
AGY = {"runtime": "agy", "model": live.MEDIUM}


# -- the project ---------------------------------------------------------------------------------------------------


def pane(p: Tenant, role: str) -> Any:
    from scripts.ticket_board.peer_identity import read_process

    return read_process(int(p.tmux("display-message", "-p", "-t", f"=pgu-{role}:0.0", "#{pane_pid}").stdout or 0))


def bind(p: Tenant, role: str) -> None:
    """Register the role's pane, as its own registrar does, unless that is done."""
    process = pane(p, role)
    now = p.aconn.execute("SELECT generation, process_pid FROM ticket_board.role_runtime_assignments WHERE role = %s", (role,)).fetchone()
    if process is None or now and now[1] == process.pid:
        return
    p.app.register_runtime_assignment(
        role=role, runtime="claude", target=f"pgu-{role}:0.0", worktree=str(p.tmp), session_dir=str(p.tmp),
        process_pid=process.pid, process_start_time=process.start_time, process_uid=os.getuid(),
        expected_generation=now[0] if now else 0)
    p.listener.activity_gate.__self__.role_targets[role] = f"pgu-{role}:0.0"


def with_director(p: Tenant) -> None:
    (p.tmp / "director").mkdir()
    entry = json.loads(p.config_path.read_text())
    entry["roles"].append({**entry["roles"][0], "role": "director", "slot": 2, "target": "pgu-director:0.0",
                           "tmux_session": "pgu-director", "ephemeral": False, "workdir": str(p.tmp / "director")})
    p.config_path.write_text(json.dumps(entry))
    p.config = p.launcher.load_project_config("pgu", p.config_path)
    p.tmux("new-session", "-d", "-s", "pgu-director", "sleep 600")
    bind(p, "director")


def two_roles(p: Tenant, *, reverse: bool) -> None:
    """Main and App, each with a ticket in hand and a fallback, listed in the workflow in this order or the other."""
    from assigned_implementation_queue_test import workflow

    document = workflow(ROOT)
    for role in document["roles"]:
        if role["name"] in ("main", "app"):
            role.update(runtime="claude", ephemeral=True, fallbacks=[AGY])
    if reverse:
        document["roles"].reverse()
    p.app.apply_workflow(document, expected_revision=2, dry_run=False, caller_role="director")
    with_director(p)
    ticket = p.ticket()
    p.rate(ticket, 3)
    p.start_primary()
    p.until(lambda: p.told_main(), "main has its ticket")
    other = p.fixture.post_json(p.base, "/api/tickets/actions/create_ticket", {"title": "Work", "body": "b", "assignee": "director"},
                                caller="director", expect=201)["ticket"]["id"]
    p.fixture.post_json(p.base, f"/api/tickets/{other}/actions/route", {"assignee": "app"}, caller="director")
    (p.home / ".gemini/antigravity-cli/settings.json").write_text(json.dumps({"trustedWorkspaces": [str(p.workdir), str(p.tmp / "app")]}))
    p.tmux("kill-session", "-t", "=pgu-app")
    p.tmux("new-session", "-d", "-s", "pgu-app", str(p.bindir / "claude"), "--model", rig.MODELS["claude"], "--effort", "high")
    registrar = p.register
    p.register = lambda: (registrar(), bind(p, "app"))  # its panes too, whoever starts them
    p.wait(lambda: p.aconn.execute("SELECT 1 FROM ticket_board.role_runtime_assignments WHERE role = 'app'").fetchone(), "app is registered")
    p.store.write("pgu-app:0.0", "idle", source="claude.Stop")
    p.until(lambda: told(p, "app"), "app has its ticket")
    p.sent.clear()


def one_role(p: Tenant) -> str:
    """Main alone, in the middle of a ticket."""
    with_director(p)
    ticket = p.ticket()
    p.rate(ticket, 3)
    p.start_primary()
    p.until(lambda: p.told_main(), "main has its ticket")
    p.sent.clear()
    return ticket


def told(p: Tenant, role: str) -> list[str]:
    return [message for target, message in p.sent if target == f"pgu-{role}:0.0" and not message.startswith("/")]


def director_turn(p: Tenant, *, began: float | None = None, account: str = rig.ACCOUNT, next_turn: bool = False) -> None:
    """What the Director's hooks leave of a turn that was answered; with `next_turn`, it is already in another."""
    process = pane(p, "director")
    who = {"pane_pid": process.pid, "pane_start_time": process.start_time}
    now = time.time()
    record = {"target": "pgu-director:0.0", "state": "idle", "source": "claude.Stop", "updated_at": now,
              "turn_started_at": began or now - 0.01, "turn_process": who,
              "last_checkout": {"at": now, "account": {"account": account, "session_id": "s-director", **who}}}
    if next_turn:
        record.update(state="busy", source="claude.UserPromptSubmit", turn_started_at=now)
    p.store._target_path("pgu-director:0.0").write_text(json.dumps(record))


def switches(p: Tenant) -> list[tuple[str, str]]:
    """Each switch that was started: what it was to do, and for which role. A ticket's level choosing a model is none."""
    path = p.tmp / "helper.log"
    lines = [line.split() for line in path.read_text().splitlines()] if path.exists() else []
    return [(words[0], words[words.index("--role") + 1]) for words in lines if words[0] != "apply-model"]


def holds(p: Tenant) -> dict[str, tuple[str, str]]:
    rows = p.aconn.execute("SELECT DISTINCT ON (role) role, state, coalesce(end_reason, '') FROM ticket_board.provider_quota_holds "
                           "ORDER BY role, id DESC").fetchall()
    return {text(row[0]): (text(row[1]), text(row[2])) for row in rows}


def stopped_before_the_end(p: Tenant) -> tuple[Path, Path]:
    """The helper waits where all that is left is to end the old pane: `(it is there, let it go on)`."""
    there, go = p.tmp / "there", p.tmp / "go"
    p.helper_also(f"""preflight = role_restart.launch_preflight
def slow(*a, **k):
    found = preflight(*a, **k)
    Path({str(there)!r}).touch()
    while not Path({str(go)!r}).exists(): time.sleep(0.05)
    return found
role_restart.launch_preflight = slow""")
    return there, go


# -- the cases -------------------------------------------------------------------------------------------------------


def went_on(p: Tenant, panes: dict[str, Any], starts: list[tuple[str, str]], reason: str) -> None:
    """Every role in `panes` kept its pane, its provider and its conversation, and was told once to go on."""
    p.until(lambda: all(told(p, role) for role in panes), "each is told that its provider is back")
    p.passes(4)
    for role, before in panes.items():
        said = told(p, role)
        check(len(said) == 1 and "quota is back" in said[0], f"{role} is told once: {said}")
        check((pane(p, role).pid, pane(p, role).start_time) == (before.pid, before.start_time), f"{role} is in the pane it had")
        check(holds(p)[role] == ("ended", reason), f"{role}'s hold: {holds(p)}")
    check(switches(p) == starts, f"no other start: {switches(p)}")
    check(not [m for _t, m in p.sent if m.startswith("/")], f"and no conversation was cleared: {p.sent}")
    check(p.fallback_state()["mode"] == "primary" and not p.told_director(), f"{p.fallback_state()} {p.told_director()}")


def replay(p: Tenant, *, reverse: bool = False) -> None:
    two_roles(p, reverse=reverse)
    panes = {role: pane(p, role) for role in ("main", "app")}
    for role in panes:
        p.quota("claude", role, resets=30)
    p.passes(5)
    check(switches(p) == [] and {holds(p)[role][0] for role in panes} == {"held"}, f"two and a half minutes are waited out: {switches(p)} {holds(p)}")
    check(not told(p, "main") and not told(p, "app"), f"and nothing is sent meanwhile: {p.sent}")
    director_turn(p)
    went_on(p, panes, [], "account_answered")


def replay_reversed(p: Tenant) -> None:
    replay(p, reverse=True)


def answered(p: Tenant, *, reverse: bool = False) -> None:
    two_roles(p, reverse=reverse)
    panes = {role: pane(p, role) for role in ("main", "app")}
    there, go = stopped_before_the_end(p)
    for role in panes:
        p.quota("claude", role)
    p.one_pass()
    p.wait(there.exists, "a switch is about to end the pane")
    first = [("switch", "app" if reverse else "main")]
    check(switches(p) == first, f"the role listed first: {switches(p)}")
    director_turn(p)
    go.touch()
    child = p.listener._provider_fallback_child
    p.wait(lambda: child.poll() is not None, "the helper answers")
    director_turn(p, next_turn=True)
    went_on(p, panes, first, "account_answered")


def answered_reversed(p: Tenant) -> None:
    answered(p, reverse=True)


def cleared(p: Tenant) -> None:
    one_role(p)
    before = pane(p, "main")
    there, go = stopped_before_the_end(p)
    p.quota("claude")
    p.one_pass()
    p.wait(there.exists, "a switch is about to end the pane")
    p.fixture.post_json(p.base, "/api/tickets/actions/clear_provider_hold", {"role": "main", "reason": "a reset was used"}, caller="director")
    go.touch()
    p.passes(5)
    check(switches(p) == [("switch", "main")] and pane(p, "main").pid == before.pid and p.fallback_state()["mode"] == "primary"
          and not p.told_director(), f"main stays: {switches(p)} {p.fallback_state()} {p.told_director()}")


def cleared_on_the_fallback(p: Tenant) -> None:
    """The same for the way back: the fallback ran out while the role's own provider was free again."""
    one_role(p)
    moved_at_once(p)
    p.passes(2)
    p.hold_ends("claude")
    before = pane(p, "main")
    there, go = stopped_before_the_end(p)
    p.quota("agy", limit="gemini")
    p.one_pass()
    p.wait(there.exists, "a switch is about to end the pane")
    p.fixture.post_json(p.base, "/api/tickets/actions/clear_provider_hold", {"role": "main", "reason": "a reset was used"}, caller="director")
    go.touch()
    p.passes(5)
    check(switches(p) == [("switch", "main"), ("restore", "main")] and pane(p, "main").pid == before.pid
          and p.fallback_state()["mode"] == "fallback", f"main goes on there with its ticket: {switches(p)} {p.fallback_state()}")


def not_an_answer(p: Tenant) -> None:
    one_role(p)
    there, go = stopped_before_the_end(p)
    began = time.time()
    time.sleep(0.05)
    p.quota("claude")
    p.one_pass()
    p.wait(there.exists, "a switch is about to end the pane")
    director_turn(p, began=began)
    from scripts.ticket_board import hold_recheck

    rows = p.get("/api/runtime-assignments")["assignments"]
    current = p.get("/api/provider-holds")["holds"]
    refused = p.aconn.execute("SELECT extract(epoch FROM evidence_at) FROM ticket_board.provider_quota_holds").fetchone()[0]

    def over(role: str = "main", account: str = rig.ACCOUNT, since: float = float(refused), listed: Any = current) -> Any:
        return hold_recheck.over(role, listed, rows, {"director": "pgu-director:0.0"}, p.store, since=since, account=account)

    check(over() is None, f"a turn begun before the refusal is no answer: {over()}")
    check((over(since=began - 1) or {}).get("answered", {}).get("role") == "director", "and this is the reason: with an earlier refusal it is one")
    check(over(since=began - 1, account="") is None, "not asked where only the board can say")
    check(over("app") is not None and over(listed=[{**current[0], "current": False}]) is not None, "a hold that no longer stands is over")
    # What the listener hands the helper: the account's latest refusal, whichever role had it, and no account where the limit
    # is one model family's.
    from scripts.ticket_board import provider_fallback

    p.aconn.execute("INSERT INTO ticket_board.provider_quota_holds (role, runtime, generation, state, evidence, evidence_at, deadline, "
                    "ended_at, end_reason) SELECT 'ops', runtime, 1, 'ended', evidence, evidence_at + interval '1 minute', deadline, "
                    "clock_timestamp(), 'fallback_switched' FROM ticket_board.provider_quota_holds")
    hold = provider_fallback._active_quota_holds(p.conn)["main"]
    given = hold_recheck.arguments(hold)
    check(abs(given["held_since"] - float(refused) - 60) < 0.01 and given["held_account"] == rig.ACCOUNT, f"{given} {refused}")
    check(hold_recheck.arguments({**hold, "limit": "seven_day_opus"})["held_account"] == ""
          and hold_recheck.arguments({"id": 1, "limit": "", "outgrown": True}) == {}, "a family's limit; and no refusal at all")
    director_turn(p, account="c" * 32)
    check(over() is None, f"nor is one on another account: {over()}")
    go.touch()
    p.until(lambda: p.fallback_state()["mode"] == "fallback" and p.running() == "agy", "so the role is moved")


def ten_minutes(p: Tenant) -> None:
    one_role(p)
    before = pane(p, "main")
    p.quota("claude", resets=10 * MINUTE - GRACE)
    p.passes(5)
    check(switches(p) == [] and holds(p)["main"][0] == "held" and not told(p, "main"), f"waited out: {switches(p)} {holds(p)} {p.sent}")
    p.hold_ends()
    p.until(lambda: told(p, "main"), "told at its end")
    p.passes(2)
    check(pane(p, "main").pid == before.pid and switches(p) == [] and len(told(p, "main")) == 1 and "should have reset" in told(p, "main")[0],
          f"to go on, where it was: {told(p, 'main')} {switches(p)}")


def moved_at_once(p: Tenant, **quota: Any) -> None:
    p.quota(p.primary, **quota)
    p.one_pass()
    check(switches(p) == [("switch", "main")], f"moved at once: {switches(p)} {holds(p)}")
    p.until(lambda: p.fallback_state()["mode"] == "fallback" and told(p, "main"), "and goes on with its ticket there")
    check(p.running() == "agy", p.running())


def three_hours(p: Tenant) -> None:
    one_role(p)
    moved_at_once(p, resets=3 * 60 * MINUTE)


def no_known_end(p: Tenant) -> None:
    one_role(p)
    p.quota("claude", resets=None)
    # The provider gave a reset, and it is past: the deadline is only the next look here too.
    waiting = "UPDATE ticket_board.provider_quota_holds SET deadline = clock_timestamp() + interval '10 minutes', reset_at = %s"
    from scripts.ticket_board import hold_recheck

    for reset, stays in ((None, set()), (time.time() - 5 * MINUTE, set()), (time.time() + 9 * MINUTE, {"main"})):
        p.aconn.execute(waiting, (reset and rig.datetime.fromtimestamp(reset, rig.timezone.utc),))
        check(hold_recheck.ending_soon(p.listener, p.conn) == stays, f"reset {reset}: {hold_recheck.ending_soon(p.listener, p.conn)}")
    p.aconn.execute(waiting, (None,))
    p.one_pass()
    check(switches(p) == [("switch", "main")], f"moved at once: {switches(p)}")


def credits(p: Tenant) -> None:
    from scripts.ticket_board import api_credits

    key = p.home / api_credits.DEFAULT_KEY_REL_PATH
    key.parent.mkdir(mode=0o700, parents=True)
    key.write_text("sk-ant-stand-in")
    key.chmod(0o600)
    p.listener.api_credits_prober = lambda: {"status": "exhausted", "message": "Your credit balance is too low"}
    one_role(p)
    moved_at_once(p, limit=CREDITS, resets=None)


def refused_again(p: Tenant) -> None:
    one_role(p)
    p.quota("claude", resets=5 * MINUTE)
    p.passes(3)
    check(switches(p) == [], f"waited out: {switches(p)}")
    # Its end came five minutes ago, and the one fresh attempt was refused, again for a few minutes.
    p.aconn.execute("UPDATE ticket_board.provider_quota_holds SET deadline = clock_timestamp() - interval '5 minutes', reset_at = "
                    "clock_timestamp() - interval '7 minutes', evidence_at = clock_timestamp() - interval '14 minutes', history = "
                    "jsonb_set(history, '{0,deadline}', to_jsonb(clock_timestamp() - interval '5 minutes'))")
    moved_at_once(p, resets=5 * MINUTE)


def on_the_fallback(p: Tenant) -> None:
    ticket = one_role(p)
    moved_at_once(p)
    p.passes(2)
    p.hold_ends("claude")
    starts = switches(p)
    p.quota("agy", limit="gemini", resets=5 * MINUTE)
    p.passes(4)
    check(switches(p) == starts and p.running() == "agy", f"in the middle of its ticket it waits: {switches(p)}")
    p.fixture.post_json(p.base, f"/api/tickets/{ticket}/actions/cancel", {"reason": "not needed"}, caller="director")
    p.until(lambda: p.running() == "claude" and p.fallback_state()["mode"] == "primary", "with none it goes back")
    p.passes(2)
    check(switches(p)[len(starts):] == [("restore", "main")] and holds(p)["main"][0] == "ended", f"at once: {switches(p)} {holds(p)}")


def board_silent(p: Tenant) -> None:
    one_role(p)
    before = pane(p, "main")
    p.helper_also("""ask, asked = role_restart._get, []
def away(url, opener):
    if url.endswith("/api/provider-holds"):
        asked.append(url)
        if len(asked) > 1: raise OSError("Connection refused")
    return ask(url, opener)
role_restart._get = away""")
    p.quota("claude")
    p.passes(3)
    check(len(switches(p)) >= 2 and pane(p, "main").pid == before.pid and not p.told_director(),
          f"asked again, the pane untouched, nobody told: {switches(p)} {p.told_director()}")


ONE = {"fallbacks": [AGY]}
live.CASES = {**{case: ONE for case in (replay, replay_reversed, answered, answered_reversed, cleared, not_an_answer, ten_minutes,
                                        three_hours, no_known_end, refused_again, on_the_fallback, board_silent)},
              cleared_on_the_fallback: {"fallbacks": live.RANKED},
              credits: {"primary": "claude-sdk", "fallbacks": [AGY]}}


if __name__ == "__main__":
    raise SystemExit(live.main(__file__, at_once=len(live.CASES)))
