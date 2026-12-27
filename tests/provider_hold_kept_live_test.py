#!/usr/bin/env python3
"""SYRD-1148: a role that is moved to its fallback does not go back to a provider that is still out of quota.

On syrd (2026-12-24, release 8c5fcfae) main's API credits ran out, and the board moved it to its fallback. A listener pass
came after the new pane had registered and before the switch was recorded. It saw the role on another CLI and ended the
hold as `reassigned`. The board then said "primary hold cleared" with nothing refilled, and main would have gone back to
the empty credits at every ticket.

SYRD-1155's rig: the listener's own passes, going on while the switch helper works, on real panes and a real board. The
CLIs and the refill probe's answer are stand-ins.

* `plan`, `same_cli`: a plan's quota, with the fallback on another CLI or on another model of the same one.
* `credits`: the refill probe goes on while the role is on its fallback, also on a further one and after a check the
  listener missed, and the role returns only after it answers.
* `cleared_overdue`: the Director clears the credits' hold although its check is overdue, and the role returns (SYRD-1163),
  also while the fallback has a hold of its own (SYRD-1196).
* `failed`: a switch whose new pane registers and is then lost; the hold stands until the role can start again.
* `handover`: back to the primary because the fallback ran out: the fallback's own hold is kept.
* `late_record`: a hold already ended by the pane alone, under any of its names for that, is put right by the record of the
  switch; one ended for any other reason is left as it is.
* `person`: a runtime somebody chose ends the hold as before.
* `upgrade`: what earlier releases lost this way, put right by the migration, and nothing else touched.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

import role_session_loss_live_test as live  # noqa: E402

rig, check, text, Tenant = live.rig, live.check, live.text, live.Tenant
rig.MODELS["claude-sdk"] = "claude-opus-5-6"
CREDITS = "anthropic_api_credits"
MIGRATION = ROOT / "scripts/ticket_board/migrations/pgu1112_syrd1148_hold_outlives_switch.sql"


def hold(p: Tenant, number: int) -> tuple[str, str]:
    row = p.aconn.execute("SELECT state, coalesce(end_reason, '') FROM ticket_board.provider_quota_holds WHERE id = %s",
                          (number,)).fetchone()
    return text(row[0]), text(row[1])


def held(p: Tenant, runtime: str, allowance: str = "") -> bool:
    return text(p.aconn.execute("SELECT ticket_board.provider_target_hold_until(%s, %s, clock_timestamp())->>'held'",
                                (runtime, allowance)).fetchone()[0]) == "true"


def said_cleared(p: Tenant) -> set[bool]:
    """Whether each place that says so tells that the primary's hold is cleared: `holds`, `status`, and the page's data."""
    from scripts import provider_fallback_status
    from scripts.ticket_board import provider_hold_ops

    fallbacks = p.get("/api/provider-fallbacks")
    return {"hold cleared" in provider_hold_ops.describe(p.get("/api/provider-holds")),
            "hold cleared" in "\n".join(provider_fallback_status.format_project_lines("pgu", fallbacks)),
            *(entry["primary_hold_cleared"] for entry in fallbacks["active"])}


def watch_window(p: Tenant) -> list[str]:
    """The listener passes made while the new pane was registered and its switch not recorded, by the pane's CLI."""
    seen: list[str] = []
    one_pass = p.one_pass
    before: list[int | None] = [None]

    def counted(**kwargs: Any) -> None:
        pane = p.launcher.pane_pid_for_role(p.role)
        if not p.children():
            before[0] = pane
        elif pane not in (None, before[0]) and p.registered():
            seen.append(p.running())
        one_pass(**kwargs)

    p.one_pass = counted
    return seen


def next_ticket(p: Tenant, ticket: str) -> str:
    """The role is done with `ticket`, which leaves the board, and is given another."""
    p.fixture.post_json(p.base, f"/api/tickets/{ticket}/actions/cancel", {"reason": "not needed after all"}, caller="director")
    p.sent.clear()
    following = p.ticket()
    p.rate(following, 3)

    def given() -> bool:
        if any(following in message for message in p.told_main()):
            return True
        # Until then its turns end: the one it was in, and the one that read of the cancelling.
        p.store.write(p.role.target, "idle", source="gemini.Stop" if p.running() == "agy" else "claude.Stop")
        return False

    p.until(given, "the next ticket reaches the role")
    return following


def ended_hold(p: Tenant, role: str, end_reason: str, limit: str = "five_hour", due: str = "2 hours") -> int:
    """A claude hold that is already over, written down as ended for `end_reason`."""
    return p.aconn.execute(
        "INSERT INTO ticket_board.provider_quota_holds (role, runtime, generation, state, evidence, evidence_at, deadline, "
        "ended_at, end_reason) VALUES (%s, 'claude', 1, 'ended', jsonb_build_object('limit', %s::text), clock_timestamp(), "
        "clock_timestamp() + %s::interval, clock_timestamp(), %s) RETURNING id", (role, limit, due, end_reason)).fetchone()[0]


def record_switch(p: Tenant, number: int) -> None:
    """The listener's record of main's switch from claude to agy, for the hold `number`."""
    p.aconn.execute("SET ROLE ticket_board_listener")
    try:
        p.aconn.execute("SELECT ticket_board.record_role_fallback_switch('main', 1, 'claude', '', 'claude', '', 'agy', "
                        "%s, '', %s, NULL, 'provider_quota_hold')", (live.MEDIUM, number))
    finally:
        p.aconn.execute("RESET ROLE")


def refill_probe(p: Tenant) -> tuple[list[str], dict[str, str]]:
    """An API key on file and a stand-in for the refill probe: what it was asked, and the answer it gives from now on."""
    from scripts.ticket_board import api_credits

    key = p.home / api_credits.DEFAULT_KEY_REL_PATH
    key.parent.mkdir(mode=0o700, parents=True)
    key.write_text("sk-ant-stand-in")
    key.chmod(0o600)
    asked: list[str] = []
    answer = {"status": "exhausted", "message": "Your credit balance is too low"}
    p.listener.api_credits_prober = lambda: (asked.append(answer["status"]), dict(answer))[1]
    return asked, answer


def moved(p: Tenant, limit: str, cli: str) -> tuple[str, int, list[str]]:
    """The role's primary runs out as its ticket arrives, and the role is on its fallback with it: the ticket, the hold,
    and the passes in the window, which go on being noted."""
    ticket = p.ticket()
    p.rate(ticket, 3)
    p.start_primary()
    seen = watch_window(p)
    number = p.quota(p.primary, limit=limit)
    p.until(lambda: p.fallback_state()["mode"] == "fallback", "the switch is recorded")
    check(cli in seen, f"passes came before that: {seen}")
    check(hold(p, number) == ("ended", "fallback_switched"), f"the hold says the role was moved: {hold(p, number)}")
    p.until(lambda: p.told_main(), "the fallback has the ticket")
    p.passes(2)
    check(p.running() == cli, f"on the fallback: {p.running()!r}")
    check(said_cleared(p) == {False}, "and nobody says it is cleared")
    seen.clear()
    return ticket, number, seen


def plan(p: Tenant) -> None:
    ticket, _number, _seen = moved(p, "five_hour", "agy")
    check(held(p, "claude"), "claude is still held")
    starts = p.helpers()
    ticket = next_ticket(p, ticket)
    check(p.running() == "agy" and not [s for s in p.helpers()[len(starts):] if not s.startswith("apply-model agy ")],
          f"the next ticket starts on the fallback, and claude is not tried: {p.helpers()}")
    p.hold_ends("claude")
    p.passes(2)
    check(p.running() == "agy" and said_cleared(p) == {True}, "cleared, and the ticket it is on goes on")
    next_ticket(p, ticket)
    check(p.running() == "claude" and p.fallback_state()["mode"] == "primary", f"back at the next one: {p.helpers()}")


def same_cli(p: Tenant) -> None:
    """Both panes are agy: seen from the pane alone the role was restarted, not reassigned."""
    moved(p, "gemini", "agy")
    check(held(p, "agy", "gemini") and not held(p, "agy", "claude"), "agy's Gemini models are held, its Claude ones are not")


def credits(p: Tenant) -> None:
    asked, answer = refill_probe(p)
    ticket, number, seen = moved(p, CREDITS, "claude")
    check(held(p, "claude-sdk", CREDITS) and p.fallback_state()["credits_allowance"]["held"] and not held(p, "claude"),
          f"the credits are held, the plan is not: {p.fallback_state()}")
    # The check fell due while the listener was down.
    p.hold_ends("claude-sdk")
    check(said_cleared(p) == {False}, "a check that is overdue is no refill")
    starts = p.helpers()
    ticket = next_ticket(p, ticket)
    check(asked == ["exhausted"], f"the probe went on, once: {asked}")
    check(p.running() == "claude" and not [s for s in p.helpers()[len(starts):] if not s.startswith("apply-model claude ")],
          f"the next ticket starts on the fallback, and the credits are not tried: {p.helpers()}")
    # Its fallback runs out as well, and that comes back before the credits do.
    p.sent.clear()
    second = p.quota("claude")
    p.until(lambda: p.running() == "agy" and p.told_main(), "the second fallback has the ticket")
    check("agy" in seen, f"passes came before that switch was recorded too: {seen}")
    p.hold_ends()
    p.passes(3)
    check(hold(p, second) == hold(p, number) == ("ended", "fallback_switched") and asked == ["exhausted"] * 2
          and said_cleared(p) == {False}, f"still waiting for the credits: {hold(p, number)} {asked} {said_cleared(p)}")
    starts = p.helpers()
    ticket = next_ticket(p, ticket)
    check(p.running() == "agy" and "restore" not in p.helpers()[len(starts):], f"on the second fallback: {p.helpers()}")
    answer["status"] = "available"
    p.hold_ends()
    p.passes(4)
    check(asked == ["exhausted", "exhausted", "available"] and hold(p, number) == ("ended", "credits_refilled")
          and said_cleared(p) == {True} and p.running() == "agy", f"the refill is seen once, during the ticket: {asked} {hold(p, number)}")
    next_ticket(p, ticket)
    check(p.running() == "claude-sdk" and p.fallback_state()["mode"] == "primary" and len(asked) == 3,
          f"and the next ticket is on the credits: {p.helpers()} {asked}")


def clear_main(p: Tenant) -> Any:
    """`switchyard clear-provider-hold main`, by the Director: what was answered, or the refusal."""
    try:
        return p.fixture.post_json(p.base, "/api/tickets/actions/clear_provider_hold",
                                   {"role": "main", "reason": "the account was refilled"}, caller="director")
    except AssertionError as refused:
        return refused


def cleared_overdue(p: Tenant) -> None:
    """`clear-provider-hold` while the role is on its fallback and the check of the credits has fallen due."""
    asked, _answer = refill_probe(p)
    ticket, number, _seen = moved(p, CREDITS, "claude")
    p.hold_ends("claude-sdk")
    # No listener pass from here to the command: one would ask the probe and set the next check ahead again.
    check(held(p, "claude-sdk", CREDITS) and not asked, f"overdue, and still held: {asked}")
    answered = clear_main(p)
    check(hold(p, number) == ("ended", "cleared: the account was refilled") and not held(p, "claude-sdk", CREDITS)
          and said_cleared(p) == {True}, f"the Director's command clears it: {hold(p, number)} {answered}")
    next_ticket(p, ticket)
    check(p.running() == "claude-sdk" and p.fallback_state()["mode"] == "primary" and not asked,
          f"and the next ticket is on the credits: {p.helpers()} {asked}")


def cleared_both(p: Tenant) -> None:
    """The same command when the fallback has run out too, with no further one: it has a hold of its own."""
    asked, _answer = refill_probe(p)
    _ticket, number, _seen = moved(p, CREDITS, "claude")
    own = p.quota("claude")
    p.passes(2)
    check(hold(p, own) == ("held", "") and p.running() == "claude", f"the fallback is held, and stays: {hold(p, own)}")
    p.hold_ends("claude-sdk")
    before = len(asked)
    check(held(p, "claude-sdk", CREDITS) and hold(p, number) == ("ended", "fallback_switched"),
          f"the credits are overdue, and still held: {hold(p, number)}")
    answered = clear_main(p)
    check(hold(p, own) == ("ended", "cleared: the account was refilled") and not held(p, "claude"),
          f"the Director's command clears the fallback's hold: {hold(p, own)} {answered}")
    check(hold(p, number) == ("ended", "cleared: the account was refilled") and not held(p, "claude-sdk", CREDITS)
          and len(asked) == before, f"and the overdue one of the credits with it: {hold(p, number)} {asked}")


#: A new agy pane that registers, and is gone before the helper answers.
LOST_AGAIN = """switched = helper.switch_role
def lost(*args, **kwargs):
    answer = switched(*args, **kwargs)
    if "agy" not in sys.argv: return answer
    time.sleep(2)
    config = launcher.load_project_config("pgu", kwargs["config_path"])
    launcher.subprocess.run(["tmux", "kill-session", "-t", "=pgu-main"], check=True)
    return {"status": "failed", "role": "main", "detail": "it went away", "pane_killed": True, "replacement": "none"}
helper.switch_role = lost"""


def failed(p: Tenant) -> None:
    ticket = p.ticket()
    p.rate(ticket, 3)
    p.start_primary()
    seen = watch_window(p)
    p.helper_also(LOST_AGAIN)
    number = p.quota("claude")
    p.until(lambda: p.loss() == (1, ""), "down until the hold ends")
    p.passes(4)
    check("agy" in seen, f"passes saw the new pane: {seen}")
    check(hold(p, number) == ("held", "") and held(p, "claude"), f"claude is still held: {hold(p, number)}")
    check([s.split()[0] for s in p.helpers()] == ["switch", "start"] and not p.alive(), f"and not tried: {p.helpers()}")
    p.hold_ends()
    p.until(lambda: p.told_main() and p.loss()[1] == "started", "back, with its ticket")
    p.passes(2)
    check(p.running() == "claude" and hold(p, number)[0] == "ended", f"on claude: {p.running()!r} {hold(p, number)}")


def handover(p: Tenant) -> None:
    _ticket, _number, seen = moved(p, "five_hour", "agy")
    p.hold_ends("claude")
    p.sent.clear()
    number = p.quota("agy", limit="gemini")
    p.until(lambda: p.running() == "claude" and p.fallback_state()["mode"] == "primary" and p.told_main(), "back on claude")
    p.passes(2)
    check("claude" in seen, f"passes came before the return was recorded: {seen}")
    check(hold(p, number) == ("ended", "fallback_switched") and held(p, "agy", "gemini"), f"agy is still held: {hold(p, number)}")


def late_record(p: Tenant) -> None:
    """The other order: a listener that does not know of the move ends the hold, and then the switch is recorded."""
    from scripts.ticket_board import role_session_loss

    known = role_session_loss.switching
    role_session_loss.switching = lambda *_a: False
    ended: list[tuple[str, str]] = []
    record = p.listener.refresh_workflow
    try:
        p.rate(p.ticket(), 3)
        p.start_primary()
        number = p.quota("claude")

        def seen(conn: Any) -> Any:
            ended.append(hold(p, number))
            return record(conn)

        p.listener.refresh_workflow = seen
        p.until(lambda: p.fallback_state()["mode"] == "fallback", "the switch is recorded")
    finally:
        role_session_loss.switching, p.listener.refresh_workflow = known, record
    check(("ended", "reassigned") in ended, f"the pane alone ended it: {ended}")
    check(hold(p, number) == ("ended", "fallback_switched") and held(p, "claude") and said_cleared(p) == {False},
          f"and the record put it right: {hold(p, number)}")
    # What else the pane alone calls the same move: another pane on the same CLI, or another session in it.
    for reason in ("replaced", "new_session"):
        number = ended_hold(p, "main", reason)
        record_switch(p, number)
        check(hold(p, number) == ("ended", "fallback_switched"), f"the record puts `{reason}` right too: {hold(p, number)}")
    # A hold the Director cleared during a switch does not come back when the switch is recorded.
    number = ended_hold(p, "main", "cleared: a reset was used")
    record_switch(p, number)
    check(hold(p, number) == ("ended", "cleared: a reset was used"), f"the record leaves a cleared hold alone: {hold(p, number)}")


def person(p: Tenant) -> None:
    """`switchyard set-role-runtime`: another CLI declared, and the pane started on it."""
    p.start_primary()
    number = p.quota("claude")
    p.passes(2)
    check(hold(p, number) == ("held", "") and p.running() == "claude", f"held, with no fallback to go to: {hold(p, number)}")
    from assigned_implementation_queue_test import workflow

    document = workflow(ROOT)
    for role in document["roles"]:
        if role["name"] == "main":
            role.update(runtime="codex", ephemeral=True)
    p.app.apply_workflow(document, expected_revision=2, dry_run=False, caller_role="director")
    entry = json.loads(p.config_path.read_text())
    entry["roles"][0].update(cli=["codex"], live_commands=["codex"], model=rig.MODELS["codex"])
    p.config_path.write_text(json.dumps(entry))
    p.config = p.launcher.load_project_config("pgu", p.config_path)
    p.role = next(r for r in p.config.roles if r.role == "main")
    p.tmux("kill-session", "-t", "=pgu-main")
    p.primary = "codex"
    p.start_primary()
    p.passes(2)
    check(hold(p, number) == ("ended", "reassigned") and not held(p, "claude"), f"it ends the hold: {hold(p, number)}")


def upgrade(p: Tenant) -> None:
    real = p.aconn.execute

    def switch(role: str, number: int, end_reason: str | None = None, allowance: str = "") -> None:
        real("INSERT INTO ticket_board.role_provider_fallbacks (role, fallback_index, primary_runtime, primary_model, "
             "primary_allowance, from_runtime, from_model, fallback_runtime, fallback_model, fallback_effort, "
             "fallback_allowance, reason, hold_id, ended_at, end_reason) VALUES (%s, 1, 'claude', '', %s, 'claude', '', 'agy', "
             "'m', '', '', 'provider_quota_hold', %s, CASE WHEN %s::text IS NULL THEN NULL ELSE clock_timestamp() END, %s)",
             (role, allowance, number, end_reason, end_reason))

    onward, back = "switched_to_next_fallback", "primary_hold_cleared"
    right: dict[int, str] = {}
    wrong: dict[int, str] = {}
    # main: its credits, then the first fallback, and now on the second. The check of the credits is overdue.
    mains = ((ended_hold(p, "main", "reassigned", CREDITS, "-2 hours"), onward),
             (ended_hold(p, "main", "reassigned"), None))
    for number, end in mains:
        switch("main", number, end, CREDITS)
        right[number] = "main"
    # app: on a fallback of the same CLI. Before that it had moved on once, and been back on its primary since.
    for reason, end, kept in (("reassigned", onward, wrong), ("reassigned", back, wrong), ("replaced", None, right)):
        number = ended_hold(p, "app", reason)
        switch("app", number, end)
        kept[number] = reason
    # ops: over since. audit: somebody cleared it. inspector: a person moved the role, and it is on no fallback.
    for role, reason, due in (("ops", "reassigned", "-1 hour"), ("audit", "cleared: a reset was used", "2 hours")):
        number = ended_hold(p, role, reason, due=due)
        switch(role, number)
        wrong[number] = reason
    wrong[ended_hold(p, "inspector", "reassigned")] = "reassigned"

    def look() -> dict[int, tuple[str, int]]:
        return {row[0]: (text(row[1]), row[2]) for row in real(
            "SELECT id, end_reason, jsonb_array_length(history) FROM ticket_board.provider_quota_holds").fetchall()}

    for _ in range(2):  # the second time there is nothing left to do
        p.fixture.run(["psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "-d", p.admin, "-f", str(MIGRATION)])
        found = look()
        check({n: found[n] for n in right} == {n: ("fallback_switched", 1) for n in right}, f"put right: {found} {right}")
        check({n: found[n] for n in wrong} == {n: (reason, 0) for n, reason in wrong.items()}, f"left alone: {found} {wrong}")
    check(held(p, "claude-sdk", CREDITS) and held(p, "claude"), "both of main's providers are held again")


AGY_CLAUDE = "claude-sonnet-5-5-high"
CASES = {plan: {"fallbacks": live.RANKED}, handover: {"fallbacks": live.RANKED}, failed: {"fallbacks": live.RANKED},
         late_record: {"fallbacks": live.RANKED}, upgrade: {"fallbacks": live.RANKED},
         same_cli: {"primary": "agy", "fallbacks": [{"runtime": "agy", "model": AGY_CLAUDE}]},
         credits: {"primary": "claude-sdk", "fallbacks": [{"runtime": "claude", "model": rig.MODELS["claude"], "effort": "high"},
                                                          {"runtime": "agy", "model": live.MEDIUM}]},
         cleared_overdue: {"primary": "claude-sdk",
                           "fallbacks": [{"runtime": "claude", "model": rig.MODELS["claude"], "effort": "high"}]},
         cleared_both: {"primary": "claude-sdk",
                        "fallbacks": [{"runtime": "claude", "model": rig.MODELS["claude"], "effort": "high"}]},
         person: {"fallbacks": []}}

if __name__ == "__main__":
    live.CASES = CASES
    raise SystemExit(live.main(__file__))
