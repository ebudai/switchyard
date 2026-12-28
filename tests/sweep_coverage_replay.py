#!/usr/bin/env python3
"""Reproducible replay of by-function picking vs today's file-level picking (SYRD-1261).

Run with one command:
    python3 tests/sweep_coverage_replay.py [--functions-file PATH] [--jobs N] [--recent N] [--evidence-dir DIR]

Replays:
1. The last N (default 20) commits on `origin/main` (first-parent).
2. Every blamed break found by batch testing in `~/syrd-evidence/batch-*`, `ticket-board-read batches`,
   tickets with `Caused by`, and the known Audit gap at SYRD-1245 (`work_pause_test` -> `write_cli.py`).

For each commit, prints a Markdown table comparing today's pick (`sweep_pick`) and `--by-function`
(`sweep_coverage.pick_by_function`): suite counts, estimated wall time at `--jobs` from recorded `sweep-times.json`,
and whether each broken suite is caught by today's pick and by the new pick.
"""

from __future__ import annotations

import argparse
from collections.abc import Iterable
from dataclasses import dataclass
import glob
import json
from pathlib import Path
import re
import subprocess
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
import sweep  # noqa: E402
import sweep_coverage  # noqa: E402
import sweep_pick  # noqa: E402
import sweep_queue  # noqa: E402
import sweep_trace  # noqa: E402

_BLAMED_RE = re.compile(r"^sweep: (\S+) was broken by ([0-9a-f]{7,40})\b(.*)$", re.MULTILINE)
_TICKET_RE = re.compile(r"\bSYRD-\d+\b")

#: Verified real historical breaks (including batch breaks without `was broken by` lines,
#: board-recorded batch breaks, and the known Audit gap at SYRD-1245).
KNOWN_CASES: list[tuple[str, str, str, tuple[str, ...]]] = [
    ("db77e2fc", "conversation_adoption_test", "SYRD-1092 -> fixed by SYRD-1129 (batch-sweep-7f5eb51d)", ()),
    ("db77e2fc", "team_launcher_freshness_test", "SYRD-1092 -> fixed by SYRD-1129 (batch-sweep-7f5eb51d)", ()),
    ("db77e2fc", "team_launcher_reload_attach_test", "SYRD-1092 -> fixed by SYRD-1129 (batch-sweep-7f5eb51d)", ()),
    ("db77e2fc", "team_launcher_resume_detached_test", "SYRD-1092 -> fixed by SYRD-1129 (batch-sweep-7f5eb51d)", ()),
    ("db77e2fc", "team_launcher_viewer_test", "SYRD-1092 -> fixed by SYRD-1129 (batch-sweep-7f5eb51d)", ()),
    ("56723bc0", "tmux_user_bus_isolation_test", "SYRD-1106 -> fixed by SYRD-1156 (batch-90d54c68)", ()),
    ("2eeb75e4", "review_return_test", "SYRD-1109 -> fixed by SYRD-1173 (batch-31aacd94)", ()),
    ("fb71333a", "kickback_background_bypass_board_test", "SYRD-1247 -> fixed by SYRD-1255 (batch 2)", ()),
    ("7b2f7490", "owner_notice_truth_test", "SYRD-1276 -> SYRD-1283 (batch 6)", ()),
    ("db41b3c0", "work_pause_test", "SYRD-1245 known gap (write_cli.py only, before test fix)",
     ("scripts/ticket_board/write_cli.py",)),
]

#: `was broken by` entries in batch-*/run.txt that log inspection showed were NOT real breaks:
#: - a810e2e3 / repository_boundary_repair_test (batch-95a656f6): LIVE DRIFT only; rerun passed 24+11 checks
#: - a897a76d / tenant_paths_test (batch-a897a76d): LIVE DRIFT only; rerun passed 70+21 checks
#: - 2e6a2d29 / blocker_explanation_test (batch-494db411): SYRD-1197 race misattributed to SYRD-1211; rerun passed
FALSE_BLAME_ENTRIES: set[tuple[str, str]] = {
    ("a810e2e3", "repository_boundary_repair_test"),
    ("a897a76d", "tenant_paths_test"),
    ("2e6a2d29", "blocker_explanation_test"),
}


@dataclass
class ReplayCase:
    commit: str
    label: str
    section: str  # "recent" or "break"
    broken_suite: str = ""  # stem, e.g. "work_pause_test"
    note: str = ""
    only_files: tuple[str, ...] = ()


def _git(root: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(root), *args], stdin=subprocess.DEVNULL, capture_output=True, text=True)
    return done.stdout.strip() if done.returncode == 0 else ""


def _resolve(root: Path, ref: str) -> str:
    return _git(root, "rev-parse", "--verify", f"{ref}^{{commit}}")


def _subject(root: Path, commit: str) -> str:
    return _git(root, "log", "-1", "--format=%s", commit)


def _ticket_label(subject: str, commit: str) -> str:
    m = _TICKET_RE.search(subject)
    return f"{m.group(0)} ({commit[:8]})" if m else commit[:8]


def discover_breaks(root: Path, evidence_dir: Path) -> list[ReplayCase]:
    cases: list[ReplayCase] = []
    seen: set[tuple[str, str]] = set()

    def add(ref: str, suite_stem: str, note: str, only_files: tuple[str, ...] = ()) -> None:
        full = _resolve(root, ref)
        if not full:
            return
        # Ensure commit has a parent to diff against
        if not _resolve(root, f"{full}^"):
            return
        key = (full, suite_stem, only_files)
        if key in seen:
            return
        seen.add(key)
        subj = _subject(root, full)
        cases.append(ReplayCase(
            commit=full,
            label=_ticket_label(subj, full),
            section="break",
            broken_suite=suite_stem,
            note=note,
            only_files=only_files,
        ))

    # 1. Scan ~/syrd-evidence/batch-*/run.txt for `sweep: <suite> was broken by <sha> ...`,
    #    excluding entries whose logs proved LIVE DRIFT or misattributed races.
    if evidence_dir.is_dir():
        for run_txt in sorted(evidence_dir.glob("batch-*/run.txt")):
            text = run_txt.read_text(encoding="utf-8", errors="replace")
            for suite_stem, sha, _rest in _BLAMED_RE.findall(text):
                if (sha[:8], suite_stem) in FALSE_BLAME_ENTRIES:
                    continue
                add(sha, suite_stem, run_txt.parent.name)

    # 2. Verified real breaks without `was broken by` lines + board batches + SYRD-1245 known gap
    for ref, suite_stem, note, only_files in KNOWN_CASES:
        add(ref, suite_stem, note, only_files)

    return cases


def discover_recent(root: Path, ref: str, count: int) -> list[ReplayCase]:
    out = _git(root, "log", f"-n{count}", "--first-parent", "--format=%H %s", ref)
    cases: list[ReplayCase] = []
    for line in out.splitlines():
        if not line.strip():
            continue
        sha, _, subj = line.partition(" ")
        if not _resolve(root, f"{sha}^"):
            continue
        cases.append(ReplayCase(
            commit=sha,
            label=_ticket_label(subj, sha),
            section="recent",
        ))
    return cases


def _suite_in(taken: dict[str, str], stem: str) -> bool:
    if not stem:
        return False
    return f"tests/{stem}.py" in taken or f"tests/{stem}.sh" in taken


def _fmt_min(seconds: float) -> str:
    return f"{seconds / 60.0:.1f}m"


def _sum_seconds(suites: Iterable[str], times: dict[str, float], untimed: float) -> float:
    return sum(times.get(s, untimed) for s in suites)


def run_replay(
    root: Path,
    *,
    functions_file: Path,
    reads_file: Path,
    times_file: Path,
    evidence_dir: Path,
    ref: str,
    recent_count: int,
    jobs: int,
) -> int:
    func_records = sweep_coverage.load_function_records(functions_file)
    read_records = sweep_trace.load_records(reads_file)
    times = sweep_queue.load_times(times_file)
    suites, _excluded = sweep.discover_all(root)

    if not func_records:
        print(f"replay: no function records found in {functions_file}; run `tests/sweep.py --all --record-functions` first",
              file=sys.stderr)
        return 1

    recent_cases = discover_recent(root, ref, recent_count)
    break_cases = discover_breaks(root, evidence_dir)
    shared_tree = sweep_pick.Tree(root)

    print(f"# SYRD-1261 Replay ({len(func_records)} suites recorded in {functions_file.name}, "
          f"times={times_file.name}, reads={reads_file.name}, {jobs} jobs)\n")

    for title, group in (
        (f"## Recent finished tickets (last {len(recent_cases)} on `{ref}`)", recent_cases),
        (f"## Batch breaks & known gaps ({len(break_cases)} cases)", break_cases),
    ):
        print(title)
        print()
        if group and group[0].section == "break":
            print("| Ticket | Broken suite | Today (suites / est / sum) | By-function (suites / est / sum) | Delta (suites / sum) | Today caught? | By-fn caught? | Source |")
            print("|---|---|---:|---:|---:|:---:|:---:|---|")
        else:
            print("| Ticket | Changed files | Today (suites / est / sum) | By-function (suites / est / sum) | Delta (suites / sum) | Notes |")
            print("|---|---:|---:|---:|---:|---|")

        tot_td_suites = 0
        tot_fn_suites = 0
        tot_td_sec = 0.0
        tot_fn_sec = 0.0
        tot_td_sum = 0.0
        tot_fn_sum = 0.0
        missed_vs_today: list[str] = []

        for case in group:
            base = f"{case.commit}^"
            fp = sweep_coverage.pick_by_function(
                root, base, suites, func_records, read_records, target=case.commit,
                only_files=set(case.only_files) if case.only_files else None,
                tree=shared_tree,
            )
            td_n = len(fp.today.taken)
            fn_n = len(fp.taken)
            td_s = sweep_coverage.estimate_seconds(fp.today.taken, times, jobs, sweep.UNTIMED_SECONDS)
            fn_s = sweep_coverage.estimate_seconds(fp.taken, times, jobs, sweep.UNTIMED_SECONDS)
            td_sum = _sum_seconds(fp.today.taken, times, sweep.UNTIMED_SECONDS)
            fn_sum = _sum_seconds(fp.taken, times, sweep.UNTIMED_SECONDS)
            tot_td_suites += td_n
            tot_fn_suites += fn_n
            tot_td_sec += td_s
            tot_fn_sec += fn_s
            tot_td_sum += td_sum
            tot_fn_sum += fn_sum
            pct = ((fn_n - td_n) / td_n * 100.0) if td_n else 0.0
            sum_pct = ((fn_sum - td_sum) / td_sum * 100.0) if td_sum else 0.0
            delta = f"{pct:+.0f}% / {sum_pct:+.0f}%"

            if case.section == "break":
                td_hit = _suite_in(fp.today.taken, case.broken_suite)
                fn_hit = _suite_in(fp.taken, case.broken_suite)
                if td_hit and not fn_hit:
                    missed_vs_today.append(f"{case.label} / {case.broken_suite}")
                print(
                    f"| {case.label} | `{case.broken_suite}` | {td_n} / {_fmt_min(td_s)} / {_fmt_min(td_sum)} | "
                    f"{fn_n} / {_fmt_min(fn_s)} / {_fmt_min(fn_sum)} | {delta} | {'YES' if td_hit else 'NO'} | "
                    f"{'YES' if fn_hit else 'NO'} | {case.note} |"
                )
            else:
                fb_n = len(fp.analysis.fallback_files)
                py_f = len(fp.analysis.changed_py_funcs)
                sql_f = len(fp.analysis.changed_sql_funcs)
                note = f"{py_f} py fn, {sql_f} sql fn, {fb_n} file-rule"
                print(
                    f"| {case.label} | {len(fp.today.changed)} | {td_n} / {_fmt_min(td_s)} / {_fmt_min(td_sum)} | "
                    f"{fn_n} / {_fmt_min(fn_s)} / {_fmt_min(fn_sum)} | {delta} | {note} |"
                )

        if group:
            avg_pct = ((tot_fn_suites - tot_td_suites) / tot_td_suites * 100.0) if tot_td_suites else 0.0
            time_pct = ((tot_fn_sec - tot_td_sec) / tot_td_sec * 100.0) if tot_td_sec else 0.0
            sum_tot_pct = ((tot_fn_sum - tot_td_sum) / tot_td_sum * 100.0) if tot_td_sum else 0.0
            print()
            print(
                f"**Summary ({len(group)} cases):** "
                f"today total {tot_td_suites} suites (est {_fmt_min(tot_td_sec)}, sum {_fmt_min(tot_td_sum)}) -> "
                f"by-function total {tot_fn_suites} suites (est {_fmt_min(tot_fn_sec)}, sum {_fmt_min(tot_fn_sum)}), "
                f"suites {avg_pct:+.1f}%, est {time_pct:+.1f}%, sum {sum_tot_pct:+.1f}%."
            )
            if missed_vs_today:
                print(f"**Missed breaks that today caught:** {', '.join(missed_vs_today)}")
            elif group[0].section == "break":
                print("**Missed breaks that today caught:** 0")
            print()

    # PostgreSQL inlining summary
    schema_path = root / "scripts/ticket_board/schema.sql"
    if schema_path.is_file():
        recorded_sql: set[str] = set()
        for rec in func_records.values():
            recorded_sql.update(rec.get("sql") or ())
        report = sweep_coverage.inlined_sql_report(schema_path.read_text(encoding="utf-8", errors="replace"), recorded_sql)
        print("## PostgreSQL SQL function recording & inlining summary\n")
        print(f"- Unique `LANGUAGE plpgsql` / non-inlineable functions counted: {len(report['plpgsql_or_non_inlineable_counted'])}")
        print(f"- Unique `LANGUAGE plpgsql` / non-inlineable functions never called in sweep: {len(report['plpgsql_or_non_inlineable_not_counted'])}")
        print(f"- Unique inlineable `LANGUAGE sql` functions counted: {len(report['inlineable_counted'])}")
        print(f"- Unique inlineable `LANGUAGE sql` functions NOT counted (inlined or uncalled): {len(report['inlined_not_counted'])}")
        if report["inlined_not_counted"]:
            sample = ", ".join(f"`{n.removeprefix('ticket_board.')}`" for n in report["inlined_not_counted"][:25])
            extra = f" ... (+{len(report['inlined_not_counted']) - 25} more)" if len(report["inlined_not_counted"]) > 25 else ""
            print(f"- Examples of inlineable `LANGUAGE sql` functions not counted: {sample}{extra}")

    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--functions-file", type=Path,
                        default=sweep_coverage.default_functions_path(sweep.default_base_cache_dir()))
    parser.add_argument("--reads-file", type=Path, default=None,
                        help="sweep-reads.json to use (default: sibling of --functions-file if present, else cache)")
    parser.add_argument("--times-file", type=Path, default=None,
                        help="sweep-times.json to use (default: sibling of --functions-file if present, else cache)")
    parser.add_argument("--evidence-dir", type=Path, default=Path.home() / "syrd-evidence")
    parser.add_argument("--ref", default="origin/main")
    parser.add_argument("--recent", type=int, default=20)
    parser.add_argument("--jobs", type=int, default=sweep_queue.choose_turn_jobs())
    args = parser.parse_args(argv)
    sibling_reads = args.functions_file.parent / "sweep-reads.json"
    sibling_times = args.functions_file.parent / "sweep-times.json"
    reads_file = args.reads_file or (sibling_reads if sibling_reads.is_file()
                                     else sweep.default_base_cache_dir().parent / "sweep-reads.json")
    times_file = args.times_file or (sibling_times if sibling_times.is_file()
                                     else sweep.default_times_path())
    return run_replay(
        args.root.resolve(),
        functions_file=args.functions_file,
        reads_file=reads_file,
        times_file=times_file,
        evidence_dir=args.evidence_dir,
        ref=args.ref,
        recent_count=args.recent,
        jobs=args.jobs,
    )


if __name__ == "__main__":
    raise SystemExit(main())
