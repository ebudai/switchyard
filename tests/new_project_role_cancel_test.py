#!/usr/bin/env python3
"""SYRD-931: in `switchyard new`'s role plan, a typed cancel says so, `cancel` is never a role, and the ops-only line is
said only for ops alone.

- **A cancel says so.** `terminal_select.Cancelled` now tells a typed `cancel` (`deliberate`) from running out of
  attempts, and `Cancelled.refusal` gives the message. Typing `cancel` at any role-plan question ends `switchyard new`
  with "switchyard: cancelled; nothing was created": the implementer roles (the numbered line and the custom entry),
  each role's model, Router and its model, the documentation gate, the research stage and its
  Researcher, the plan gate and the ephemeral benches. Before, the role questions said "too many invalid answers for
  ...", and the runtime and model questions escaped as a `Cancelled` traceback. Running out of attempts keeps "too many
  invalid answers for <question>".
- **`cancel` is never a role name.** In the custom entry, `cancel` among other names is refused by name and the others are
  kept; a line that is just `cancel` cancels, as before. (Chosen: a cancel word inside a longer line is a refused name,
  not a cancel, so a line of names is never thrown away for one word.)
- **The ops-only line** ("ops only -- always included, and nothing else was chosen") appears for ops alone, and for
  `main ops` no line says "only -- always included".

Main (BEFORE, SYRD-930's commit) runs first, from a git archive, and shows each defect; then this tree. The real role
plan runs in a child, each question answered by its prompt. SYRD-1096 asks one model question where main asked a
runtime first, so main is given its cancels at those; no owner is named, so no account, catalog runner, provider
CLI or network is touched.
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
BEFORE = "1c0df7409cba5566ddb6979c1011f307f51e2040"
CHECKS = 0
CANCELLED = "switchyard: cancelled; nothing was created"
OFF = {"Include designer role": ["n"], "Include audit role": ["n"]}

# Each case: answers by prompt prefix, taken in order per prefix; Enter for anything else.
CASES = {
    "picker": {**OFF, "Implementer roles": ["cancel"]},
    "custom entry": {**OFF, "Implementer roles": ["c"], "Your roles": ["cancel"]},
    "director model": {**OFF, "director model": ["cancel"]},
    "main model": {**OFF, "main model": ["cancel"]},
    "Router": {**OFF, "Router (optional)": ["cancel"]},
    "router model": {**OFF, "Router (optional)": ["on"], "router model": ["cancel"]},
    "documentation gate": {**OFF, "Documentation gate (optional)": ["cancel"]},
    "librarian model": {**OFF, "Documentation gate (optional)": ["librarian"], "librarian model": ["cancel"]},
    "librarian effort": {**OFF, "Documentation gate (optional)": ["librarian"], "librarian effort": ["cancel"]},
    "research stage": {**OFF, "Research stage (optional)": ["cancel"]},
    "researcher model": {**OFF, "Research stage (optional)": ["researcher"], "researcher model": ["cancel"]},
    "plan gate": {**OFF, "Plan gate (optional)": ["cancel"]},
    "ephemeral benches": {**OFF, "Ephemeral benches (optional)": ["cancel"]},
    "picker attempts": {**OFF, "Implementer roles": ["zz"] * 5},
    "model attempts": {**OFF, "director model": ["vim"] * 5},
    "Router attempts": {**OFF, "Router (optional)": ["maybe"] * 5},
    "gameplay cancel": {**OFF, "Implementer roles": ["c"], "Your roles": ["gameplay cancel"]},
    "Cancel, graphics": {**OFF, "Implementer roles": ["c"], "Your roles": ["Cancel, graphics"]},
    "main ops": {**OFF, "Implementer roles": ["main ops"]},
    "ops": {**OFF, "Implementer roles": ["ops"]},
}
#: The same cancels for main, which asked a runtime before each model (SYRD-1096 removed that question).
#: SYRD-1278: SYRD-1096 also added the Cancelled handler for the Librarian's model and effort questions.
NOW_ASKED_AS_A_MODEL = ("director model", "router model", "librarian model", "librarian effort", "researcher model",
                        "model attempts")
BEFORE_CASES = {
    **{label: answers for label, answers in CASES.items() if label not in NOW_ASKED_AS_A_MODEL},
    "director runtime": {**OFF, "director runtime": ["cancel"]},
    "router runtime": {**OFF, "Router (optional)": ["on"], "router runtime": ["cancel"]},
    "researcher runtime": {**OFF, "Research stage (optional)": ["researcher"], "researcher runtime": ["cancel"]},
    "runtime attempts": {**OFF, "director runtime": ["vim"] * 5},
}
ATTEMPTS = {"picker attempts": "switchyard: too many invalid answers for implementer roles",
            "model attempts": "switchyard: too many invalid answers for director model",
            "Router attempts": "switchyard: too many invalid answers for Router"}

PROBE = r'''
import json, sys
sys.path.insert(0, sys.argv[1])
from scripts import team_launcher as L
try:  # no public model list is fetched (SYRD-1096); an older tree has no such read
    from scripts import model_menu
    model_menu._public_openrouter_models = lambda: '{"data": []}'
except ImportError:
    pass

def plan(answers):
    pending = {key: list(values) for key, values in answers.items()}
    transcript = []
    def ask(prompt):
        transcript.append(["ask", prompt])
        if len(transcript) > 400:
            raise AssertionError("the prompt did not stop asking")
        for key, values in pending.items():
            if (prompt.startswith(key) or key.lower() in prompt.lower()) and values:
                return values.pop(0)
        return ""
    try:
        got = [s.role for s in L._prompt_switchyard_role_plan(owner_user="", input_func=ask,
                                                               print_func=lambda line: transcript.append(["show", line]))]
    except SystemExit as exc:
        got = {"refused": str(exc)}
    except Exception as exc:  # an answer to judge: on main a cancel at a runtime question escaped as this
        got = {"raised": f"{type(exc).__name__}: {exc}"}
    return {"plan": got, "transcript": transcript}

print(json.dumps({label: plan(answers) for label, answers in json.loads(sys.argv[2]).items()}))
'''


def check(condition: object, detail: object) -> None:
    global CHECKS
    assert condition, detail
    CHECKS += 1


def probe(root: Path, cases: dict) -> dict:
    env = {"PATH": "/usr/bin:/bin", "HOME": os.environ.get("HOME", "/nonexistent"), "LANG": "C.UTF-8",
           "PYTHONDONTWRITEBYTECODE": "1"}
    done = subprocess.run([sys.executable, "-c", PROBE, str(root), json.dumps(cases)], cwd=root, capture_output=True,
                          text=True, env=env, stdin=subprocess.DEVNULL, check=False)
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


def cancelled_at(case: dict, prefix: str) -> bool:
    """The cancel was typed at the question named, and nothing was asked after it."""
    return bool(asks(case)) and asks(case)[-1].startswith(prefix)


PREFIX = {"picker": "Implementer roles", "custom entry": "Your roles", "director model": "director model",
          "main model": "main model", "Router": "Router (optional)", "router model": "router model",
          "documentation gate": "Documentation gate (optional)",
          "librarian model": "librarian model", "librarian effort": "librarian effort",
          "research stage": "Research stage (optional)",
          "researcher model": "researcher model", "plan gate": "Plan gate (optional)",
          "ephemeral benches": "Ephemeral benches (optional)"}


def before(got: dict) -> None:
    """Main: a cancel is reported as too many invalid answers, or escapes; `cancel` can be a role."""
    for label in ("picker", "custom entry"):
        check(got[label]["plan"] == {"refused": "switchyard: too many invalid answers for implementer roles"},
              f"main, a cancel at the {label}: reported as running out of attempts: {got[label]['plan']}")
    for label in ("director runtime", "main model"):
        check(got[label]["plan"] == {"raised": f"Cancelled: {label.split()[1]}"},
              f"main, a cancel at the {label}: escapes as a traceback: {got[label]['plan']}")
    for label in ("Router", "documentation gate", "research stage", "plan gate", "ephemeral benches"):
        check(str(got[label]["plan"].get("refused", "")).startswith("switchyard: too many invalid answers"),
              f"main, a cancel at the {label}: reported as running out of attempts: {got[label]['plan']}")
    check(got["runtime attempts"]["plan"] == {"raised": "Cancelled: runtime"},
          f"main: running out of attempts at a runtime question escapes too: {got['runtime attempts']['plan']}")
    check(got["gameplay cancel"]["plan"] == ["director", "gameplay", "cancel", "ops"],
          f"main: `gameplay cancel` makes a role named cancel: {got['gameplay cancel']['plan']}")


def _without_model_screens(case: dict) -> dict:
    """A transcript without the model questions' screens. SYRD-1096 redrew them; which models are asked about, when,
    and what Enter takes are still compared, through the prompts and the plan."""
    out, inside = [], False
    for kind, line in case["transcript"]:
        if kind == "show" and isinstance(line, str):
            if inside or re.fullmatch(r"\S+ model:", line) or line.startswith(("  (recorded", "  (UNVERIFIED", "  (listed")):
                inside = inside or bool(re.fullmatch(r"\S+ model:", line))
                continue
        else:
            inside = False
        out.append([kind, line])
    return {**case, "transcript": out}


def _normalize_catalog(case: dict) -> dict:
    """Normalize intentional recorded-catalog version/date, Researcher-default label (SYRD-1034), and Claude Opus 5.6
    default (SYRD-1042) updates when comparing transcripts with BEFORE."""
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from scripts.ticket_board import runtime_catalog as rc

    current_note = f"recorded {rc.CATALOG_RECORDED} (catalog v{rc.CATALOG_VERSION})"
    out, inside_benches = [], False
    for kind, line in case["transcript"]:
        if isinstance(line, str):
            inside_benches = inside_benches or line == "Ephemeral benches (optional):"
            if inside_benches:
                if kind == "ask":
                    inside_benches = False
                continue
            if line.lower().endswith("implementer roles:"):
                line = "Implementer roles:"
            elif line.lower().endswith("implementer roles [main]: "):
                line = "Implementer roles [main]: "
            if line == "  2) Opus 5.5 -- the previous default, still chosen explicitly":
                continue
            if line == "  2) Claude Agent SDK -- API-key-only pane runtime for monthly API credits; takes an --effort flag":
                continue
            line = line.replace("  3) Codex -- ", "  2) Codex -- ")
            line = line.replace("  4) Antigravity -- ", "  3) Antigravity -- ")
            line = line.replace("  5) Hermes -- ", "  4) Hermes -- ")
            line = line.replace("  6) GitHub Copilot CLI -- ", "  5) GitHub Copilot CLI -- ")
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
        out.append([kind, line])
    return {**case, "transcript": out}


def _from_its_question(label: str, case: dict) -> dict:
    """The transcript from the question the case answers: the role questions before Router's are now one each."""
    if label != "Router attempts":
        return case
    start = next(i for i, (_kind, line) in enumerate(case["transcript"]) if line == "Router (optional):")
    return {**case, "transcript": case["transcript"][start:]}


def candidate(got: dict, base: dict) -> None:
    for label, prefix in PREFIX.items():
        case = got[label]
        check(case["plan"] == {"refused": CANCELLED} and cancelled_at(case, prefix),
              f"a cancel at the {label} says so, and nothing is asked after it: {case['plan']} {asks(case)[-2:]}")
    for label, message in ATTEMPTS.items():
        check(got[label]["plan"] == {"refused": message},
              f"{label}: running out of attempts keeps its message: {got[label]['plan']}")
        check(label == "model attempts"
              or _without_model_screens(_normalize_catalog(_from_its_question(label, got[label])))
              == _without_model_screens(_normalize_catalog(_from_its_question(label, base[label]))),
              f"{label}: and is answered as on main")
    gameplay = got["gameplay cancel"]
    check(gameplay["plan"] == ["director", "gameplay", "ops"]
          and "switchyard: 'cancel' is not a role name: it is the word that cancels a question" in shown(gameplay),
          f"`cancel` among names is refused by name, and the others kept: {gameplay['plan']}")
    graphics = got["Cancel, graphics"]
    check(graphics["plan"] == ["director", "graphics", "ops"]
          and "switchyard: 'Cancel' is not a role name: it is the word that cancels a question" in shown(graphics),
          f"in any case, and first on the line: {graphics['plan']} {[x for x in shown(graphics) if 'role name' in x]}")
    check(not any("only -- always included" in line for line in shown(got["main ops"]))
          and got["main ops"]["plan"] == ["director", "main", "ops"],
          f"`main ops`: no line says ops only: {[x for x in shown(got['main ops']) if 'only' in x]}")
    check("switchyard: ops only -- always included, and nothing else was chosen" in shown(got["ops"])
          and got["ops"]["plan"] == ["director", "ops"], "ops alone: the line is said")


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="syrd931-") as tmp:
        base = probe(tree_at(BEFORE, Path(tmp) / "before"), BEFORE_CASES)
    before(base)
    candidate(probe(ROOT, CASES), base)
    print(f"new_project_role_cancel_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
