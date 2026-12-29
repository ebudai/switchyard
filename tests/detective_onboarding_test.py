#!/usr/bin/env python3
"""SYRD-1231: the Detective is a default-off choice of `switchyard new`, and one command turns it on or off later.

* **Asked** after Router: off by default; on asks its model and effort, Sonnet 5.6 at high on claude.
* **Recorded** as `project.detective`, only when on; a malformed or impossible record is refused. `team-launcher design`
  takes `--detective-runtime/--detective-model/--detective-effort`.
* **Applied** by the real `new_project_command`: the role in the declared workflow and the board's SQL, and a detached
  launcher entry with its own model and effort. Off, nothing names it anywhere.
* **A real board** takes that SQL, and `switchyard detective-role <project> enable|disable` changes one that exists, with
  its launcher configuration.

Nothing is provisioned: `new_project_command` runs without --execute against a recorder, and the board is a throwaway one.
"""

from __future__ import annotations

import contextlib
import copy
import importlib
import io
import json
import os
import tempfile
from pathlib import Path

import router_onboarding_test as ro  # noqa: E402  (sets sys.path, isolates tmux)
from model_policy_fixture import not_commercial  # noqa: E402

from scripts import detective_onboarding, team_launcher as launcher  # noqa: E402
from scripts.ticket_board.batch_detective import CAPABILITY  # noqa: E402
from scripts.ticket_board.detective_setup import DETECTIVE_PROMPT, with_detective, without_detective  # noqa: E402
from scripts.ticket_board.workflow_config import validate  # noqa: E402
import offline_model_list  # noqa: E402,F401  (no public model list is fetched, SYRD-1096)

rc, t = ro.rc, ro.t
not_commercial("cerulean")
CHECKS = 0
CHOSEN = (("runtime", "claude"), ("model", "claude-opus-5"), ("effort", "low"))
NONE = {"Include designer role": "n", "Include audit role": "n"}


def check(condition: object, detail: object) -> None:
    global CHECKS
    CHECKS += 1
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")


def role(document: dict, name: str = "detective") -> dict | None:
    return ro.role(document, name)


# -- asked ----------------------------------------------------------------------------------------------------------

def test_it_is_offered_off_and_walks_its_model() -> None:
    plan, prompts, out = ro.guided(NONE)
    check([p.role for p in plan] == ["director", "main", "ops"], f"Enter creates none: {plan}")
    check(sum(p.startswith("Detective (optional)") for p in prompts) == 1 and "no extra cost" in out, "asked once, with its cost")
    plan, prompts, _ = ro.guided({**NONE, "Detective (optional)": "on"})
    chosen = plan[-1]
    check((chosen.role, chosen.cli, chosen.model, chosen.effort) == ("detective", "claude", "claude-sonnet-5-6", "high"),
          f"Enter all through takes a mid-size model: {chosen}")
    at = next(i for i, p in enumerate(prompts) if p.startswith("Detective"))
    check([p.split(" [")[0] for p in prompts[at:at + 4]] == ["Detective (optional)", "detective model",
                                                            "detective effort", "Documentation gate (optional)"], prompts[at:])
    roles, record = detective_onboarding.split_role_plan(plan)
    check([p.role for p in roles] == ["director", "main", "ops"]
          and record == (("runtime", "claude"), ("model", "claude-sonnet-5-6"), ("effort", "high")), (roles, record))
    check("on (claude -> claude-sonnet-5-6 -> effort high)" in detective_onboarding.summary_line(record, project="p")
          and ": off --" in detective_onboarding.summary_line(()), "the summary says either")
    both, _, _ = ro.guided({**NONE, "Router (optional)": "on", "Detective (optional)": "on"})
    check([p.role for p in both][-2:] == ["router", "detective"], f"beside Router: {both}")
    alone, prompts, _ = ro.guided({**NONE, "Your roles": "ops", "Detective (optional)": "on"}, implementers="c")
    check(alone[-1].role == "detective" and not any(p.startswith("Router") for p in prompts),
          f"with one implementer Router is not offered and this is: {alone}")


# -- recorded -------------------------------------------------------------------------------------------------------

def write_artifact(path: Path, repo: Path, *, detective=(), router=(), roles=("main", "ops")) -> None:
    launcher._write_initial_switchyard_project_artifact(
        project_name="Cerulean", slug="cerulean", owner_user=ro.ME, project_dir=repo, artifact_path=path,
        design_document=repo / "DESIGN.md", owner_shell="/bin/bash", implementer_roles=roles,
        role_clis=(("director", "claude"), *((r, "codex") for r in roles)), include_designer=False, include_audit=False,
        audit_roles=(), router=router, detective=detective)


def test_the_design_record() -> None:
    with tempfile.TemporaryDirectory(prefix="syrd1231o-") as tmp:
        root = Path(tmp)
        on, off = root / "on" / "cerulean.project.json", root / "off" / "cerulean.project.json"
        write_artifact(on, root, detective=CHOSEN)
        write_artifact(off, root)
        check(json.loads(on.read_text())["project"]["detective"]
              == {"enabled": True, "runtime": "claude", "model": "claude-opus-5", "effort": "low"}, "on is an explicit record")
        check("detective" not in json.loads(off.read_text())["project"], "off writes nothing")
        check(launcher.load_project_design_artifact(on).detective == CHOSEN
              and launcher.load_project_design_artifact(off).detective == (), "both read back")

        def read(record: object, roles=("main", "ops")) -> object:
            path = root / "-".join(roles) / "cerulean.project.json"
            write_artifact(path, root, roles=roles)
            raw = json.loads(path.read_text())
            raw["project"]["detective"] = record
            path.write_text(json.dumps(raw))
            try:
                return launcher.load_project_design_artifact(path).detective
            except SystemExit as exc:
                return str(exc)

        check(read({"enabled": False, "runtime": "claude"}) == () and read(None) == (), "an explicit off is off")
        check(read({"enabled": True, "runtime": "claude"}) == (("runtime", "claude"), ("model", "claude-sonnet-5-6"), ("effort", "high")),
              "what is left out is the default")
        check(read({"enabled": True, "runtime": "codex"}) == (("runtime", "codex"),), "on another runtime, that runtime's own")
        for record, words in (
            ("yes", "must be a JSON object"),
            ({"enabled": "true"}, "project.detective.enabled' must be a JSON boolean"),
            ({"enabled": True}, "runtime must be one of"),
            ({"enabled": True, "runtime": "claude", "slot": 1}, "unknown key 'slot'"),
            ({"enabled": True, "runtime": "agy", "effort": "low"}, "which agy does not take"),
            ({"enabled": True, "runtime": "claude", "model": 5}, "project.detective.model' must be a JSON string"),
        ):
            check(words in str(read(record)), (record, read(record)))
        check("names a role 'detective'" in str(read({"enabled": True, "runtime": "claude"}, ("main", "detective"))),
              "an implementer of that name cannot be beside it")

        code, project, _ = ro.design(root)
        check(code == 0 and "detective" not in project, f"no flag, none: {code}")
        code, project, _ = ro.design(root, "--detective-runtime", "codex", "--detective-model", "gpt-5.5", "--detective-effort", "low")
        check(code == 0 and project.get("detective") == {"enabled": True, "runtime": "codex", "model": "gpt-5.5", "effort": "low"}, project)
        code, project, _ = ro.design(root, "--detective-model", "gpt-5.5")
        check(code not in (0, None) and "need --detective-runtime" in str(code) and not project, code)


# -- applied --------------------------------------------------------------------------------------------------------

def built(tmp: Path, name: str, **record: object) -> tuple[Path, dict, dict]:
    write_artifact(tmp / name / ".switchyard" / "cerulean.project.json", tmp / name, **record)
    code, printed = ro.provision(tmp / name / ".switchyard" / "cerulean.project.json", tmp / f"out-{name}")
    check(code == 0, (name, code, printed[-600:]))
    out = tmp / f"out-{name}"
    return out, json.loads((out / "plan.json").read_text())["workflow"], json.loads((out / "cerulean.json").read_text())


def applied(tmp: Path) -> Path:
    out, workflow, config = built(tmp, "on", detective=CHOSEN)
    declared = role(workflow)
    check(declared and declared["active"] and declared["capabilities"] == [CAPABILITY] and declared["slot"] is None
          and declared["ephemeral"] and declared["fallbacks"] == "ranked" and declared["target"] == "cerulean-detective:0.0"
          and workflow["batch_testing"] == {"every": 5}, f"declared, detached, ephemeral, with a fallback: {declared}")
    entry = next(r for r in config["roles"] if r["role"] == "detective")
    check(entry.get("detached") is True and "slot" not in entry and entry["cli"] == ["claude"]
          and (entry.get("model"), entry.get("effort")) == ("claude-opus-5", "low")
          and entry["env"].get("TICKET_BOARD_ROLE_ONBOARDING_PROMPT") == DETECTIVE_PROMPT, f"its own model, not its template's: {entry}")
    check({r["role"]: r.get("slot") for r in config["roles"] if not r.get("detached")} == {"director": 0, "main": 1, "ops": 2},
          "every other pane keeps its place")
    check(any(r.role == "detective" and r.detached for r in launcher.load_project_config("cerulean", out / "cerulean.json").roles),
          "the launcher loads it")
    again = tmp / "retry"
    code, _ = ro.provision(tmp / "on" / ".switchyard" / "cerulean.project.json", again)
    check(code == 0 and (again / "cerulean-workflow.sql").read_text() == (out / "cerulean-workflow.sql").read_text(),
          "a retry from the artifact renders the same board")

    off, workflow, config = built(tmp, "off")
    check(role(workflow) is None and "detective" not in (off / "cerulean.json").read_text()
          and '"detective"' not in (off / "cerulean-workflow.sql").read_text(), "off: named nowhere")
    _, workflow, config = built(tmp, "both", detective=(("runtime", "codex"),), router=ro.ROUTER)
    entry = next(r for r in config["roles"] if r["role"] == "detective")
    check(role(workflow, "router")["active"] and role(workflow)["active"] and entry["cli"] == ["codex"] and "model" not in entry
          and "effort" not in entry, f"beside Router, on codex's own default: {entry}")
    return out


# -- a real board, and the command on one that exists ---------------------------------------------------------------

def command(cluster, board) -> None:
    folder = cluster.root / "launcher"
    folder.mkdir()
    project = cluster.root / "project"
    (project / "docs" / "onboarding").mkdir(parents=True)
    (cluster.root / "cerulean.project.json").write_text(json.dumps({"project": {"repository": str(project)}}))
    config = folder / "cerulean.json"
    config.write_text(json.dumps({
        "project": "cerulean", "layout": "layout.json", "board_url": board.base,
        "roles": [{"role": "main", "cli": ["/nonexistent/claude"], "slot": 3, "model": "the-template-model"}],
        "worktree_base": str(cluster.root / "worktrees"), "repository": str(project)}))
    t.TEST_WRITE_TOKEN = board.server.write_token

    def declare(document: dict) -> None:
        t.post_json(board.base, "/api/tickets/actions/configure_workflow", {
            "document": validate(document), "dry_run": False,
            "expected_revision": int(t.psql(board.admin, "SELECT coalesce(max(revision), 0) FROM ticket_board.workflow_configuration;"))},
            caller="director")

    declare(copy.deepcopy(rc.SHIPPED))
    os.environ.update(TICKET_BOARD_WRITE_TOKEN=board.server.write_token, TICKET_BOARD_CALLER_ROLE="director")
    for name in ("scripts.ticket_board.write_client", "scripts.workflow_manage"):
        importlib.reload(importlib.import_module(name))
    check("detective-role" in launcher.SWITCHYARD_UNPRIVILEGED_COMMANDS, "the Director does it without root")
    previous, launcher.DEFAULT_CONFIG_DIR = launcher.DEFAULT_CONFIG_DIR, folder

    def run(*argv: str) -> tuple[object, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            try:
                code = launcher.switchyard_main(["detective-role", "cerulean", *argv])
            except SystemExit as exc:
                code = exc.code
        return code, f"{code} {out.getvalue()}"

    def entry() -> dict | None:
        return next((r for r in json.loads(config.read_text())["roles"] if r["role"] == "detective"), None)

    try:
        code, said = run("enable")
        check(code != 0 and "does not test in batches" in said and role(board.document()) is None, f"nothing to judge there: {said[-300:]}")
        declare({**board.document(), "batch_testing": {"every": 5}})
        before = board.document()
        code, said = run("enable", "--dry-run")
        check(code == 0 and "switchyard-detective" in said and board.document() == before and entry() is None, f"a dry run changes nothing: {code}")
        code, said = run("enable")
        check(code == 0 and role(board.document())["active"] and role(board.document())["runtime"] == "claude", said[-400:])
        check("has no session yet" in said and "`switchyard start cerulean`" in said, f"and it says what starts it: {said[-900:]}")
        check(entry() and entry().get("detached") is True and entry()["cli"] == ["claude"]
              and (entry()["model"], entry()["effort"]) == ("claude-sonnet-5-6", "high"), f"Sonnet, not the template's model: {entry()}")
        # The Director's own onboarding text is filled in by every command that changes the workflow.
        plain = lambda document: [{k: v for k, v in r.items() if (r["name"], k) != ("director", "onboarding_prompt")}  # noqa: E731
                                  for r in document["roles"] if r["name"] != "detective"]
        check(plain(board.document()) == plain(before) and board.document()["stages"] == before["stages"], "nothing else changed")
        code, said = run("enable")
        check(code != 0 and "already has an active detective" in said, said[-300:])
        code, said = run("disable")
        check(code == 0 and role(board.document())["active"] is False and entry() is None, said[-400:])
        check("switchyard start" not in said, "nothing to start")
        code, said = run("disable")
        check(code != 0 and "no active detective" in said, said[-300:])
        code, said = run("enable", "--runtime", "codex")
        check(code == 0 and role(board.document())["runtime"] == "codex" and entry()["cli"] == ["codex"]
              and "model" not in entry() and "effort" not in entry(), f"back, on codex's own default: {entry()} {said[-300:]}")
        code, said = run("disable")
        code, said = run("enable", "--runtime", "claude", "--model", "claude-opus-5-6", "--effort", "low")
        check(code == 0 and (entry()["model"], entry()["effort"]) == ("claude-opus-5-6", "low"), f"or the model named: {entry()} {said[-300:]}")
    finally:
        launcher.DEFAULT_CONFIG_DIR = previous


def boards(tmp: Path, out: Path) -> None:
    with rc.temporary_cluster(prefix="syrd1231o-", shutdown="immediate") as cluster:
        board = rc.Board(cluster, "existing", migrate=False)
        try:
            command(cluster, board)
        finally:
            board.close()
        fresh = rc.Board(cluster, "fresh", migrate=False)
        try:
            t.psql(fresh.admin, (out / "cerulean-workflow.sql").read_text())
            check(role(fresh.document())["active"] and without_detective(fresh.document()), "a new project's board has it")
            check(t.psql(fresh.admin, "SELECT ticket_board.test_batch_detective();") == "detective", "and hands a batch to it")
        finally:
            fresh.close()


def test_it_is_refused_where_it_cannot_work() -> None:
    document = {**copy.deepcopy(rc.SHIPPED), "project": "cerulean", "batch_testing": {"every": 5}}
    check(role(with_detective(document, runtime="claude"))["active"], "the shape is good")
    for change, words in (({"batch_testing": None}, "does not test in batches"), ({"project": None}, "names no project")):
        broken = {k: v for k, v in {**document, **change}.items() if v is not None}
        try:
            said = str(with_detective(broken, runtime="claude"))
        except ValueError as exc:
            said = str(exc)
        check(words in said, said[-300:])


def main() -> int:
    for key in [k for k in os.environ if k.startswith(("TICKET_BOARD_", "PGU_TICKET_BOARD_", "DIRECTORCTL"))]:
        os.environ.pop(key)
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    with tempfile.TemporaryDirectory(prefix="syrd1231p-") as tmp:
        boards(Path(tmp), applied(Path(tmp)))
    print(f"detective_onboarding_test: ok ({CHECKS} checks)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
