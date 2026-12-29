#!/usr/bin/env python3
"""SYRD-930: `ops` typed on the role picker's numbered line is accepted silently, and `cancel` in the custom entry cancels.

SYRD-929 made ops a role every new project has, and took it off the implementer roles list. Typing it on the
numbered line anyway -- `main ops`, as someone used to the old `[main, ops]` default will -- was then refused as "no
choice matches 'ops'" and cost an attempt, under a description saying ops is always included.

- **Accepted, silently:** a name the field's validator declares always included (`terminal_select.ALWAYS_INCLUDED`,
  carried by the roles field's validator, so the shared `Field` schema is unchanged) is accepted on the numbered line, in
  any case, and costs no attempt. `main ops`, `main,ops` and `main OPS` give main + ops, once.
- **`ops` alone** (any case) is "ops only", a legal project, and the confirmation says so; Router is then not offered.
- **Nothing else moves:** `director` on the numbered line is answered as on main, a field whose validator declares
  nothing still refuses an unlisted name, and an ops typed with the others is kept once.
- **`cancel` in the custom entry** cancels the question; no role named cancel is made.

Main (BEFORE, SYRD-929's commit) runs first, from a git archive, and shows each defect; then this tree. The real role
plan and selector run in a child with scripted answers; no owner is named, so no account, catalog runner, provider CLI
or network is touched.
"""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BEFORE = "59fc1bb258f6115f582e94ffdc1ff2e95f674a6d"
CHECKS = 0
ONLY = "switchyard: ops only -- always included, and nothing else was chosen"
PICKER = "Implementer roles [main]: "

PROBE = r'''
import json, sys
sys.path.insert(0, sys.argv[1])
from scripts import team_launcher as L
try:  # no public model list is fetched (SYRD-1096); an older tree has no such read
    from scripts import model_menu
    model_menu._public_openrouter_models = lambda: '{"data": []}'
except ImportError:
    pass
from scripts.ticket_board import terminal_select as ts
from scripts.ticket_board.prompt_schema import Choice, Field, KIND_MULTI

def scripted(answers):
    script, transcript = list(answers), []
    def ask(prompt):
        transcript.append(["ask", prompt])
        if len(transcript) > 300:
            raise AssertionError("the prompt did not stop asking")
        if prompt.startswith("Ephemeral benches"):
            return ""
        return script.pop(0) if script else ""
    def show(line):
        transcript.append(["show", line])
    return ask, show, transcript

def plan(answers):
    ask, show, transcript = scripted(answers)
    try:
        got = [s.role for s in L._prompt_switchyard_role_plan(owner_user="", input_func=ask, print_func=show)]
    except SystemExit as exc:
        got = {"refused": str(exc)}
    except Exception as exc:  # an answer to judge, not a crash
        got = {"raised": f"{type(exc).__name__}: {exc}"}
    return {"plan": got, "transcript": transcript}

def many(answers, field):
    ask, show, transcript = scripted(answers)
    try:
        got = list(ts.select_many(field, input_func=ask, print_func=show))
    except ts.Cancelled as exc:
        got = {"cancelled": str(exc)}
    return {"got": got, "transcript": transcript}

def role(value):
    return L._validate_new_project_implementer_role(value, context="implementer role")

def declaring(value):
    return role(value)
declaring.always_included = ("ops",)

plain = Field(name="roles", kind=KIND_MULTI, title="Roles", choices=(Choice("main"), Choice("app")), default=("main",),
              allow_custom=True, custom_title="Your roles", validate=role)
declared = Field(name="roles", kind=KIND_MULTI, title="Roles", choices=(Choice("main"), Choice("app")),
                 default=("main",), allow_custom=True, custom_title="Your roles", validate=declaring)
print(json.dumps({
    "main ops": plan(["n", "n", "main ops"]),
    "main,ops": plan(["n", "n", "main,ops"]),
    "main OPS": plan(["n", "n", "main OPS"]),
    "ops": plan(["n", "n", "ops"]),
    "OPS": plan(["n", "n", "OPS"]),
    "four refused, then main ops": plan(["n", "n", "zz1", "zz2", "zz3", "zz4", "main ops"]),
    "three refused, ops among unknowns, then main": plan(["n", "n", "zz1", "zz2", "zz3", "main ops zz", "main"]),
    "main director": plan(["n", "n", "main director"]),
    "cancel in the custom entry": plan(["n", "n", "c", "cancel"]),
    "plain field": many(["main ops"], plain),
    "declared field": many(["main ops OPS app"], declared),
    "declared field, cancel": many(["c", "cancel"], declared),
}))
'''


def check(condition: object, detail: object) -> None:
    global CHECKS
    assert condition, detail
    CHECKS += 1


def probe(root: Path) -> dict:
    env = {"PATH": "/usr/bin:/bin", "HOME": os.environ.get("HOME", "/nonexistent"), "LANG": "C.UTF-8",
           "PYTHONDONTWRITEBYTECODE": "1"}
    done = subprocess.run([sys.executable, "-c", PROBE, str(root)], cwd=root, capture_output=True, text=True, env=env,
                          stdin=subprocess.DEVNULL, check=False)
    assert done.returncode == 0, f"the probe ran in {root}: {done.stderr[-2000:]}"
    return json.loads(done.stdout.strip().splitlines()[-1])


def tree_at(commit: str, into: Path) -> Path:
    archive = subprocess.run(["git", "-C", str(ROOT), "archive", commit, "scripts"], check=True,
                             capture_output=True).stdout
    into.mkdir(parents=True)
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(into, filter="data")
    return into


def asks(case: dict) -> list[str]:
    return [line for kind, line in case["transcript"] if kind == "ask"]


def shown(case: dict) -> list[str]:
    return [line for kind, line in case["transcript"] if kind == "show"]


def before(got: dict) -> None:
    """Main: ops on the numbered line is refused as unlisted, and costs an attempt; ops alone is not ops only."""
    for label in ("main ops", "main,ops", "main OPS"):
        check("switchyard: no choice matches 'ops'" in shown(got[label]) or "switchyard: no choice matches 'OPS'"
              in shown(got[label]), f"main, {label}: ops is refused as unlisted: {shown(got[label])[-12:]}")
        check(sum(1 for p in asks(got[label]) if p.lower().endswith("implementer roles [main]: ")) == 2,
              f"main, {label}: and the question is asked again")
    check(got["ops"]["plan"] == ["director", "main", "ops"] and ONLY not in shown(got["ops"]),
          f"main: ops alone is refused, and Enter then takes the default, main: {got['ops']['plan']}")
    check(got["four refused, then main ops"]["plan"] == {"refused": "switchyard: too many invalid answers for "
                                                                    "implementer roles"},
          f"main: the refused ops is the fifth attempt and ends the question: {got['four refused, then main ops']}")


def _without_the_detective(case: dict) -> dict:
    """A transcript without the Detective's question (SYRD-1231) or Ephemeral benches' position (SYRD-1259)."""
    out, inside = [], False
    for kind, line in case["transcript"]:
        inside = inside or line in ("Detective (optional):", "Ephemeral benches (optional):")
        if not inside:
            out.append([kind, line])
        elif kind == "ask":
            inside = False
    return {**case, "transcript": out}


def _picker_part(case: dict) -> list:
    """A transcript up to the first role's own question: what the picker was told, and how it answered."""
    out = []
    for kind, line in case["transcript"]:
        if kind == "show" and isinstance(line, str) and (
                re.fullmatch(r"director (runtime|model):", line) or line.startswith(("  (from the release", "  (lists",
                                                                                    "  (UNVERIFIED", "  (recorded"))):
            break
        out.append([kind, line])
    return out


def _questions(case: dict) -> list[str]:
    """Every question after that, in order. SYRD-1096 made a role's runtime and model one question, so the runtime
    one is not counted and a model question is known by its role: which roles are asked, and what else, still are."""
    return [line.split(" [")[0] if " model [" in line else line for line in asks(case) if " runtime [" not in line]


def _normalize_catalog(case: dict) -> dict:
    """Normalize intentional recorded-catalog version/date, Researcher-default label (SYRD-1034), Planner (SYRD-1030),
    and Claude Opus 5.6 default (SYRD-1042) updates when comparing transcripts with BEFORE."""
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from scripts.ticket_board import runtime_catalog as rc

    current_note = f"recorded {rc.CATALOG_RECORDED} (catalog v{rc.CATALOG_VERSION})"
    out = []
    for kind, line in case["transcript"]:
        if isinstance(line, str):
            if line == "  2) Opus 5.5 -- the previous default, still chosen explicitly":
                continue
            line = line.replace(current_note, "recorded 2026-11-27 (catalog v5)")
            line = line.replace("it starts on agy with Gemini Neon (Low)",
                                "it starts on agy with Gemini 4 Hydrogen (High)")
            line = line.replace("  1) Opus 5.6 -- the default for a Claude role  [default]",
                                "  1) Opus 5.5 -- the default for a Claude role  [default]")
            line = line.replace("  3) Opus 5 -- an earlier default, still chosen explicitly",
                                "  2) Opus 5 -- the previous default, still chosen explicitly")
            line = line.replace("  4) Haiku 5.5 -- Router's default",
                                "  3) Haiku 5.5 -- Router's default")
            line = line.replace("model [Opus 5.6]: ", "model [Opus 5.5]: ")
            if line == "  2) Claude Agent SDK -- API-key-only pane runtime for monthly API credits; takes an --effort flag":
                continue
            line = line.replace("  3) Codex -- ", "  2) Codex -- ")
            line = line.replace("  4) Antigravity -- ", "  3) Antigravity -- ")
            line = line.replace("  5) Hermes -- ", "  4) Hermes -- ")
            line = line.replace("  6) GitHub Copilot CLI -- ", "  5) GitHub Copilot CLI -- ")
            line = line.replace(
                "A dedicated Planner runs as one more model session (additional cost) and works with ephemeral benches; an existing role uses no extra session.",
                "No extra session: the owner is a role the project already has.",
            )
            if line.endswith(") planner -- the plan owned by a dedicated Planner, as one more model session"):
                continue
            if line.lower().endswith("implementer roles:"):
                line = "Implementer roles:"
            elif line.lower().endswith("implementer roles [main]: "):
                line = "Implementer roles [main]: "
        out.append([kind, line])
    return {**case, "transcript": out}


def candidate(got: dict, base: dict) -> None:
    for label in ("main ops", "main,ops", "main OPS"):
        case = got[label]
        check(case["plan"] == ["director", "main", "ops"], f"{label}: main + ops, once: {case['plan']}")
        check(not any("no choice matches" in line for line in shown(case)) and ONLY not in shown(case),
              f"{label}: accepted silently: {[x for x in shown(case) if x.startswith('switchyard:')]}")
        check(asks(case).count(PICKER) == 1, f"{label}: answered at once: {asks(case)[:5]}")
    for label in ("ops", "OPS"):
        case = got[label]
        check(case["plan"] == ["director", "ops"] and ONLY in shown(case),
              f"{label} alone: ops only, and the confirmation says so: {case['plan']} {shown(case)[-20:]}")
        check(any(line.startswith("switchyard: Router is not offered: with one implementer (ops)")
                  for line in shown(case)), f"{label} alone: Router is then not offered")
        check(asks(case).count(PICKER) == 1, f"{label} alone: answered at once")
    check(got["four refused, then main ops"]["plan"] == ["director", "main", "ops"],
          f"ops on the line costs no attempt: four refusals, then main ops: {got['four refused, then main ops']}")
    mixed = got["three refused, ops among unknowns, then main"]
    check(mixed["plan"] == ["director", "main", "ops"] and "switchyard: no choice matches 'zz'" in shown(mixed),
          f"a line refused for an unknown name is one attempt, not one more for the ops on it: {mixed['plan']}")
    here, there = (_normalize_catalog(_without_the_detective(case["main director"])) for case in (got, base))
    check(_picker_part(here) == _picker_part(there)
          and "switchyard: no choice matches 'director'" in shown(got["main director"]),
          f"director on the numbered line is answered as on main: {_picker_part(here)[-8:]} {_picker_part(there)[-8:]}")
    check(got["main director"]["plan"] == base["main director"]["plan"] and _questions(here) == _questions(there)
          and "main model" in _questions(here),
          f"and the same roles are then asked, to the same plan: {_questions(here)} against {_questions(there)}")
    check(got["plain field"] == base["plain field"] and "switchyard: no choice matches 'ops'" in shown(got["plain field"]),
          f"a field whose validator declares nothing still refuses ops, as on main: {got['plain field']}")
    check(got["declared field"]["got"] == ["main", "ops", "app"] and not any("no choice" in x for x in shown(got["declared field"])),
          f"a declared name typed twice, in two cases, is kept once: {got['declared field']['got']}")
    cancel = got["cancel in the custom entry"]
    check(cancel["plan"] == {"refused": "switchyard: cancelled; nothing was created"}  # SYRD-931: a cancel says so
          and asks(cancel)[-1] == "Your roles (one or more names, separated by commas or spaces): "
          and not any("cancel" in line and "selection" in line for line in shown(cancel)),
          f"cancel in the custom entry ends the question, and no role named cancel is made: {cancel}")
    check(got["declared field, cancel"]["got"] == {"cancelled": "roles"}
          and len(asks(got["declared field, cancel"])) == 2,
          f"the selector raises Cancelled at once: {got['declared field, cancel']}")


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="syrd930-") as tmp:
        base = probe(tree_at(BEFORE, Path(tmp) / "before"))
    before(base)
    candidate(probe(ROOT), base)
    print(f"new_project_role_ops_line_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
