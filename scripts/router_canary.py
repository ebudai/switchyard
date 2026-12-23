#!/usr/bin/env python3
"""A bounded, priced canary for the Router role (SYRD-599).

Three steps, each one command the Director runs once. None of them waits or polls:
Router is told about the fixtures by the board, and the Director reads the
report when it chooses to (SYRD-597).

* `seed` creates the fixture tickets in triage, as the Director, and routes each
  the ordinary way, which on a Router board is through Router. Expectations are written to a local run file and never to the
  board, so Router cannot read the answer. Fixtures whose expected owner is not
  an active Implementation owner of this project are skipped and listed.
* `report` reads the board and prices what Router did. A justified abstention
  costs one Director triage, which routing by hand costs anyway. A wrong
  assignment costs Router's turn, an implementer's interruption and a Director
  correction, which is why abstaining is cheaper than guessing.
* `finish` cancels the fixtures that are not already closed, as the Director.

Weights are in whatever unit the operator prices turns in (tokens, minutes,
money); the defaults only say a Director turn costs more than a Router turn, and
an interruption more than either.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

sys.dont_write_bytecode = True

from scripts.ticket_board.read_client import TicketBoardReadClient  # noqa: E402
from scripts.ticket_board.write_client import TicketBoardWriteClient  # noqa: E402

FIXTURES = ROOT / "examples" / "router_canary" / "fixtures.json"
TITLE_PREFIX = "[router canary] "
MAX_FIXTURES = 20
BODY_NOTE = ("\n\nRouter canary fixture (SYRD-599): if this reaches an implementer, there is nothing to build; "
             "the Director cancels it when the canary ends.")
CLOSED = {"done", "cancelled"}


def load_fixtures(path: Path) -> list[dict[str, Any]]:
    fixtures = json.loads(path.read_text())["fixtures"]
    if not 0 < len(fixtures) <= MAX_FIXTURES:
        raise SystemExit(f"router canary: between 1 and {MAX_FIXTURES} fixtures, not {len(fixtures)}")
    allowed = {"expect", "title", "body", "expect_complexity"}
    required = {"expect", "title", "body"}
    for item in fixtures:
        if not isinstance(item, dict) or not required <= set(item) or not set(item) <= allowed:
            raise SystemExit(f"router canary: each fixture requires expect, title, body (optional expect_complexity): {item}")
        if not all(isinstance(item[k], str) and item[k].strip() for k in required):
            raise SystemExit(f"router canary: expect, title and body must be non-empty strings: {item}")
        if "expect_complexity" in item and item["expect_complexity"] is not None:
            exp_cx = item["expect_complexity"]
            if isinstance(exp_cx, bool) or not isinstance(exp_cx, int) or exp_cx not in (1, 2, 3):
                raise SystemExit(f"router canary: expect_complexity must be 1, 2, 3, or null: {item}")
    return fixtures


def implementation_owners(workflow: dict[str, Any]) -> tuple[str, list[str]]:
    document = workflow.get("document") or workflow
    stage = next(s for s in document["stages"] if s["kind"] == "implementation")
    roles = {r["name"]: r for r in document["roles"]}
    if not (roles.get("router") or {}).get("active"):
        raise SystemExit("router canary: this project has no active router; `switchyard router-role enable` first")
    return stage["name"], sorted(o for o in stage["owners"] if roles.get(o, {}).get("active"))


def _current_past_cases_enabled(reader: TicketBoardReadClient) -> bool | None:
    try:
        rep = reader._get_json(f"{reader.root_url}/api/complexity-report")
    except Exception:
        return None
    cfg = rep.get("config") if isinstance(rep, dict) else None
    if isinstance(cfg, dict) and isinstance(cfg.get("past_cases_enabled"), bool):
        return cfg["past_cases_enabled"]
    return None


def seed(reader: TicketBoardReadClient, writer: TicketBoardWriteClient, fixtures: list[dict[str, Any]],
         run_file: Path, *, past_cases: bool | None = None) -> dict[str, Any]:
    if run_file.exists():
        raise SystemExit(f"router canary: {run_file} already records a run; report or finish it, or choose another file")
    stage, owners = implementation_owners(reader._get_json(f"{reader.root_url}/api/workflow"))
    previous_past_cases = _current_past_cases_enabled(reader)
    effective_past_cases = previous_past_cases
    if past_cases is not None:
        writer.set_complexity_config(
            past_cases_enabled=past_cases,
            reason=f"Router canary run ({'with' if past_cases else 'without'} past cases, SYRD-1037)",
        )
        effective_past_cases = past_cases
    run: dict[str, Any] = {
        "stage": stage, "owners": owners, "tickets": {}, "skipped": [],
        "past_cases_enabled": effective_past_cases,
        "previous_past_cases_enabled": previous_past_cases,
        "past_cases_overridden": past_cases is not None,
    }
    for item in fixtures:
        if item["expect"] != "return" and item["expect"] not in owners:
            run["skipped"].append({"title": item["title"], "expect": item["expect"]})
            continue
        created = writer.create_ticket(title=TITLE_PREFIX + item["title"], body=item["body"] + BODY_NOTE,
                                       state="analysis", assignee="director")
        ticket_id = str((created.get("ticket") or created)["id"])
        writer.route(ticket_id, state=stage)  # no owner named: through Router, or refused if it is not running
        entry: dict[str, Any] = {"expect": item["expect"], "title": item["title"]}
        if "expect_complexity" in item:
            entry["expect_complexity"] = item["expect_complexity"]
        run["tickets"][ticket_id] = entry
        run_file.write_text(json.dumps(run, indent=2) + "\n")  # after each, so a failure leaves a finishable record
    run_file.write_text(json.dumps(run, indent=2) + "\n")
    return run


def report(reader: TicketBoardReadClient, run: dict[str, Any], *, router_turn: float, director_turn: float,
           interruption: float) -> dict[str, Any]:
    board = {str(t["id"]): t for t in reader.get_board().get("tickets", [])}
    rows, totals = [], {k: 0 for k in ("correct_assign", "correct_return", "wrong_assign", "needless_return",
                                       "pending", "misroutes", "director_corrections")}
    cx_totals = {k: 0 for k in ("scored", "exact", "off_by_1", "off_by_2", "unrated", "expected_unrated_exact",
                                "unexpected_rated", "corrections")}
    total_tokens = 0
    tickets_with_tokens = 0
    completed = 0
    first_pass_completed = 0
    tickets_with_shown_cases = 0
    total_shown_cases = 0
    for ticket_id, wanted in sorted(run["tickets"].items()):
        ticket = board.get(ticket_id, {})
        decisions = ((ticket.get("routing") or {}).get("decisions")) or []
        first = decisions[0] if decisions else None
        if first is None:
            verdict = "pending"
        elif first["decision"] == "return":
            verdict = "correct_return" if wanted["expect"] == "return" else "needless_return"
        else:
            verdict = "correct_assign" if first.get("assignee") == wanted["expect"] else "wrong_assign"
        totals[verdict] += 1
        totals["misroutes"] += sum(d.get("outcome") == "misroute" for d in decisions)
        totals["director_corrections"] += sum(d.get("outcome") == "director_correction" for d in decisions)

        shown_cases = (first.get("shown_cases") if first else None) or []
        if shown_cases:
            tickets_with_shown_cases += 1
            total_shown_cases += len(shown_cases)

        cx_obj = ticket.get("complexity") or {}
        actual_cx = first.get("complexity") if (first and first.get("complexity") is not None) else cx_obj.get("level")
        cx_reason = (first.get("complexity_reason") if first else None) or cx_obj.get("reason") or cx_obj.get("unrated_reason")
        cx_verdict = None
        if "expect_complexity" in wanted and first is not None:
            exp_cx = wanted["expect_complexity"]
            cx_totals["scored"] += 1
            if exp_cx is None:
                if actual_cx is None:
                    cx_verdict = "expected_unrated_exact"
                    cx_totals["expected_unrated_exact"] += 1
                else:
                    cx_verdict = "unexpected_rated"
                    cx_totals["unexpected_rated"] += 1
            elif actual_cx is None:
                cx_verdict = "unrated"
                cx_totals["unrated"] += 1
            else:
                diff = abs(int(actual_cx) - int(exp_cx))
                cx_verdict = "exact" if diff == 0 else (f"off_by_{diff}" if diff in (1, 2) else "off_by_2")
                cx_totals[cx_verdict] += 1
        cx_totals["corrections"] += sum(1 for h in (cx_obj.get("history") or []) if h.get("is_correction"))
        verdicts = cx_obj.get("verdicts") or []
        if "audit_kickbacks" in cx_obj:
            had_kickback = int(cx_obj.get("audit_kickbacks") or 0) > 0
        else:
            had_kickback = any(v.get("action") == "audit_kick_back" for v in verdicts)
        if ticket.get("state") == "done":
            completed += 1
            if not had_kickback:
                first_pass_completed += 1
        usage_sum = cx_obj.get("usage_summary") or {}
        if "implementer_sessions_with_tokens" in usage_sum:
            missing_imp = int(usage_sum.get("implementer_sessions_missing_tokens") or 0)
            has_complete_imp = int(usage_sum.get("implementer_sessions_with_tokens") or 0) > 0 and missing_imp == 0
            t_tok = int(usage_sum.get("implementer_tokens") or 0) if has_complete_imp else 0
        else:
            t_tok = int(usage_sum.get("total_tokens") or 0)
        if t_tok > 0:
            total_tokens += t_tok
            tickets_with_tokens += 1

        row: dict[str, Any] = {
            "ticket": ticket_id, "expect": wanted["expect"], "verdict": verdict,
            "decision": None if first is None else (first.get("assignee") or "return"),
            "reason": None if first is None else first.get("reason"), "state": ticket.get("state"),
            "complexity": actual_cx, "complexity_reason": cx_reason,
            "shown_cases_count": len(shown_cases),
            "shown_case_ids": [str(c.get("ticket_id")) for c in shown_cases if c.get("ticket_id")],
        }
        if first is not None and "past_cases_enabled" in first:
            row["past_cases_enabled"] = first["past_cases_enabled"]
        if "expect_complexity" in wanted:
            row["expect_complexity"] = wanted["expect_complexity"]
            row["complexity_verdict"] = cx_verdict
        if usage_sum.get("sessions"):
            row["tokens"] = usage_sum
        rows.append(row)
    decided = len(rows) - totals["pending"]
    director_turns = totals["correct_return"] + totals["needless_return"] + totals["wrong_assign"]
    interruptions = totals["wrong_assign"]
    cost = decided * router_turn + director_turns * director_turn + interruptions * interruption
    by_hand = decided * director_turn
    cx_exact = cx_totals["exact"] + cx_totals["expected_unrated_exact"]
    first_pass_rate = None if not completed else round(first_pass_completed / completed, 3)
    return {"tickets": rows, "totals": totals, "decided": decided, "skipped": run.get("skipped", []),
            "past_cases_enabled": run.get("past_cases_enabled"),
            "past_cases": {
                "enabled": run.get("past_cases_enabled"),
                "tickets_with_shown_cases": tickets_with_shown_cases,
                "total_shown_cases": total_shown_cases,
                "avg_shown_cases": None if not decided else round(total_shown_cases / decided, 2),
            },
            "outcomes": {
                "completed": completed,
                "first_pass_completed": first_pass_completed,
                "first_pass_rate": first_pass_rate,
            },
            "accuracy": None if not decided else round((totals["correct_assign"] + totals["correct_return"]) / decided, 3),
            "complexity": {**cx_totals, "accuracy": None if not cx_totals["scored"] else round(cx_exact / cx_totals["scored"], 3)},
            "usage": {"total_tokens": total_tokens, "tickets_with_tokens": tickets_with_tokens,
                      "avg_tokens_per_ticket": None if not tickets_with_tokens else round(total_tokens / tickets_with_tokens, 1)},
            "cost": {"router_turns": decided, "director_turns": director_turns, "implementer_interruptions": interruptions,
                     "weights": {"router_turn": router_turn, "director_turn": director_turn, "interruption": interruption},
                     "with_router": cost, "director_routing_by_hand": by_hand, "saved": by_hand - cost}}


def compare_reports(without_report: dict[str, Any], with_report: dict[str, Any]) -> dict[str, Any]:
    """Compare a canary run without past cases against one with past cases (SYRD-1037 acceptance)."""
    wo_fpr = (without_report.get("outcomes") or {}).get("first_pass_rate")
    wi_fpr = (with_report.get("outcomes") or {}).get("first_pass_rate")
    fpr_delta = None if (wo_fpr is None or wi_fpr is None) else round(float(wi_fpr) - float(wo_fpr), 3)
    improved_fpr = None if fpr_delta is None else (fpr_delta > 0)

    wo_tok = (without_report.get("usage") or {}).get("avg_tokens_per_ticket")
    wi_tok = (with_report.get("usage") or {}).get("avg_tokens_per_ticket")
    tok_delta = None if (wo_tok is None or wi_tok is None) else round(float(wi_tok) - float(wo_tok), 1)
    tok_pct = None if (tok_delta is None or not wo_tok) else round((tok_delta / float(wo_tok)) * 100.0, 1)
    improved_tok = None if tok_delta is None else (tok_delta < 0)

    wo_cx = (without_report.get("complexity") or {}).get("accuracy")
    wi_cx = (with_report.get("complexity") or {}).get("accuracy")
    cx_delta = None if (wo_cx is None or wi_cx is None) else round(float(wi_cx) - float(wo_cx), 3)

    wo_acc = without_report.get("accuracy")
    wi_acc = with_report.get("accuracy")
    acc_delta = None if (wo_acc is None or wi_acc is None) else round(float(wi_acc) - float(wo_acc), 3)

    parts: list[str] = []
    if improved_fpr is True:
        parts.append(f"first-pass rate improved ({wo_fpr:.1%} -> {wi_fpr:.1%}, +{fpr_delta:.1%})")
    elif improved_fpr is False:
        parts.append(f"first-pass rate did not improve ({wo_fpr:.1%} -> {wi_fpr:.1%}, {fpr_delta:+.1%})")
    else:
        parts.append("first-pass rate: insufficient completed tickets to compare")

    if improved_tok is True:
        parts.append(f"token use improved ({wo_tok:,.1f} -> {wi_tok:,.1f} avg tokens/ticket, {tok_pct:+.1f}%)")
    elif improved_tok is False:
        parts.append(f"token use did not improve ({wo_tok:,.1f} -> {wi_tok:,.1f} avg tokens/ticket, {tok_pct:+.1f}%)")
    else:
        parts.append("token use: insufficient token records to compare")

    if cx_delta is not None:
        parts.append(f"complexity accuracy {wo_cx:.1%} -> {wi_cx:.1%} ({cx_delta:+.1%})")

    return {
        "without_past_cases": {
            "decided": without_report.get("decided", 0),
            "accuracy": wo_acc,
            "complexity_accuracy": wo_cx,
            "outcomes": without_report.get("outcomes") or {},
            "usage": without_report.get("usage") or {},
            "past_cases": without_report.get("past_cases") or {},
        },
        "with_past_cases": {
            "decided": with_report.get("decided", 0),
            "accuracy": wi_acc,
            "complexity_accuracy": wi_cx,
            "outcomes": with_report.get("outcomes") or {},
            "usage": with_report.get("usage") or {},
            "past_cases": with_report.get("past_cases") or {},
        },
        "delta": {
            "first_pass_rate": fpr_delta,
            "avg_tokens_per_ticket": tok_delta,
            "avg_tokens_pct": tok_pct,
            "complexity_accuracy": cx_delta,
            "routing_accuracy": acc_delta,
        },
        "improved_first_pass_rate": improved_fpr,
        "improved_token_use": improved_tok,
        "improved_either": (improved_fpr is True) or (improved_tok is True),
        "summary": "; ".join(parts),
    }


def _load_or_build_report(path: Path, reader: TicketBoardReadClient | None, *, router_turn: float,
                          director_turn: float, interruption: float) -> dict[str, Any]:
    doc = json.loads(path.read_text())
    if isinstance(doc, dict) and "totals" in doc and "usage" in doc:
        return doc
    if reader is None:
        raise SystemExit(f"router canary: {path} is a run file, so --board-url or TICKET_BOARD_URL is required")
    return report(reader, doc, router_turn=router_turn, director_turn=director_turn, interruption=interruption)


def finish(reader: TicketBoardReadClient, writer: TicketBoardWriteClient, run: dict[str, Any], *,
           restore_config: bool = True) -> list[str]:
    board = {str(t["id"]): t for t in reader.get_board().get("tickets", [])}
    cancelled = []
    for ticket_id in sorted(run["tickets"]):
        if board.get(ticket_id, {}).get("state") in CLOSED or ticket_id not in board:
            continue
        writer.workflow_action(ticket_id, "cancel", {"reason": "Router canary finished (SYRD-599)."})
        cancelled.append(ticket_id)
    if restore_config and run.get("past_cases_overridden") and isinstance(run.get("previous_past_cases_enabled"), bool):
        writer.set_complexity_config(
            past_cases_enabled=run["previous_past_cases_enabled"],
            reason="Restore past_cases_enabled after Router canary (SYRD-1037)",
        )
    return cancelled


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="router_canary", description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=("plan", "seed", "report", "compare", "finish"))
    parser.add_argument("--run-file", type=Path, default=Path("router-canary-run.json"))
    parser.add_argument("--without", dest="without_file", type=Path, default=None,
                        help="compare: run file or saved report JSON for the run without past cases")
    parser.add_argument("--with", dest="with_file", type=Path, default=None,
                        help="compare: run file or saved report JSON for the run with past cases")
    parser.add_argument("--past-cases", choices=("on", "off"), default=None,
                        help="seed: explicitly turn Router past cases on or off for this canary run (SYRD-1037)")
    parser.add_argument("--keep-config", action="store_true",
                        help="finish: do not restore previous past_cases_enabled setting")
    parser.add_argument("--fixtures", type=Path, default=FIXTURES)
    parser.add_argument("--board-url", default=os.environ.get("TICKET_BOARD_URL", ""))
    parser.add_argument("--router-turn", type=float, default=1.0)
    parser.add_argument("--director-turn", type=float, default=4.0)
    parser.add_argument("--interruption", type=float, default=8.0)
    args = parser.parse_args(argv)
    if args.command == "compare":
        if not args.without_file or not args.with_file:
            parser.error("compare requires --without FILE and --with FILE")
        reader = TicketBoardReadClient(args.board_url) if args.board_url else None
        wo = _load_or_build_report(args.without_file, reader, router_turn=args.router_turn,
                                   director_turn=args.director_turn, interruption=args.interruption)
        wi = _load_or_build_report(args.with_file, reader, router_turn=args.router_turn,
                                   director_turn=args.director_turn, interruption=args.interruption)
        print(json.dumps(compare_reports(wo, wi), indent=2))
        return 0
    fixtures = load_fixtures(args.fixtures)
    if args.command == "plan":
        print(json.dumps([{"title": f["title"], "expect": f["expect"]} for f in fixtures], indent=2))
        return 0
    if not args.board_url:
        parser.error("no board: pass --board-url or run where TICKET_BOARD_URL is set")
    reader = TicketBoardReadClient(args.board_url)
    if args.command == "seed":
        writer = TicketBoardWriteClient(board_url=args.board_url, caller_role="director")
        past_opt = None if args.past_cases is None else (args.past_cases == "on")
        print(json.dumps(seed(reader, writer, fixtures, args.run_file, past_cases=past_opt), indent=2))
        return 0
    run = json.loads(args.run_file.read_text())
    if args.command == "report":
        print(json.dumps(report(reader, run, router_turn=args.router_turn, director_turn=args.director_turn,
                                interruption=args.interruption), indent=2))
        return 0
    writer = TicketBoardWriteClient(board_url=args.board_url, caller_role="director")
    print(json.dumps({"cancelled": finish(reader, writer, run, restore_config=not args.keep_config)}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
