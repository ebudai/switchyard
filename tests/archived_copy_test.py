#!/usr/bin/env python3
"""SYRD-1085: no project command acts on the copy of a project a move into its VM left behind.

`switchyard recover-display sapi` once loaded sapi's archived configuration on the host, compared it with the live
board in the VM, whose port the host forwards, and could have started a second Director against it. Here every verb
`switchyard` recognizes is run, by its real entry point, against a registry that marks a project moved into its VM.
A Python audit hook records and blocks every process start, connection and write, whatever code would make it.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

CHECKS = 0
SLUG, HERE, HOME = "movedvm", "stayhere", "movedhome"
VM = ["switchyard", "vm", SLUG, "--", "sudo"]

#: Every verb that takes a project, with words that carry it to where it would load one. A new verb must be added here,
#: or to the exemptions below, or `test_every_verb_is_accounted_for` fails.
VERBS = {
    "board-skill": ["install", "--project", SLUG], "upgrade": [SLUG], "repair-boundary": [SLUG, "--apply"],
    "approve-desktop": ["--gui-user", SLUG], "adopt-workflow": [SLUG, "--apply"], "migrate-workflow": [SLUG, "--apply"],
    "rebind-workflow-panes": [SLUG, "--apply"],
    "rebind-director": [SLUG, "--cli", "codex", "--hold", "1", "--reason-file", "/dev/null", "--apply"],
    "break-glass": [SLUG, "--cli", "codex", "--hold", "1", "--allow", "x", "--reason-file", "/dev/null", "--apply"],
    "resume-provision": [SLUG], "finish-upgrade": [SLUG], "cutover-roles": [SLUG], "publication-status": [SLUG],
    "privileged-action": [SLUG, "deploy-release"], "install-shared-release": ["--commit", SLUG],
    "release-status": [SLUG, "--close"], "deploy-release": [SLUG, "--commit", "0" * 40], "database-auth": [SLUG],
    "add-role": [SLUG, "extra", "--cli", "claude"], "worker-pool": [SLUG, "start", "main-1"],
    "ephemeral": [SLUG, "enable", "--apply"], "set-owner-identity": [SLUG, "--clear"],
    "present": [SLUG, "recover", "main"], "attach": [SLUG, "director"], "replace-window": [SLUG],
    "set-vcs-close-role": [SLUG, "main"],
    "set-role-runtime": [SLUG, "director", "--cli", "claude", "--reason", "a b"],
    "reconcile-role-models": [SLUG], "restart-role": [SLUG, "director"], "agy-credential": ["show", SLUG],
    "seed-role-credentials": [SLUG], "role-prompt": ["clear", "main", "--project", SLUG],
    "design-stage": ["enable", "--project", SLUG], "router-role": ["enable", f"--project={SLUG}"],
    "detective-role": ["enable", "--project", SLUG],
    "documentation-gate": ["enable", "--project", SLUG], "publisher": ["enable", "--project", SLUG],
    "research-stage": ["enable", "--project", SLUG], "plan-gate": ["enable", "--project", SLUG],
    "onboarding-readiness": [SLUG], "teardown": [SLUG, "--yes"], "validate-models": [SLUG],
    "adopt-conversation": [SLUG, "main", "0" * 36], "local-model": ["status", SLUG],
    "set-commercial": [SLUG, "no", "--reason", "x"],  # SYRD-1092
}
#: Take no project, so naming one here is only a stray word; refused all the same, and no exact command is owed.
NO_PROJECT = {"board-skill", "approve-desktop", "install-shared-release", "database-auth", "agy-credential",
              "onboarding-readiness", "local-model"}
#: How the work is done there, for each of the others: what stands before the command as it was typed.
SUDO, PKEXEC, PANE = " ".join(VM), " ".join([*VM, "pkexec"]), f"run it in {SLUG}'s Director pane:"
ROUTES = {
    "adopt-workflow": PKEXEC, "break-glass": PKEXEC, "migrate-workflow": PKEXEC, "rebind-director": PKEXEC,
    "rebind-workflow-panes": PKEXEC, "repair-boundary": PKEXEC, "set-commercial": PKEXEC,
    "adopt-conversation": PANE, "design-stage": PANE, "documentation-gate": PANE, "ephemeral": PANE,
    "finish-upgrade": PANE, "plan-gate": PANE, "present": PANE, "privileged-action": PANE, "publisher": PANE,
    "research-stage": PANE, "role-prompt": PANE, "router-role": PANE, "detective-role": PANE, "set-role-runtime": PANE, "worker-pool": PANE,
    "add-role": SUDO, "attach": SUDO, "cutover-roles": SUDO, "deploy-release": SUDO, "publication-status": SUDO,
    "reconcile-role-models": SUDO, "release-status": SUDO, "replace-window": SUDO, "restart-role": SUDO,
    "resume-provision": SUDO, "seed-role-credentials": SUDO, "set-owner-identity": SUDO, "set-vcs-close-role": SUDO,
    "teardown": SUDO, "upgrade": SUDO, "validate-models": SUDO,
}

DRIVER = r'''
import json, os, sys
from pathlib import Path
sys.path.insert(0, os.environ["AC_ROOT"])
from scripts import team_launcher as tl, switchyard_dispatch, switchyard_commands, launcher_dispatch, command_crossing
from scripts import presentation_controller, project_vm_panes, tenant_placement
touched, watching = [], False
class Blocked(BaseException):
    pass
def hook(event, args):
    if not watching:
        return
    wrote = (event == "open" and isinstance(args[2], int) and args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT)
             and str(args[0]) != "/dev/null")
    if wrote or event in ("subprocess.Popen", "os.exec", "os.posix_spawn", "os.fork", "os.forkpty", "os.system",
                          "socket.connect", "os.kill", "os.rename", "os.remove", "os.rmdir", "os.mkdir", "os.chmod",
                          "os.chown", "os.symlink", "os.link", "shutil.rmtree"):
        touched.append(event + " " + repr(args)[:160])
        raise Blocked(event)
sys.addaudithook(hook)
def loads(name, real):
    def load(*a, **k):
        touched.append("loaded a configuration: " + name)
        return real(*a, **k)
    return load
for name in ("load_project_config", "_load_switchyard_project_config_for_command"):
    setattr(tl, name, loads(name, getattr(tl, name)))
import contextlib, io
answers = []
for case in json.loads(os.environ["AC_CASES"]):
    touched.clear()
    out, code = io.StringIO(), None
    main = launcher_dispatch.main if case[0] == "team-launcher" else switchyard_dispatch.switchyard_main
    argv = case[1:] if case[0] == "team-launcher" else case
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        root = None if case[0] == "team-launcher" else switchyard_commands.switchyard_invocation_requires_root(argv)
        watching = True
        try:
            code = main(list(argv))
        except SystemExit as exc:
            code = exc.code
        except Blocked as exc:
            code = "blocked: " + str(exc)
        except BaseException as exc:
            code = type(exc).__name__ + ": " + str(exc)
        finally:
            watching = False
    answers.append({"code": code, "out": out.getvalue(), "touched": list(touched), "root": root})
print("ANSWERS " + json.dumps(answers))
'''


def check(condition: object, detail: str) -> None:
    global CHECKS
    assert condition, detail
    CHECKS += 1


def config(root: Path, slug: str) -> Path:
    path = root / "config" / f"{slug}.json"
    path.parent.mkdir(exist_ok=True)
    for role in ("director", "main"):
        (root / "work" / slug / role).mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "project": slug, "board_url": "http://127.0.0.1:1/", "role_state_isolation": True,
        "roles": [{"role": "director", "cli": "claude", "slot": 0, "workdir": str(root / "work" / slug / "director")},
                  {"role": "main", "cli": "codex", "slot": 1, "workdir": str(root / "work" / slug / "main")}]}))
    return path


def stage(root: Path) -> Path:
    registry = root / "registry"
    registry.mkdir()
    for slug, name, placement in ((SLUG, "Moved Project", {"state": "archived", "moved_to": "vm", "by": "test",
                                                           "at": "2026-12-07T00:00:00Z"}),
                                  (HERE, "Stay Here", None),
                                  (HOME, "Moved Home", {"state": "archived", "moved_to": "host", "by": "test",
                                                        "at": "2026-12-08T00:00:00Z"})):
        entry = {"schema": "switchyard.project-registry.v1", "slug": slug, "name": name,
                 "config": str(config(root, slug)), "config_path": str(config(root, slug))}
        (registry / f"{slug}.json").write_text(json.dumps({**entry, **({"placement": placement} if placement else {})}))
    return registry


def run(root: Path, cases: list[list[str]], **environ: str) -> list[dict]:
    done = subprocess.run(
        [sys.executable, "-s", "-B", "-c", DRIVER], capture_output=True, text=True, cwd=root, timeout=300,
        stdin=subprocess.DEVNULL,
        env={"PATH": "/usr/bin:/bin", "HOME": str(root), "LANG": "C.UTF-8", "AC_ROOT": str(ROOT),
             "AC_CASES": json.dumps(cases), "SWITCHYARD_PROJECT_REGISTRY_DIR": str(root / "registry"), **environ})
    line = next((x for x in done.stdout.splitlines() if x.startswith("ANSWERS ")), None)
    assert line, f"the driver ended without answers: {done.stdout[-500:]} {done.stderr[-2000:]}"
    return json.loads(line.removeprefix("ANSWERS "))


def snapshot(root: Path) -> dict:
    return {str(p): (p.read_bytes(), p.stat().st_mtime_ns) for p in sorted(root.rglob("*")) if p.is_file()}


def test_every_verb_run_from_the_host_does_nothing_to_the_copy(root: Path) -> None:
    before = snapshot(root)
    cases = [[verb, *words] for verb, words in VERBS.items()]
    cases += [[verb.upper(), *words] for verb, words in VERBS.items() if verb in ("upgrade", "restart-role")]
    cases += [["upgrade", "Moved", "Project"], ["restart-role", "Moved Project", "director"]]
    acted = []
    for case, answer in zip(cases, run(root, cases)):
        said = answer["out"] + str(answer["code"])
        if answer["touched"] or answer["code"] != 1 or "Nothing was changed" not in said:
            acted.append((case, answer["code"], answer["touched"][:2], answer["out"][-200:]))
        elif answer["root"]:
            acted.append((case, "root is asked for before the refusal"))
    check(acted == [], f"{len(acted)} of {len(cases)} commands did not refuse the archived copy untouched: {acted[:6]}")
    check(snapshot(root) == before, "and not a byte of the archived copy or its record changed")


def test_team_launcher_refuses_it_too(root: Path) -> None:
    cases = [["team-launcher", SLUG], ["team-launcher", SLUG, "add-role", "x"],
             ["team-launcher", SLUG, "pane", "director", "attach-or-start"]]
    # Named with its file, the slug is taken as typed, and the loader accepts it in any case.
    archived = str(root / "config" / f"{SLUG}.json")
    cases += [["team-launcher", typed, "--config", archived] for typed in (SLUG, SLUG.upper(), SLUG.title(), f" {SLUG} ")]
    for case, answer in zip(cases, run(root, cases)):
        check(answer["touched"] == [] and "the copy here is archived" in str(answer["code"])
              and f"`switchyard {SLUG}`" in str(answer["code"]), f"{case}: {answer}")


def test_the_command_that_does_the_work_is_printed_exactly(root: Path) -> None:
    import shlex

    def there(*words: str) -> str:
        return f"`{shlex.join([*VM, *words])}`"

    wanted = {
        ("restart-role", SLUG, "director"): there("switchyard", "restart-role", SLUG, "director"),
        ("restart-role", SLUG, "it's"): there("switchyard", "restart-role", SLUG, "it's"),
        ("upgrade", "--dry-run", SLUG): there("switchyard", "upgrade", "--dry-run", SLUG),
        ("repair-boundary", SLUG, "--apply"): there("pkexec", "switchyard", "repair-boundary", SLUG, "--apply"),
        ("break-glass", SLUG): there("pkexec", "switchyard", "break-glass", SLUG),
        ("present", SLUG, "recover", "director"): f"run `switchyard recover-display {SLUG}`",
        ("present", SLUG, "list"): f"Director pane: `switchyard present {SLUG} list`",
        ("worker-pool", SLUG): f"Director pane: `switchyard worker-pool {SLUG}`",
        ("role-prompt", "clear", "main", "--project", SLUG): "Director pane: `switchyard role-prompt clear main",
        ("teardown", SLUG): "its live board included",
        ("rebind-director", SLUG, "--reason-file", "/tmp/why"): "a path in it is read in the VM, not here",
    }
    for (case, text), answer in zip(wanted.items(), run(root, [list(case) for case in wanted])):
        check(text in answer["out"], f"{case}: {text!r} in {answer['out']!r}")


def test_every_verb_names_the_way_that_works_there(root: Path) -> None:
    import shlex

    check(set(ROUTES) == set(VERBS) - NO_PROJECT, f"every verb of a project has one: {set(ROUTES) ^ (set(VERBS) - NO_PROJECT)}")
    cases = [[verb, *VERBS[verb]] for verb in ROUTES]
    wrong = []
    for case, answer in zip(cases, run(root, cases)):
        typed = shlex.join(["switchyard", *case])
        wanted = f"{PANE} `{typed}`" if ROUTES[case[0]] is PANE else f"`{ROUTES[case[0]]} {typed}`"
        if wanted not in answer["out"] or answer["out"].count("`switchyard vm ") != (ROUTES[case[0]] is not PANE):
            wrong.append((case[0], wanted, answer["out"]))
    check(wrong == [], f"{len(wrong)} name another way: {wrong[:3]}")


def test_a_runtime_change_is_the_directors(root: Path) -> None:
    """Root may only repair a stopped role's model while the Director is down (SYRD-593): that alone is named for it."""
    import shlex

    repair = [["set-role-runtime", SLUG, "main", "--model", "m 1"], ["set-role-runtime", SLUG, "main", "--model=", "--cli", "codex"],
              ["set-role-runtime", SLUG, "main", "--cli", "codex", "--model", "m", "--dry-run"]]
    others = [["set-role-runtime", SLUG, "main", "--cli", "codex"],
              ["set-role-runtime", SLUG, "main", "--model", "m", "--effort", "high"],
              ["set-role-runtime", SLUG, "main", "--model", "m", "--force", "--reason", "x"],
              ["set-role-runtime", SLUG, "main", "--no-local-qwen", "--model", "m"]]
    for case, answer in zip(repair + others, run(root, repair + others)):
        typed = shlex.join(["switchyard", *case])
        check(f"{PANE} `{typed}`" in answer["out"], f"{case}: the Director's pane: {answer['out']}")
        as_root = f"only if its Director and that role are both stopped, and only the model changes, run it as root there: `{SUDO} {typed}`"
        check((as_root in answer["out"]) == (case in repair) and ("sudo" in answer["out"]) == (case in repair),
              f"{case}: root's one switch, named where it can be that one: {answer['out']}")


def test_a_copy_left_in_the_vm_sends_to_the_host(root: Path) -> None:
    cases = [["restart-role", HOME, "main"], ["repair-boundary", HOME, "--apply"], ["present", HOME, "list"]]
    for case, answer in zip(cases, run(root, cases)):
        check(f"run it on the host: `switchyard {' '.join(case)}`" in answer["out"] and "switchyard vm" not in answer["out"]
              and "Director pane" not in answer["out"] and answer["touched"] == [], f"{case}: {answer}")


def test_which_project_a_command_is_aimed_at(root: Path) -> None:
    from scripts import archived_copy

    registry = root / "registry"

    def aimed(*argv: str, **environ: str) -> bool:
        return bool(archived_copy.refusal(list(argv), environ=environ, registry_dir=registry))

    check(aimed("restart-role", "Moved Project", "x") and aimed("upgrade", "moved-project") and aimed("upgrade", SLUG.upper()),
          "its slug, its display name or that name's slug, in any case")
    check(not aimed("restart-role", HERE, SLUG), "a role that shares its name is not the project")
    check(aimed("set-role-runtime", "--reason", HERE, SLUG, "main"), "an option's value does not hide it")
    check(aimed("restart-role", "--dry-run", SLUG, "main"), "nor does a flag before it")
    check(not aimed("upgrade", HERE) and not aimed("upgrade", "nosuch") and not aimed("upgrade"), "another project is not")
    check(aimed("router-role", "enable", TICKET_BOARD_PROJECT=SLUG), "a Director's verb with none named is its pane's")
    check(not aimed("router-role", "enable", "--project", HERE, TICKET_BOARD_PROJECT=SLUG), "unless it names another")
    check(not aimed("local-model", "status", TICKET_BOARD_PROJECT=SLUG), "a verb that takes no project has no pane's")
    check(not aimed("restart-role", SLUG, "--help") and aimed("upgrade", SLUG, "--", "--help"),
          "help is help, and a word after -- is not an option")
    check(not aimed("status", SLUG) and not aimed("rollout-log", SLUG) and not aimed("recover-display", SLUG),
          "what reads, and what already works in the VM, is let through")


def test_every_verb_is_accounted_for(root: Path) -> None:
    from scripts import archived_copy, team_launcher

    exempt = archived_copy.IN_THE_VM | archived_copy.READS | archived_copy.NOT_OF_A_PROJECT
    check(exempt == {"start", "stop", "restart", "recover-display", "vm", "vm-upgrade", "vm-restart",
                     "vm-install-release", "vm-resize", "paste-image", "status", "rollout-log", "new", "register"},
          f"a verb let through to the archived copy is a decision, made here too: {sorted(exempt)}")
    check(set(VERBS) | exempt == set(team_launcher.SWITCHYARD_COMMANDS) and not set(VERBS) & exempt,
          f"every recognized verb is run above or let through: "
          f"{sorted(set(team_launcher.SWITCHYARD_COMMANDS) ^ (set(VERBS) | exempt))}")
    check(archived_copy.DIRECTORS_PANE | archived_copy.THROUGH_PKEXEC <= set(VERBS) - NO_PROJECT, "and the two lists name real ones")


def test_a_project_that_is_here_is_as_it_was(root: Path) -> None:
    cases = [["restart-role", HERE, "director"], ["present", HERE, "list"], ["upgrade", HERE],
             ["recover-display", HERE], ["team-launcher", HERE, "pane", "director", "attach"]]
    for case, answer in zip(cases, run(root, cases)):
        check("archived" not in answer["out"] + str(answer["code"]) and answer["touched"],
              f"{case} still goes on to load its configuration or cross to its owner: {answer}")


def test_with_nothing_moved_no_command_is_judged(root: Path) -> None:
    from scripts import archived_copy

    with tempfile.TemporaryDirectory() as empty:
        for registry in (Path(empty), Path(empty) / "none"):
            check(archived_copy.refusal(["upgrade", SLUG], environ={}, registry_dir=registry) == "", f"{registry}")
        (Path(empty) / f"{SLUG}.json").write_text("{not json")
        check(archived_copy.refusal(["upgrade", SLUG], environ={}, registry_dir=Path(empty)) == "",
              "an entry that cannot be read is its command's own refusal to make")


def test_the_way_back_to_the_window_is_the_hosts(root: Path) -> None:
    from unittest import mock

    from scripts import presentation_window_launch as launch, vm_placement

    check(hasattr(launch, "display_reopen_command"), "the way back to a window is worked out for a VM")
    here = launch.display_reopen_command(SLUG, 0, owner="owner", gui_user="gui")
    with mock.patch.object(vm_placement, "vm_placed", lambda project: project == SLUG):
        there = launch.display_reopen_command(SLUG, 0, owner="owner", gui_user="gui")
    import shlex
    check(shlex.split(here) == launch.display_attach_args_for(SLUG, 0, owner="owner", gui_user="gui"), here)
    check(there == f"sudo -n -u {vm_placement.GUEST_ADMIN} /opt/switchyard/current/scripts/switchyard-project-vm pane "
                   f"{SLUG} attach 0", f"in the project's VM, the host's own way to that slot: {there}")


def main() -> int:
    failed = 0
    for name, case in sorted(globals().items()):
        if not name.startswith("test_") or not callable(case):
            continue
        with tempfile.TemporaryDirectory(prefix="sy1085-") as directory:
            root = Path(directory)
            stage(root)
            try:
                case(root)
                print(f"  {name}: ok")
            except AssertionError as exc:
                failed += 1
                print(f"  {name}: FAILED: {exc}")
            except ImportError as exc:  # a tree without the shared check: every case that asks it directly
                failed += 1
                print(f"  {name}: FAILED: there is no shared check: {exc}")
    print(f"archived_copy_test: {CHECKS} checks ok, {failed} cases failed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
