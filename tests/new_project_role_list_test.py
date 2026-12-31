#!/usr/bin/env python3
"""SYRD-929: `switchyard new`'s roles of one's own take a list, and every new project has ops.

What the User hit: at "Implementer roles", `c` and then `gameplay,graphics,generalist,ops` -- every name valid -- was
refused as one bad name, with the role pattern for a reason, and each try used up one of the five attempts.

- **A list:** the custom entry of a multi-select splits on commas and spaces, as the numbered line does, validates each
  name and adds them all. A listed choice named there selects that choice, once. A name that is not one is refused by
  name and in words, and the valid names beside it are kept. Adding names is not an attempt; a refused answer still is.
- **The prompt says how,** and the confirmation lists the whole selection and says that Enter keeps it and that numbers
  finish the question.
- **A single-value field's custom entry is unchanged:** one exact value, the same transcript as main's.
- **Ops is fixed, like the Director:** the picker no longer offers it and its default is `main` alone; the question is
  "Implementer roles" and says ops and the Director are always included. Whatever is chosen -- the defaults, only
  roles of one's own, or `ops` typed as well -- the plan has exactly one ops, after the others, asked its runtime,
  model and effort like any role.

Main runs first, from a git archive of BEFORE, and shows each defect; then this tree. The real role plan and the real
selector run in a child with scripted answers: no account, catalog runner, provider CLI or network is touched (no owner
is named, so no model list is read). That Router can assign to ops on a board made from these defaults is
`router_onboarding_test`'s, which provisions from the guided defaults and runs `router-assign --assignee ops`.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BEFORE = "8086551f7977c4196c117b091ca8e75cc2f1e24a"
CHECKS = 0

THE_LINE = "gameplay,graphics,generalist,ops"
SPACED = "gameplay, graphics, generalist, ops"
REASON = ("'Gameplay!' is not a role name: lower-case letters, digits, - and _, starting with a letter (64 at most)")
PROMPT = "Your roles (one or more names, separated by commas or spaces): "

# Run in a child, in the tree under test, as `python3 -c PROBE <root>`; prints one JSON document.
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
from scripts.ticket_board.prompt_schema import Choice, Field, KIND_MULTI, KIND_SINGLE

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
        got = [[s.role, s.cli, s.model, s.effort] for s in L._prompt_switchyard_role_plan(owner_user="", input_func=ask,
                                                                                           print_func=show)]
    except SystemExit as exc:
        got = {"refused": str(exc)}
    except Exception as exc:  # an answer to judge, not a crash: a plan the later questions cannot take
        got = {"raised": f"{type(exc).__name__}: {exc}"}
    return {"plan": got, "transcript": transcript}

def role(value):
    return L._validate_new_project_implementer_role(value, context="implementer role")

def many(answers, field):
    ask, show, transcript = scripted(answers)
    try:
        got = list(ts.select_many(field, input_func=ask, print_func=show))
    except ts.Cancelled as exc:
        got = {"cancelled": str(exc)}
    return {"got": got, "transcript": transcript}

def one(answers, field):
    ask, show, transcript = scripted(answers)
    try:
        got = ts.select_one(field, input_func=ask, print_func=show)
    except ts.Cancelled as exc:
        got = {"cancelled": str(exc)}
    return {"got": got, "transcript": transcript}

# `audit` is listed here and is a name the validator refuses: naming it must select it, not validate it.
listed = Field(name="roles", kind=KIND_MULTI, title="Roles", choices=(Choice("main"), Choice("ops"), Choice("app"), Choice("audit")),
               default=("main",), allow_custom=True, custom_title="Your roles", validate=role)
single = Field(name="role", kind=KIND_SINGLE, title="Role", choices=(Choice("main"), Choice("ops")), allow_custom=True,
               custom_title="Something else", validate=role)
field = L._implementer_roles_field()
out = {
    "line": plan(["n", "n", "c", "gameplay,graphics,generalist,ops"]),
    "spaced": plan(["n", "n", "c", "gameplay, graphics, generalist, ops"]),
    "mixed": plan(["n", "n", "c", "gameplay Gameplay! graphics"]),
    "defaults": plan([]),
    "no designer, no audit": plan(["n", "n"]),
    "own only": plan(["n", "n", "c", "gameplay,graphics"]),
    "ops alone": plan(["n", "n", "c", "ops"]),
    "ops twice": plan(["n", "n", "c", "ops", "c", "OPS gameplay"]),
    "listed": many(["c", "Ops, qa ops AUDIT", "", ""], listed),
    "listed then numbers": many(["c", "qa", "3", ""], listed),
    "six entries": many(["c", "r1", "c", "r2", "c", "r3", "c", "r4", "c", "r5", "c", "r6", ""], listed),
    "repeating": many(["c", "r1"] * 8, listed),
    "refusals cap": many(["zz1", "zz2", "zz3", "zz4", "zz5", "main"], listed),
    "nothing valid": many(["c", "9a 9b", "", "main", ""], listed),
    "single": one(["c", "gameplay,graphics", "gameplay"], single),
    "field": {"title": field.title, "description": field.description, "custom_title": field.custom_title,
              "choices": [c.value for c in field.choices_for({})], "default": list(field.default)},
}
print(json.dumps(out))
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


def roles(case: dict) -> list[str]:
    return [entry[0] for entry in case["plan"]] if isinstance(case["plan"], list) else case["plan"]


def asks(case: dict) -> list[str]:
    return [line for kind, line in case["transcript"] if kind == "ask"]


def shown(case: dict) -> list[str]:
    return [line for kind, line in case["transcript"] if kind == "show"]


def before(got: dict) -> None:
    """Main: the User's line refused as one bad name, by its pattern, until the question gives up; ops on offer."""
    for label in ("line", "spaced"):
        case = got[label]
        check(case["plan"] == {"refused": "switchyard: too many invalid answers for implementer roles"},
              f"main, {label}: the whole line is one value, refused until the question gives up: {case['plan']}")
        check("switchyard: implementer role must match ^[a-z][a-z0-9_-]{0,63}$" in shown(case)
              and "Implementer roles (exact value): " in asks(case),
              f"main, {label}: refused by the role pattern, at a prompt that says nothing of a list: {asks(case)[:4]}")
    check(got["field"]["choices"][:2] == ["main", "ops"] and got["field"]["default"] == ["main", "ops"]
          and got["field"]["title"] == "Implementer roles", f"main: the picker offers ops, by default: {got['field']}")
    check(roles(got["own only"]) == {"refused": "switchyard: too many invalid answers for implementer roles"},
          f"main: two names of one's own on a line are refused too: {roles(got['own only'])}")
    check(got["six entries"]["got"] == {"cancelled": "roles"},
          f"main: each name added used up one of the five attempts: {got['six entries']['got']}")


def nothing_else(got: dict, base: dict) -> None:
    """What stays as it was: a single-value custom entry, and the retry cap on refused answers."""
    check(got["single"] == base["single"] and got["single"]["got"] == "gameplay"
          and "Role (exact value): " in asks(got["single"])
          and "switchyard: implementer role must match ^[a-z][a-z0-9_-]{0,63}$" in shown(got["single"]),
          f"a single-value field's custom entry is main's, transcript and all: {got['single']}")
    check(got["refusals cap"] == base["refusals cap"] and got["refusals cap"]["got"] == {"cancelled": "roles"},
          f"five refused answers still end the question, as on main: {got['refusals cap']['got']}")


def candidate(got: dict, base: dict) -> None:
    for label in ("line", "spaced"):
        case = got[label]
        check(roles(case) == ["director", "gameplay", "graphics", "generalist", "ops"],
              f"{label}: exactly gameplay, graphics, generalist, ops, once each, after the Director: {roles(case)}")
        check(PROMPT in asks(case) and not any(line.startswith("switchyard: ") and "not a role name" in line
                                               for line in shown(case)),
              f"{label}: asked as a list, nothing refused: {asks(case)}")
        check("switchyard: the selection is now gameplay, graphics, generalist, ops. Enter keeps it; 'c' adds more "
              "names; numbers from the list are added to it and finish the question" in shown(case),
              f"{label}: the confirmation lists the whole selection and says what Enter and numbers do: {shown(case)}")
        check(all(entry[1] for entry in case["plan"]) and [e for e in case["plan"] if e[0] == "ops"][0][1] == "codex"
              and "ops model [GPT-6.1-Sol]: " in asks(case)  # one question: its row decides the runtime (SYRD-1096)
              and "ops effort [high]: " in asks(case),
              f"{label}: ops is asked its model and effort like any implementer: {case['plan']}")
    mixed = got["mixed"]
    check(roles(mixed) == ["director", "gameplay", "graphics", "ops"] and f"switchyard: {REASON}" in shown(mixed),
          f"an invalid name among valid ones is refused by name, in words, and the valid ones are kept: {shown(mixed)}")
    check(not any("^[a-z]" in line for line in shown(mixed)), "the reason is words, not the pattern")

    defaults = got["defaults"]
    check(roles(defaults) == ["designer", "director", "audit", "main", "ops"],
          f"the defaults: director (with designer and audit) + main + ops: {roles(defaults)}")
    check(roles(got["no designer, no audit"]) == ["director", "main", "ops"],
          f"without designer and audit: director + main + ops: {roles(got['no designer, no audit'])}")
    field = got["field"]
    check(field["choices"] == ["main", "app", "research", "perf"] and field["default"] == ["main"],
          f"ops is not in the picker, and main alone is the default: {field}")
    check(field["title"] == "Implementer roles"
          and field["description"] == "ops and the Director are always included; choose any others"
          and field["custom_title"] == "Your roles",
          f"the question is the implementer roles, and says ops and the Director are always included: {field}")
    check("Implementer roles [main]: " in asks(defaults)
          and "  ops and the Director are always included; choose any others" in shown(defaults)
          and not any(") ops" in line for line in shown(defaults)[:shown(defaults).index("  c) Your roles")]),
          f"as it is shown: {shown(defaults)[:8]}")
    # Ops is an implementer like any other after the picker: the research stage and the plan gate offer it as an owner.
    check("  3) ops -- research done by ops; no extra session or cost" in shown(defaults)
          and "  4) ops -- the plan owned by ops" in shown(defaults),
          f"later questions offer ops among the implementers: {[x for x in shown(defaults) if ') ops' in x]}")
    check(roles(got["own only"]) == ["director", "gameplay", "graphics", "ops"],
          f"only roles of one's own: ops is still there: {roles(got['own only'])}")
    check(roles(got["ops alone"]) == ["director", "ops"] and roles(got["ops twice"]) == ["director", "gameplay", "ops"],
          f"ops typed, once or twice and in any case, is one ops, silently: {roles(got['ops alone'])} "
          f"{roles(got['ops twice'])}")
    check(not any("ops" in line and ("duplicate" in line or "not a role" in line or "reserved" in line)
                  for case in ("ops alone", "ops twice") for line in shown(got[case])),
          "and nothing is said against it")

    listed = got["listed"]
    check(listed["got"] == ["ops", "qa", "audit"] and not any("reserved" in line for line in shown(listed)),
          f"a listed choice named in the custom entry selects it, once, in any case, even one the validator would "
          f"refuse: {listed['got']} {shown(listed)}")
    check(got["listed then numbers"]["got"] == ["app", "qa"],
          f"numbers after names add to the selection and finish: {got['listed then numbers']['got']}")
    check(got["six entries"]["got"] == ["r1", "r2", "r3", "r4", "r5", "r6"],
          f"adding names is not an attempt: six entries and Enter: {got['six entries']['got']}")
    check(got["repeating"]["got"] == {"cancelled": "roles"}
          and sum(1 for line in asks(got["repeating"]) if line == PROMPT) == 6,
          f"an entry that adds nothing new is an attempt: the same name again ends the question: {got['repeating']}")
    nothing = got["nothing valid"]
    # This field's validator is the shared one, so each name gets that validator's own refusal, one per name.
    check(nothing["got"] == ["main"]
          and shown(nothing).count("switchyard: implementer role must match ^[a-z][a-z0-9_-]{0,63}$") == 2
          and "switchyard: name at least one, or type 'cancel'" in shown(nothing),
          f"a line with nothing valid, or nothing at all, asks again, each name refused on its own: {shown(nothing)}")
    nothing_else(got, base)


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="syrd929-") as tmp:
        base = probe(tree_at(BEFORE, Path(tmp) / "before"))
    before(base)
    candidate(probe(ROOT), base)
    print(f"new_project_role_list_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
