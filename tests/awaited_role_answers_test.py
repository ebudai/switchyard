#!/usr/bin/env python3
"""SYRD-1276: a comment by the awaited role answers a wait; a Librarian that has answered is not asked again.

On SYRD-1273 the Director asked the Librarian with request-dependency, the Librarian answered in one comment four
minutes later, and was reminded twice more; the Director was told of an unresolved hand-off 26 minutes after the
answer. A wait ended when the awaited role acted, and a comment was no act -- but the Librarian may do nothing else
outside the Documentation stage.

On production-built boards (router_role_board_test's: schema.sql, the real migrations, rbac.sql, the HTTP server and
the real listener, only the panes stood in for), main first from a git archive, then this tree, fresh and upgraded.
Time passes by moving a wait's own times back: the listener reads the real clock.
"""

from __future__ import annotations

import io
import json
import os
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

import fixture_processes  # SYRD-1252: a scenario child dies with this test, its cleanup first

ROOT = Path(__file__).resolve().parents[1]
#: Main's commit this ticket is cut from: the before-run's tree.
BEFORE = "4956b96b84f4f17a1c5291572efdae78e6f5c1da"
MIGRATION = "pgu1155_syrd1276_awaited_role_answers.sql"
#: SYRD-1283 named the answer's time; SYRD-1290 reads from it on, for every comment of the answer.
NAMING = "pgu1168_syrd1290_answered_notice_reads_from_answer.sql"
CHECKS = 0


def check(condition: object, detail: object) -> None:
    global CHECKS
    assert condition, f"FAILED CHECK: {detail}"
    CHECKS += 1


def scenario(root: Path, upgrade_from: Path | None = None) -> dict:
    sys.path[:0] = [str(root), str(root / "tests")]
    from tmux_bus_isolation import isolate_tmux_bus

    isolate_tmux_bus()
    from board_stall_test import example, short
    from router_role_board_test import Board, temporary_cluster
    from scripts.ticket_board.documentation_gate import with_documentation_gate

    out: dict = {}

    with temporary_cluster(prefix="syrd1276-pg-") as cluster:
        document = with_documentation_gate(example(), librarian={"runtime": "claude", "template_role": "main"})
        board = Board(cluster, "answers", document, before=upgrade_from)
        try:
            from router_role_board_test import fixture

            def deliver(moment: bool = True) -> list[list[str]]:
                """Listener passes, every pane idle before each, until nothing more is due: [role, message]."""
                got: list[list[str]] = []
                if moment:
                    board.sql("UPDATE ticket_board.ticket_notification_queue SET next_attempt_at = clock_timestamp() "
                              "WHERE payload ? 'wait_answered' AND claimed_at IS NULL;")
                for _ in range(12):
                    board.busy.clear()
                    # A notice deferred behind another to the same pane is due again at once.
                    board.sql("UPDATE ticket_board.ticket_notification_queue SET next_attempt_at = clock_timestamp() "
                              "WHERE last_error IS NOT NULL AND claimed_at IS NULL AND next_attempt_at > clock_timestamp() "
                              "AND (kind <> 'awaiting_role' OR payload->>'step' = '1');")
                    batch = board.one_pass()
                    if not batch:
                        break
                    got += [[target.split(":")[0].removeprefix("pgu-"), message] for target, message in batch]
                return got

            def about(sent: list[list[str]], ticket: str) -> list[list[str]]:
                # An ephemeral role's first notice for a ticket comes after "/clear", behind its session's preamble.
                return [[role, message] for role, message in sent
                        if any(line.startswith((f"{ticket} -- ", f"{ticket}: ")) for line in message.splitlines())]

            def elapse(ticket: str, minutes: int) -> list[list[str]]:
                """`minutes` pass for this ticket's wait; what is then delivered about it."""
                back = f"interval '{minutes} minutes'"
                answered = ("awaiting_answered_at = awaiting_answered_at - " + back + ", "
                            if board.sql("SELECT count(*) FROM information_schema.columns WHERE column_name = "
                                         "'awaiting_answered_at';") == "1" else "")
                board.sql(f"UPDATE ticket_board.ticket_notification_state SET {answered}awaiting_since_at = "
                          f"awaiting_since_at - {back} WHERE ticket_id = '{ticket}';")

                def moved(column: str, at: str) -> str:
                    return (f"jsonb_set({column}, '{{{at}}}', to_jsonb((({column} #>> '{{{at}}}')::timestamptz - {back})))")

                board.sql("UPDATE ticket_board.ticket_notification_queue SET next_attempt_at = next_attempt_at - "
                          f"{back}, payload = jsonb_set({moved('payload', 'awaiting_since_at')}, '{{expires_at}}', "
                          f"to_jsonb((payload->>'expires_at')::timestamptz - {back})) "
                          f"WHERE ticket_id = '{ticket}' AND kind = 'awaiting_role';")
                board.sql(f"UPDATE ticket_board.notification_trace SET detail = {moved('detail', 'payload,awaiting_since_at')} "
                          f"WHERE ticket_id = '{ticket}' AND event = 'enqueue' AND kind = 'awaiting_role';")
                return about(deliver(), ticket)

            def ticket(number: int, state: str, assignee: str) -> str:
                t = f"PGU-{number}"
                fixture.seed_postgres_ticket(board.admin, t, title=f"Fixture {t}", state=state, assignee=assignee)
                deliver()
                return t

            def noted(key: object, t: str) -> None:
                """The time the ticket shows for its newest comment, which a notice about that comment names."""
                out.setdefault("at", {})[str(key)] = board.ticket(t)["comments"][-1]["ts"]

            def awaiting(t: str) -> str:
                return board.sql(f"SELECT awaiting_role FROM ticket_board.ticket_notification_state WHERE ticket_id = '{t}';")

            def act(t: str, action: str, actor: str, **payload) -> None:
                out.setdefault("writes", []).append([t, action, actor, short(board.act(t, action, actor, **payload))])

            def ask(t: str, actor: str, role: str) -> list[list[str]]:
                act(t, "request_dependency", actor, role=role, reason=f"Please look at this, {role}.")
                return about(deliver(), t)

            def say(t: str, actor: str, text: str = "Here is my answer.", **payload) -> list[list[str]]:
                act(t, "add_comment", actor, text=text, **payload)
                return about(deliver(), t)

            def later(t: str) -> list[list[str]]:
                """Everything the wait's own schedule still sends."""
                return elapse(t, 5) + elapse(t, 10) + elapse(t, 15) + elapse(t, 30)

            # -- SYRD-1273: the Director asks the Librarian about its own ticket in triage ----------------------------
            a = ticket(1, "analysis", "director")
            out["a_asked"] = ask(a, "director", "librarian")
            out["a_bystander"] = say(a, "audit", "Passing by.")
            out["a_answer"] = say(a, "librarian", "Five findings.")
            noted("a", a)
            out["a_awaiting"] = awaiting(a)
            out["a_later"] = later(a)
            out["a_second"] = say(a, "librarian", "And a sixth.")
            out["a_asked_again"] = ask(a, "director", "librarian")

            # -- an implementer comments: the asker is told once, the wait stands, the escalation counts from there ---
            b = ticket(2, "in_progress", "app")
            out["b_asked"] = ask(b, "app", "audit")
            out["b_answer"] = say(b, "audit", "I will look tomorrow.")
            noted("b", b)
            out["b_awaiting"] = awaiting(b)
            out["b_after_10"] = elapse(b, 10)
            time.sleep(1.1)  # a comment's time is to the second: the second answer must not share the first's
            out["b_second"] = say(b, "audit", "Still tomorrow.")
            noted("b_second", b)
            out["b_after_29"] = elapse(b, 29)
            out["b_after_31"] = elapse(b, 2)
            out["b_after_all"] = later(b)
            out["b_awaiting_end"] = awaiting(b)
            out["b_asked_again"] = ask(b, "app", "audit")
            out["b_reminded_again"] = elapse(b, 5)
            out["b_answer_again"] = say(b, "audit", "Now I have looked.")
            noted("b_again", b)

            # -- nobody answers: everything as before -------------------------------------------------------------------
            c = ticket(3, "audit", "audit")
            out["c_asked"] = ask(c, "audit", "ops")
            out["c_later"] = [elapse(c, 5), elapse(c, 10), elapse(c, 15)]

            # -- a comment made before the role was told answers nothing -------------------------------------------------
            d = ticket(4, "analysis", "director")
            act(d, "request_dependency", "director", role="ops", reason="Which host?")
            act(d, "add_comment", "ops", text="An unrelated note.")
            out["d_first"] = about(deliver(), d)
            out["d_after_5"] = elapse(d, 5)

            # -- the Director is the one awaited: told of the answer once, in place of the ordinary comment notice -----
            e = ticket(5, "inspection", "inspector")
            out["e_asked"] = ask(e, "inspector", "director")
            out["e_answer"] = say(e, "director", "Yes, go on.", urgent=True)
            out["e_second"] = say(e, "director", "One more thing.")
            out["e_later"] = later(e)

            # -- the Director asks the ticket's own owner: the Director is told ----------------------------------------
            f = ticket(6, "in_progress", "ops")
            out["f_asked"] = ask(f, "director", "ops")
            out["f_answer"] = say(f, "ops", "It is the staging host.")
            noted("f", f)
            out["f_later"] = later(f)

            # -- the answer comes while the listener holds the escalation: the old version cannot be discarded --------
            g = ticket(7, "analysis", "director")
            out["g_asked"] = ask(g, "director", "audit")
            step4 = f"ticket_id = '{g}' AND kind = 'awaiting_role' AND payload->>'step' = '4'"
            board.sql("UPDATE ticket_board.ticket_notification_queue SET claimed_at = clock_timestamp(), "
                      f"claimed_revision = revision WHERE {step4};")
            claimed = board.sql(f"SELECT id FROM ticket_board.ticket_notification_queue WHERE {step4};")
            act(g, "add_comment", "audit", text="Looking.")
            board.sql(f"SELECT ticket_board.discard_notification({claimed}, 'stale_notification');", board.listener_url)
            out["g_escalation"] = json.loads(board.sql(
                "SELECT coalesce(json_agg(json_build_array(claimed_at IS NULL, round(extract(epoch FROM next_attempt_at "
                f"- clock_timestamp()) / 60))), '[]')::text FROM ticket_board.ticket_notification_queue WHERE {step4};"))
            out["g_reminders_left"] = board.sql(
                f"SELECT string_agg(payload->>'step', ',') FROM ticket_board.ticket_notification_queue WHERE ticket_id = '{g}' "
                "AND kind = 'awaiting_role';")

            # -- a reminder claimed before the answer is asked again before it is sent ----------------------------------
            h = ticket(8, "analysis", "director")
            out["h_asked"] = ask(h, "director", "app")
            if upgrade_from is not None or root == ROOT:
                board.sql("UPDATE ticket_board.ticket_notification_state SET awaiting_answered_at = clock_timestamp() "
                          f"WHERE ticket_id = '{h}';")
                out["h_later"] = [elapse(h, 5), elapse(h, 10)]

            # -- a second comment before the answer is read does not replace it ----------------------------------------
            i = ticket(9, "inspection", "inspector")
            out["i_asked"] = ask(i, "inspector", "director")
            act(i, "add_comment", "director", text="Yes.", urgent=True)
            out["i_both"] = say(i, "director", "And hurry.", urgent=True)

            # -- a held review its owner approved waits for who takes it next: that role's comment answers nothing --------
            j = ticket(10, "audit", "audit")
            board.app.update_ticket(j, {"manually_controlled": True}, caller_role="director")
            act(j, "audit_sign_off", "audit", text="Approved.")
            out["j_awaiting"] = awaiting(j)
            out["j_handed"] = about(deliver(), j)
            out["j_later"] = elapse(j, 5)
            out["j_comment"] = say(j, "director", "Noted.")

            # -- the answer is held a moment; a clear that follows says it all; the Librarian's is not held -----------
            k = ticket(11, "analysis", "director")
            out["k_asked"] = ask(k, "director", "audit")
            act(k, "add_comment", "audit", text="Done, clearing.")
            out["k_at_once"] = about(deliver(moment=False), k)
            out["k_held_seconds"] = float(board.sql(
                "SELECT coalesce(max(extract(epoch FROM next_attempt_at - clock_timestamp())), 0) FROM "
                f"ticket_board.ticket_notification_queue WHERE ticket_id = '{k}' AND payload ? 'wait_answered';"))
            act(k, "clear_awaiting_role", "audit")
            board.sql("UPDATE ticket_board.ticket_notification_queue SET next_attempt_at = clock_timestamp() "
                      f"WHERE ticket_id = '{k}' AND kind = 'ticket_update';")
            out["k_cleared"] = about(deliver(), k)
            m = ticket(12, "analysis", "director")
            out["m_asked"] = ask(m, "director", "librarian")
            act(m, "add_comment", "librarian", text="One finding.")
            out["m_at_once"] = about(deliver(moment=False), m)

            # -- a newer wait starts before the answer is read: the notice speaks of the comment, not of that wait ------
            def overtaken(number: int, owner: str, first: str, answerer: str, asker: str, second: str) -> list[list[str]]:
                t = ticket(number, "in_progress" if owner != "director" else "analysis", owner)
                ask(t, owner, first)
                act(t, "add_comment", first, text="Answer.")
                noted(number, t)
                time.sleep(1.1)  # the newer wait's own comment must not share the answer's second
                act(t, "request_dependency", asker, role=second, reason="One more question.")
                got = about(deliver(), t)
                out.setdefault("overtaken_wait", {})[t] = awaiting(t)
                return got

            chain = ticket(13, "analysis", "director")
            ask(chain, "director", "app")
            act(chain, "request_dependency", "app", role="ops", reason="Ops knows this.")
            noted(13, chain)
            out["passed_on"] = about(deliver(), chain)
            out["asked_same"] = overtaken(14, "director", "audit", "audit", "director", "audit")
            out["asked_other"] = overtaken(15, "director", "audit", "audit", "director", "ops")
            lib = ticket(16, "analysis", "director")
            ask(lib, "director", "librarian")
            act(lib, "add_comment", "librarian", text="One finding.")
            noted(16, lib)
            time.sleep(1.1)
            act(lib, "request_dependency", "director", role="librarian", reason="And the guide?")
            out["asked_librarian"] = about(deliver(), lib)

            # The newer wait cleared again before the reworded notice is read: the clear's wake says it.
            gone = ticket(17, "analysis", "director")
            ask(gone, "director", "audit")
            act(gone, "add_comment", "audit", text="Answer.")
            act(gone, "request_dependency", "director", role="ops", reason="Ops too.")
            act(gone, "clear_awaiting_role", "ops")
            board.sql("UPDATE ticket_board.ticket_notification_queue SET next_attempt_at = clock_timestamp() "
                      f"WHERE ticket_id = '{gone}' AND kind = 'ticket_update';")
            out["overtaken_cleared"] = about(deliver(), gone)

            # A listener holding the old words cannot settle the reworded row.
            held = ticket(18, "analysis", "director")
            ask(held, "director", "audit")
            act(held, "add_comment", "audit", text="Answer.")
            row = f"ticket_id = '{held}' AND payload ? 'wait_answered'"
            board.sql("UPDATE ticket_board.ticket_notification_queue SET claimed_at = clock_timestamp(), "
                      f"claimed_revision = revision WHERE {row};")
            claimed = board.sql(f"SELECT coalesce(max(id), 0) FROM ticket_board.ticket_notification_queue WHERE {row};")
            act(held, "request_dependency", "director", role="ops", reason="Ops too.")
            board.sql(f"SELECT ticket_board.discard_notification({claimed}, 'stale_notification');", board.listener_url)
            out["held_row"] = board.sql(f"SELECT count(*) FILTER (WHERE claimed_at IS NULL) FROM "
                                        f"ticket_board.ticket_notification_queue WHERE {row};")

            # The listener's own check: words about a wait that is not the one standing are not sent.
            for number, ends in ((19, "false"), (20, "true")):
                old = ticket(number, "analysis", "director")
                who = "librarian" if ends == "true" else "audit"
                ask(old, "director", who)
                act(old, "add_comment", who, text="Answer.")
                if ends == "true":
                    act(old, "request_dependency", "director", role="ops", reason="Ops too.")
                board.sql("UPDATE ticket_board.ticket_notification_queue SET payload = payload || "
                          f"'{{\"awaiting_since_at\": \"2000-01-01T00:00:00+00:00\", \"ends_wait\": {ends}}}'::jsonb "
                          f"WHERE ticket_id = '{old}' AND payload ? 'wait_answered';")
                out.setdefault("wrong_wait", []).append(about(deliver(), old))

            # -- told means the awaited role was sent the notice: not the Director its escalation ------------------------
            n = ticket(21, "analysis", "director")
            act(n, "request_dependency", "director", role="ops", reason="Which host?")
            board.sql("DELETE FROM ticket_board.ticket_notification_queue WHERE kind = 'awaiting_role' "
                      f"AND ticket_id = '{n}' AND payload->>'step' <> '4';")
            out["n_escalated"] = elapse(n, 30)
            out["n_comment"] = say(n, "ops")
            # ... and a notice typed but not witnessed as submitted was sent all the same.
            p = ticket(22, "analysis", "director")
            board.listener.submission_witness = lambda _target, _since: False
            try:
                out["p_asked"] = ask(p, "director", "ops")
                out["p_events"] = board.sql(
                    "SELECT string_agg(DISTINCT event, ',') FROM ticket_board.notification_trace "
                    f"WHERE ticket_id = '{p}' AND kind = 'awaiting_role' AND event LIKE 'send%';")
            finally:
                board.listener.submission_witness = lambda target, _since: any(t == target for t, _m in board.sent)
            out["p_answer"] = say(p, "ops")

            # -- asked back: the newer wait names the answered notice's own reader, and its hand-off says what to do -----
            for number, state, owner, asker, asked, back in (
                    (23, "analysis", "director", "director", "audit", "director"),
                    (24, "inspection", "inspector", "inspector", "audit", "inspector"),
                    (25, "audit", "audit", "director", "audit", "director")):
                t = ticket(number, state, owner)
                ask(t, asker, asked)
                out.setdefault("asked_back", []).append([back, ask(t, asked, back), awaiting(t)])

            # ... also when an earlier newer wait had already reworded it.
            twice = ticket(26, "analysis", "director")
            ask(twice, "director", "audit")
            act(twice, "add_comment", "audit", text="Answer.")
            act(twice, "request_dependency", "director", role="ops", reason="Ops too.")
            act(twice, "request_dependency", "ops", role="director", reason="Which one?")
            out["asked_back_later"] = about(deliver(), twice)

            # -- a held review approved without a sign-off column: Documentation's, decided by the Librarian ----------------
            doc = ticket(27, "documentation", "librarian")
            board.app.update_ticket(doc, {"manually_controlled": True}, caller_role="director")
            act(doc, "documentation_no_change", "librarian", reason="No change needed.")
            out["doc_awaiting"] = awaiting(doc)
            out["doc_handed"] = about(deliver(), doc)
            out["doc_comment"] = say(doc, out["doc_awaiting"] or "audit", "Noted.")
            out["doc_later"] = elapse(doc, 5)

            if upgrade_from is not None:
                out["migrations"] = board.sql("SELECT count(*) FROM ticket_board.schema_migrations "
                                              f"WHERE name IN ('{MIGRATION}', '{NAMING}');")
        finally:
            board.close()
    return out


def tree_at(commit: str, into: Path) -> Path:
    into.mkdir(parents=True)
    archive = subprocess.run(["git", "-C", str(ROOT), "archive", commit, "scripts", "config", "examples", "tests",
                              "skills", "docs"], check=True, capture_output=True).stdout
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(into, filter="data")
    return fixture_processes.keep_historical_panes_with_their_child(into)  # SYRD-1252


def run(tree: Path, upgrade_from: Path | None = None) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("TICKET_BOARD_", "PGU_TICKET_BOARD_", "DIRECTORCTL",
                                                                     "TMUX"))}
    child = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--scenario", str(tree),
                            *([str(upgrade_from)] if upgrade_from else [])],
                           capture_output=True, text=True, env={**env, "PYTHONDONTWRITEBYTECODE": "1"}, timeout=900,
                           stdin=subprocess.DEVNULL, cwd=str(tree),
                           preexec_fn=fixture_processes.child_dies_with_this_process(signal.SIGTERM))  # SYRD-1252
    assert child.returncode == 0, child.stdout[-2000:] + child.stderr[-4000:]
    return json.loads(child.stdout.strip().splitlines()[-1])


def roles(sent: list[list[str]]) -> list[str]:
    return [role for role, _message in sent]


ESCALATED = "Unresolved handoff escalated to director"


def common(got: dict) -> None:
    """What main and this tree agree on."""
    check(all(w[3] == "ok" for w in got["writes"]), f"every write is accepted: {[w for w in got['writes'] if w[3] != 'ok']}")
    for key, role in (("a_asked", "librarian"), ("b_asked", "audit"), ("c_asked", "ops"), ("e_asked", "director"),
                      ("f_asked", "ops"), ("g_asked", "audit"), ("h_asked", "app")):
        # (A Director's request also tells the ticket's owner of its comment.)
        check([r for r, m in got[key] if "New handoff." in m] == [role], f"{key}: the wait reaches {role}: {got[key]}")
    check(got["a_bystander"] == [], f"another role's comment tells nobody: {got['a_bystander']}")
    later = got["c_later"]
    check([roles(x) for x in later] == [["ops"], ["ops"], ["director"]]
          and "Handoff remains unresolved." in later[0][0][1] and f"{ESCALATED} after 30 minutes." in later[2][0][1],
          f"nobody answers: reminded at 5 and 15 minutes, the Director at 30: {later}")
    check([role for role, m in got["d_first"] if "New handoff." in m] == ["ops"] and roles(got["d_after_5"]) == ["ops"]
          and not any("answered" in m for _r, m in got["d_first"] + got["d_after_5"]),
          f"a comment made before the role was told answers nothing: {got['d_first']} {got['d_after_5']}")


def before(got: dict) -> None:
    common(got)
    check(got["a_answer"] == [] and got["a_awaiting"] == "librarian",
          f"main: the Librarian's answer tells nobody and ends nothing: {got['a_answer']}")
    check(roles(got["a_later"]) == ["librarian", "librarian", "director"] and f"{ESCALATED} after 30" in got["a_later"][2][1],
          f"main: SYRD-1273, it is reminded twice more and the Director told of an unresolved hand-off: {got['a_later']}")
    check(got["b_answer"] == [] and roles(got["b_after_10"]) == ["audit"],
          f"main: the asker hears nothing and audit is reminded: {got['b_answer']} {got['b_after_10']}")


def candidate(got: dict) -> None:
    common(got)
    at = got["at"]
    # -- the Librarian
    check(got["a_asked"][0][1].endswith("Your comment answers it and ends the wait."),
          f"the reminder says what the Librarian's comment does: {got['a_asked']}")
    a = f"PGU-1: librarian answered your wait: read its comments from {at['a']} on, then act; the wait has ended. -- Fixture PGU-1"
    check(got["a_answer"] == [["director", a]], f"the Director is told once, at once: {got['a_answer']}")
    check(got["a_awaiting"] == "" and got["a_later"] == [],
          f"the wait has ended: no reminder, no escalation: {got['a_awaiting']!r} {got['a_later']}")
    check(not any("answered" in m for _r, m in got["a_second"]), f"a later comment is no second answer: {got['a_second']}")
    check(roles(got["a_asked_again"]) == ["librarian"], f"asked again, it is told again: {got['a_asked_again']}")
    # -- an implementer
    check("comment: these reminders stop and app is told." in got["b_asked"][0][1],
          f"the reminder says what a comment does: {got['b_asked']}")
    def answered(number: int, who: str, key: str) -> str:
        return (f"PGU-{number}: {who} answered your wait: read its comments from {at[key]} on, then act or clear-awaiting-role. "
                f"-- Fixture PGU-{number}")

    check(got["b_answer"] == [["app", answered(2, "audit", "b")]],
          f"the asker is told once who answered, and when: {got['b_answer']}")
    # SYRD-1290, Audit's case: the notice names the first comment, and a later one before the owner looks is the same answer.
    check(got["b_second"] == [] and at["b_second"] > at["b"],
          f"the second comment is no notice, and it is later than the time named: {at['b']} then {at['b_second']}: "
          f"{got['b_second']}")
    check(got["b_awaiting"] == "audit" == got["b_awaiting_end"], f"the wait still stands: {got['b_awaiting']!r}")
    check(got["b_after_10"] == [] and got["b_second"] == [],
          f"no reminder to audit, and nothing more to app: {got['b_after_10']} {got['b_second']}")
    check(got["b_after_29"] == [], f"29 minutes after the last comment, no escalation yet: {got['b_after_29']}")
    check(roles(got["b_after_31"]) == ["director"]
          and f"{ESCALATED} 30 minutes after audit last commented." in got["b_after_31"][0][1],
          f"30 minutes after its last comment the Director hears: {got['b_after_31']}")
    check(got["b_after_all"] == [], f"and only once: {got['b_after_all']}")
    check(roles(got["b_asked_again"]) == ["audit"] and roles(got["b_reminded_again"]) == ["audit"],
          f"asked again after its answer, it is asked and reminded anew: {got['b_asked_again']} {got['b_reminded_again']}")
    check(got["b_answer_again"] == [["app", answered(2, "audit", "b_again")]],
          f"and that answer is told too, by its own time: {got['b_answer_again']}")
    # -- the Director awaited: an urgent comment, one notice
    check([r for r, _m in got["e_answer"]] == ["inspector"] and "director answered your wait" in got["e_answer"][0][1],
          f"one notice, not also 'new comment': {got['e_answer']}")
    check(roles(got["e_second"]) == ["inspector"] and "new comment" in got["e_second"][0][1],
          f"a second comment is told as any Director comment: {got['e_second']}")
    check(roles(got["e_later"]) == ["director"] and "after director last commented." in got["e_later"][0][1],
          f"the Director's own unanswered wait still escalates: {got['e_later']}")
    check([r for r, _m in got["i_both"]] == ["inspector", "inspector"]
          and sum("director answered your wait" in m for _r, m in got["i_both"]) == 1
          and sum("new comment" in m for _r, m in got["i_both"]) == 1,
          f"the answer is not replaced by the next comment's notice: {got['i_both']}")
    check(got["j_awaiting"] == "director" and [r for r, m in got["j_handed"] if "New handoff." in m] == ["director"],
          f"the held approval waits on the Director, who is told: {got['j_awaiting']!r} {got['j_handed']}")
    check(not any("answered" in m for _r, m in got["j_comment"]) and any("new comment" in m for _r, m in got["j_comment"]),
          f"its comment is an ordinary one, not an answer to the reviewer: {got['j_comment']}")
    # -- a newer wait
    def newer(number: int, who: str, on: str) -> str:
        return (f"PGU-{number}: {who} answered an earlier wait: read its comments from {at[str(number)]} on. A newer wait on "
                f"{on} stands; leave it. -- Fixture PGU-{number}")

    for key, number, who, on in (("passed_on", 13, "app", "ops"), ("asked_same", 14, "audit", "audit"),
                                 ("asked_other", 15, "audit", "ops"), ("asked_librarian", 16, "librarian", "librarian")):
        told = [m for r, m in got[key] if r == "director" and "answered" in m]
        check(told == [newer(number, who, on)],
              f"{key}: told of the comment, not to clear the new wait nor that it ended: {got[key]}")
    check(not any("answered" in m for _r, m in got["overtaken_cleared"])
          and any("the wait on ops was cleared" in m for _r, m in got["overtaken_cleared"]),
          f"the newer wait cleared: the clear's wake alone: {got['overtaken_cleared']}")
    check(got["held_row"] == "1", f"the reworded row outlives the old version's discard: {got['held_row']}")
    check([[m for _r, m in sent if "answered" in m] for sent in got["wrong_wait"]] == [[], []],
          f"words about another wait are not sent: {got['wrong_wait']}")
    # -- asked back
    for back, sent, standing in got["asked_back"]:
        mine = [m for r, m in sent if r == back]
        check(standing == back and len(mine) == 1 and "New handoff." in mine[0],
              f"asked back, {back} is handed the wait and told nothing about leaving it: {standing!r} {sent}")
    own = [m for r, m in got["asked_back"][0][1] if r == "director"][0]
    check(own.endswith("comment: these reminders stop."),
          f"the Director asked back on its own ticket is promised no notice to anybody: {own}")
    mine = [m for r, m in got["asked_back_later"] if r == "director"]
    check(len(mine) == 1 and "New handoff." in mine[0], f"nor by a notice reworded before: {got['asked_back_later']}")
    # -- held in Documentation: no sign-off column, only the deferred decision
    doc = got["doc_handed"] + got["doc_comment"] + got["doc_later"]
    check(got["doc_awaiting"] and got["doc_handed"] and got["doc_later"]
          and not any("these reminders stop" in m or "answers it" in m or "answered" in m for _r, m in doc),
          f"a held, decided review: the reminder promises nothing and the comment answers nothing: "
          f"{got['doc_awaiting']!r} {doc}")
    check(roles(got["doc_later"]) == [got["doc_awaiting"]], f"and the reminders go on: {got['doc_later']}")
    # -- told
    check(roles(got["n_escalated"]) == ["director"] and not any("answered" in m for _r, m in got["n_comment"]),
          f"the Director's escalation is not the awaited role being told: {got['n_escalated']} {got['n_comment']}")
    check("send_unconfirmed" in got["p_events"].split(",") and "send" not in got["p_events"].split(",")
          and [r for r, m in got["p_answer"] if "ops answered your wait" in m] == ["director"],
          f"an unwitnessed send told it: {got['p_events']} {got['p_answer']}")
    # -- the held, approved review's reminder promises nothing
    check(got["j_handed"] and got["j_later"] and not any("these reminders stop" in m or "answers it" in m
                                                          for _r, m in got["j_handed"] + got["j_later"]),
          f"no word of what a comment does where it does nothing: {got['j_handed']} {got['j_later']}")
    # -- the moment
    check(got["k_at_once"] == [] and 25 < got["k_held_seconds"] <= 30,
          f"the answer is held a moment: {got['k_at_once']} {got['k_held_seconds']}")
    check(roles(got["k_cleared"]) == ["director"] and "the wait on audit was cleared" in got["k_cleared"][0][1],
          f"commented and cleared: one notice, the clear's: {got['k_cleared']}")
    check(roles(got["m_at_once"]) == ["director"] and "librarian answered your wait" in got["m_at_once"][0][1],
          f"the Librarian's answer ends the wait and is not held: {got['m_at_once']}")
    # -- the owner awaited
    check(got["f_answer"] == [["director", answered(6, "ops", "f")]], f"the owner was asked, so the Director is told: {got['f_answer']}")
    check(roles(got["f_later"]) == ["director"], f"only the escalation is left: {got['f_later']}")
    # -- races
    check(got["g_escalation"] == [[True, 30]] and got["g_reminders_left"] == "4",
          f"the claimed escalation is kept, 30 minutes on, and the reminders are gone: {got['g_escalation']} "
          f"{got['g_reminders_left']}")
    check(got["h_later"] == [[], []], f"a reminder already queued is not sent after an answer: {got['h_later']}")
    if "migrations" in got:
        check(got["migrations"] == "2", f"main's board takes this tree's two migrations once each: {got['migrations']}")


def mirrors() -> None:
    """schema.sql's last copy of each function is its newest migration's, so fresh and upgraded boards agree."""
    schema = (ROOT / "scripts/ticket_board/schema.sql").read_text()
    # SYRD-1282: the reminder's and the answer's reader moved to the newest migration, which holds both bodies.
    for migration_name, names in (
            (MIGRATION, ("wait_follows_approval", "set_awaiting_role", "add_comment")),
            (NAMING, ("answer_awaiting_role", "reword_overtaken_answers")),
            ("pgu1165_syrd1282_awaited_answer_recipient.sql", ("enqueue_awaiting_role_handoff",))):
        migration = (ROOT / "scripts/ticket_board/migrations" / migration_name).read_text()
        for name in names:
            at = schema.rindex(f"CREATE OR REPLACE FUNCTION ticket_board.{name}(")
            body = schema[at:schema.index("\n$$;", schema.index("AS $$", at))]
            check(body in migration, f"schema.sql's last {name} is {migration_name}'s")


def main() -> int:
    if len(sys.argv) in (3, 4) and sys.argv[1] == "--scenario":
        print(json.dumps(scenario(Path(sys.argv[2]), Path(sys.argv[3]) if len(sys.argv) == 4 else None), default=str))
        return 0
    with tempfile.TemporaryDirectory(prefix="syrd1276-before.", dir="/tmp") as tmp:
        main_tree = tree_at(BEFORE, Path(tmp) / "before")
        if os.environ.get("SYRD1276_MUTATION_SKIP_BEFORE") != "1":
            before(run(main_tree))
        mirrors()
        candidate(run(ROOT))
        candidate(run(ROOT, main_tree))
    print(f"awaited_role_answers_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
