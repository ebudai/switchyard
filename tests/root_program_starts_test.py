#!/usr/bin/env python3
"""SYRD-1143: root starts no program that a project's account chose, and renders no unit from what a project wrote.

As root in a user, mount, pid and network namespace with real uids, inside a root the namespace's root owns, with the
host's own sudo program (copied, so that root there owns it) and a sudoers file of the suite's:

- a role's Copilot is a planted program: root validates the project's models, and builds the role's command;
- a source cache's own configuration names a planted program: root resolves a deploy ref in it, named by
  `--commit-git-dir` and by `SWITCHYARD_BARE_REPO`, in the project's home and under a directory root owns;
- each value of a project's `plan.json` is given a second line: root builds the unit `add-role` and
  `set-vcs-close-role` install;
- the project declares its workflow only in its own files, or only in root's record;
- a program a grant names is started through sudo with a planted `python3` first on the caller's PATH, on a host whose
  sudo sets no `secure_path`, from the grant and program of this release and from those an earlier one installed;
- each way a release becomes current is run with the installer's rule missing: `install-switchyard --apply` and
  `--activate-release`, and `switchyard install-shared-release`, forward, back and for the release current already.

Every planted program writes down the uid it ran as. The before-run is main's code, where each of them ran as root.
"""

from __future__ import annotations

import live_boundary  # noqa: E402

live_boundary.isolate()  # SYRD-627: no live home, pane store or runtime directory, here or in a child (SYRD-819)

import contextlib
import dataclasses
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))

import root_plan_identity_test as base  # noqa: E402

BEFORE = "90d54c68bac32850a6f2d77711ae2aeebcff7a85"  # main before SYRD-1143
SLUG, OWNER, UID, HOME = base.SLUG, base.OWNER, base.OWNER_UID, base.HOME
PROVISION, CHECKOUT = base.PROVISION, base.CHECKOUT
RAN = Path("/run/ran")
COPY = Path("/run/sudo-copy")
LINE = "ExecStartPre=+/bin/true"
UNIT_FIELDS = ("asset_dir", "frame_dir", "commit_git_dir", "database")
#: Another value of the project's for each thing root renders from, the roles apart. Written out here, so that a field
#: taken out of the code's own list is missed there and not here.
OTHER_VALUES = {
    "owner_user": "boardsvc", "owner_home": "/data/elsewhere", "port": 45999, "database": "elsewhere",
    "source_repo": "/data/elsewhere", "commit_git_dir": "/data/elsewhere.git", "ticket_prefix": "other",
    "board_root": "/data/elsewhere", "asset_dir": "/data/elsewhere", "frame_dir": "/data/elsewhere",
    "board_service_traversal": False,
}
#: `root_checked_plan_identity` refuses these before root's record is asked for the others (SYRD-664).
REFUSED_AT_LOAD = ("owner_user", "owner_home", "board_root")
RULE = Path("/etc/sudoers.d/40-switchyard-secure-path")
#: How the next release's rule differs from the one of the release that installs it (SYRD-1160).
NEXT_RULE = "# Switchyard, the next release: sudo"
PLANTED = {"PLANTED": "x", "GIT_SSH_COMMAND": "/planted", "GIT_DIR": "/planted", "PYTHONPATH": "/planted",
           "SWITCHYARD_PUBLISH_PROC_ROOT": "/planted", "SUDO_ASKPASS": "/planted", "HOME": "/planted"}
#: Runs a program as sudo would, then says which environment it ended with.
ENVIRONMENT_AFTER = """
import json, os, runpy, sys
program = sys.argv.pop(1)
sys.argv[0] = program
sys.path.insert(0, os.path.dirname(program))
sys.stdout = sys.stderr
try:
    runpy.run_path(program, run_name="__main__")
except SystemExit:
    pass
print(json.dumps(dict(os.environ)), file=sys.__stdout__)
"""
#: `switchyard install-shared-release`, saying whether the rule was there each time `current` was moved.
ACTIVATE = """
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from scripts import team_launcher
from scripts.ticket_board import shared_release_activation as activation
moved, swap = [], activation._swap_pointer
def watched(install_root, target):
    moved.append(Path(sys.argv[2]).is_file())
    swap(install_root, target)
activation._swap_pointer = watched
team_launcher.install_host_privileged_boundary = lambda *_args, **_kwargs: []
team_launcher.host_diagnostics_findings = lambda *_args, **_kwargs: []
team_launcher.host_diagnostics_report = lambda *_args, **_kwargs: []
code = team_launcher.switchyard_main(["install-shared-release", *sys.argv[3:]])
print(json.dumps([code, moved]))
"""
HELPERS = Path("/usr/local/lib/switchyard") / SLUG
CHECKS = 0


def check(condition: object, detail: str) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"{detail}\nFAILED CHECK: {re.split(r': ', detail, maxsplit=1)[0]}")
    CHECKS += 1


def sh(*argv: str) -> None:
    subprocess.run(list(argv), check=True, capture_output=True)


def planted(path: Path, then: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\nid -u >>{RAN}/uids\n{then}\n")
    path.chmod(0o755)
    return path


def ran_as() -> list[str]:
    found = RAN / "uids"
    uids = sorted(set(found.read_text().split())) if found.exists() else []
    found.unlink(missing_ok=True)
    return uids


def owned(*paths: Path) -> None:
    for path in paths:
        sh("chown", "-R", f"{UID}:{UID}", str(path))


def real_sudo(work: Path) -> None:
    """A copy of the host's sudo that this namespace's root owns, with the suite's own sudoers and PAM files.

    It lies outside the system directories, where the test boundary lets a stand-in sudo run; the host's own is
    refused here as everywhere. Its root is this namespace's, inside a root that holds nothing of the host's.
    """
    copy = COPY
    shutil.copytree("/usr/lib/sudo", copy / "lib")
    shutil.copy2("/usr/bin/sudo", copy / "sudo")
    sh("chown", "-R", "0:0", str(copy))
    (copy / "sudo").chmod(0o4755)
    sh("mount", "--bind", str(copy / "lib"), "/usr/lib/sudo")
    Path("/etc/pam.d").mkdir(exist_ok=True)
    Path("/etc/pam.d/sudo").write_text("".join(f"{kind} sufficient pam_permit.so\n" for kind in (
        "auth", "account", "session")))
    Path("/etc/sudo.conf").write_text("")
    sudoers()


def sudoers(*lines: str) -> None:
    path = Path("/etc/sudoers")
    path.unlink(missing_ok=True)
    path.write_text("\n".join(("root ALL=(ALL:ALL) ALL", *lines)) + "\n")
    path.chmod(0o440)


def inner(tree: Path, work: Path) -> dict:
    base.sh("ip", "link", "set", "lo", "up")
    base.enter_root_owned_root(work)
    release = Path("/opt/switchyard/releases") / ("a" * 40)
    source = Path("/stage") / tree.relative_to(work)
    for part in ("scripts", "config", "examples", "skills", "docs"):
        if (source / part).exists():
            shutil.copytree(source / part, release / part, symlinks=True)
    if (source / "switchyard").exists():  # not in the tree of main before this, which puts no release in place here
        shutil.copy2(source / "switchyard", release / "switchyard")
    sh("chmod", "-R", "a+rX", "/opt/switchyard")
    (release / ".switchyard-release.json").write_text(json.dumps({"commit": "a" * 40}))
    RAN.mkdir()
    RAN.chmod(0o1777)
    for directory in ("/etc/switchyard/projects", "/etc/systemd/system", "/etc/sudoers.d"):
        Path(directory).mkdir(parents=True, exist_ok=True)
    Path("/etc/passwd").write_text("root:x:0:0::/root:/bin/sh\nboardsvc:x:1500:1500::/nonexistent:/bin/false\n"
                                   f"{OWNER}:x:{UID}:{UID}::{HOME}:/bin/sh\n")
    Path("/etc/group").write_text(f"root:x:0:\nboardsvc:x:1500:\n{OWNER}:x:{UID}:\n")
    PROVISION.mkdir(parents=True)
    real_sudo(work)
    owned(HOME)

    sys.path.insert(0, str(release))
    from scripts import copilot_runtime, project_role_add, project_vcs_close_role, role_command
    from scripts import team_launcher as launcher
    from scripts.ticket_board import project_provision

    os.environ["PATH"] = f"{COPY}:/usr/bin:/bin"
    if hasattr(copilot_runtime, "SUDO"):
        copilot_runtime.SUDO = str(COPY / "sudo")
    out: dict = {}

    # 1. A Copilot role's program.
    copilot = planted(HOME / "bin" / "copilot", "echo '      --model <model>  the model'")
    owned(HOME / "bin")
    wanted = {"role": "main", "cli": [str(copilot)], "model": "m", "model_arg": "--model", "workdir": str(HOME)}
    for name, field in launcher.RoleConfig.__dataclass_fields__.items():
        if name not in wanted and field.default is dataclasses.MISSING and field.default_factory is dataclasses.MISSING:
            wanted[name] = {} if "dict" in str(field.type) else () if "tuple" in str(field.type) else "main"
    role = launcher.RoleConfig(**wanted)
    asked: list[list[str]] = []

    def runner(argv, **kwargs):
        asked.append([str(word) for word in argv])
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="stand-in")

    launcher.validate_role_models([role], owner_user=OWNER, owner_home=HOME, runner=runner, print_func=lambda *_: None)
    out["copilot/validate"] = ran_as()

    def forget() -> None:  # each question is asked anew: what a copilot takes is kept for the process's life
        for kept in ("_CACHE", "_OWNER_CACHE"):
            getattr(copilot_runtime, kept, {}).clear()

    forget()
    out["copilot/validate-model"] = any("--model" in argv for argv in asked)
    said = launcher.cli_command_for_role(role, session_dir=HOME / "sessions", bin_user=OWNER)
    out["copilot/command"] = ran_as()
    out["copilot/command-model"] = "--model" in said
    forget()
    role_command.model_args_for_role(role)
    out["copilot/no-owner"] = ran_as()

    # 2. A source cache whose configuration names a program.
    commit = "1" * 40

    def cache(path: Path, account: bool) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        sh("git", "init", "-q", "--bare", str(path))
        program = planted(path / "up")
        (HOME / "none.git").mkdir(exist_ok=True)
        config = path / "config"
        config.write_text(config.read_text().replace("repositoryformatversion = 0", "repositoryformatversion = 1")
                          + f'[remote "origin"]\n\turl = {HOME}/none.git\n\tpromisor = true\n\tuploadpack = {program}\n'
                            '[extensions]\n\tpartialClone = origin\n')
        ref = path / "refs/remotes/origin/main"
        ref.parent.mkdir(parents=True)
        ref.write_text(commit + "\n")
        if account:
            owned(path)
        return path

    def good_cache(path: Path) -> tuple[Path, str]:
        work_tree = Path("/run/good")
        shutil.rmtree(work_tree, ignore_errors=True)
        sh("git", "init", "-q", str(work_tree))
        sh("git", "-C", str(work_tree), "-c", "user.name=x", "-c", "user.email=x@x", "commit", "-q", "--allow-empty",
           "-m", "x")
        path.parent.mkdir(parents=True, exist_ok=True)
        sh("git", "clone", "-q", "--bare", str(work_tree), str(path))
        head = subprocess.run(["git", "-C", str(work_tree), "rev-parse", "HEAD"], capture_output=True, text=True,
                              check=True).stdout.strip()
        return path, head

    config = SimpleNamespace(project=SLUG, run_as_user=OWNER, pane_launcher=Path(
        HOME / f"{SLUG}-ticketboard-live" / "current" / "scripts" / "team-launcher"), board_url="http://127.0.0.1:9")

    def status_target(**kwargs) -> str:
        try:
            status = launcher.tenant_release_status(config, source_repo=release, deploy_ref="origin/main", **kwargs)
            return str(getattr(status, "target_sha", "") or "") or "unresolved"
        except (SystemExit, Exception) as exc:  # noqa: BLE001
            return f"{type(exc).__name__}: {exc}"[:300]

    own, shared = cache(HOME / "cache.git", True), cache(Path("/data/git/shared.git"), True)
    mixed = cache(Path("/data/git/mixed.git"), False)  # root's directory, with a configuration the project owns
    owned(mixed / "config", mixed / "up")
    for name, path in (("own", own), ("shared", shared), ("mixed", mixed)):
        out[f"cache/{name}/option"] = [status_target(commit_git_dir=str(path)), ran_as()]
        os.environ["SWITCHYARD_BARE_REPO"] = str(path)
        out[f"cache/{name}/variable"] = [status_target(), ran_as()]
        del os.environ["SWITCHYARD_BARE_REPO"]
    for name, account in (("roots", False), ("owners", True)):
        path, head = good_cache(Path(f"/data/git/good-{name}.git"))
        if account:
            owned(path)
        out[f"cache/good/{name}"] = launcher._resolve_deploy_ref_from_bare_repo(path, "HEAD") == (head, "")

    # 3. The unit root installs, from what the project wrote.
    recorded = project_provision.build_plan(project=SLUG, project_name=base.NAME, owner_user=OWNER, owner_home=HOME,
                                            source_repo=release, project_repository=CHECKOUT)
    installed = launcher.install_privileged_artifacts(recorded, launcher.render_privileged_artifacts(recorded))
    record = (installed / "plan.json").read_bytes()
    config_path = launcher.write_new_project_launcher_artifacts(recorded, PROVISION, repository=CHECKOUT,
                                                                project_name=base.NAME, print_func=lambda *_, **__: None)
    owned(HOME)
    project = launcher.load_project_config(SLUG, config_path)
    tenant_plan = PROVISION / "plan.json"
    board = {"answer": (0, None, "")}
    launcher.read_board_workflow_state = lambda _config: board["answer"]
    commands = {
        "add-role": lambda: project_role_add._project_plan_for_added_role(
            project, config_path=config_path, role_name="qa"),
        "set-vcs-close-role": lambda: project_vcs_close_role._project_plan_for_vcs_close_role(
            project, config_path=config_path, role_name="main"),
    }

    def rendered(command: str, **fields: object) -> str:
        document = {**json.loads(record), **fields}
        tenant_plan.write_text(json.dumps(document, default=str))
        try:
            return launcher.render_board_unit(commands[command]())
        except SystemExit as stop:
            return f"refused: {stop}"

    plain = json.loads(record)
    for command in commands:
        out[f"unit/{command}/plain"] = rendered(command)
        for field in UNIT_FIELDS:
            out[f"unit/{command}/{field}/line"] = rendered(command, **{field: f"{plain[field]}\n{LINE}"})
        for field, other in OTHER_VALUES.items():
            out[f"unit/{command}/{field}/other"] = rendered(command, **{field: other})
        # A workflow only the project's files declare, only root's records do, and only the board runs.
        out[f"workflow/{command}/files"] = rendered(command, workflow={"stages": []})
        workflow_record = installed / project_provision.WORKFLOW_RECORD_NAME
        kept_record = workflow_record.read_bytes() if workflow_record.exists() else None
        declared = json.loads((release / "examples/workflows/inspection.json").read_text().replace("cerulean", SLUG))
        workflow_record.write_text(json.dumps({"project": SLUG, "document": declared,
                                               "digest": project_provision.workflow_document_digest(declared)}))
        out[f"workflow/{command}/workflow-record"] = rendered(command)
        workflow_record.write_text("{}")
        out[f"workflow/{command}/workflow-record-broken"] = rendered(command)
        if kept_record is None:
            workflow_record.unlink()
        else:
            workflow_record.write_bytes(kept_record)
        for name, root_fields, answer in (
            ("record", {"workflow_seed": "declared-unverified"}, (0, None, "")),
            ("board", {}, (3, {"stages": []}, "")),
            ("board-silent", {}, (0, None, "the board's workflow could not be read")),
        ):
            (installed / "plan.json").write_text(json.dumps({**plain, **root_fields}))
            board["answer"] = answer
            out[f"workflow/{command}/{name}"] = rendered(command)
        (installed / "plan.json").write_text(json.dumps({**plain, "asset_dir": f"/x\n{LINE}"}))
        board["answer"] = (0, None, "")
        out[f"record/{command}/line"] = rendered(command)
        (installed / "plan.json").rename(installed / "away.json")
        out[f"record/{command}/none"] = rendered(command)
        (installed / "away.json").unlink()
        (installed / "plan.json").write_bytes(record)

    # What root's record gives, field by field, whatever another check would have refused before.
    if (release / "scripts" / "root_plan_values.py").exists():
        from scripts import root_plan_values

        given = root_plan_values.root_plan_data(SLUG, {**plain, **OTHER_VALUES}, "add-role")
        out["fields"] = {name: [str(given[name]), str(plain[name])] for name in OTHER_VALUES}

    # A tab ends no line, and older releases let one into a project's name: such a project is not locked out.
    if (release / "scripts" / "ticket_board" / "plan_text.py").exists():
        from scripts.ticket_board import plan_text

        out["plan/characters"] = {repr(char): plan_text.control_character_fields({"project_name": f"a{char}b"})
                                  for char in "\t \n\r\v\f\0\x1c\x7f\x85\u2028\u2029"}

    # 4. A granted program, started by its caller through sudo with no secure_path.
    caller = HOME / "path"
    planted(caller / "python3")
    owned(caller)
    HELPERS.parent.parent.mkdir(parents=True, exist_ok=True)
    sh("mount", "-t", "tmpfs", "-o", "mode=0755", "tmpfs", str(HELPERS.parent.parent))
    HELPERS.mkdir(parents=True)
    granted = {
        "switchyard-tenant-control": project_provision.tenant_control_sudoers_document(SLUG, OWNER),
        "switchyard-display-attach": project_provision.tenant_control_sudoers_document(SLUG, OWNER),
        "switchyard-publish-ref": project_provision.publish_sudoers_document(SLUG, OWNER),
        "switchyard-integrate-main": project_provision.publish_sudoers_document(SLUG, OWNER),
    }
    support = ("switchyard_publication_authority.py", "tenant_control_helper.py")

    def through_sudo(name: str, *rules: str) -> list:
        sudoers(*rules)
        done = subprocess.run(
            ["setpriv", f"--reuid={UID}", f"--regid={UID}", "--clear-groups", str(COPY / "sudo"), "-n",
             str(HELPERS / name), "--help"], env={"PATH": f"{caller}:/usr/bin:/bin"}, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, cwd=str(caller))
        return [ran_as(), (done.stdout + done.stderr)[-400:]]

    old_line = "#!/usr/bin/env python3\n"
    for name in (*granted, *support):
        shutil.copy2(release / "scripts" / name, HELPERS / name)
    for name, document in granted.items():
        nopasswd = "\n".join(line for line in document.splitlines() if "NOPASSWD" in line)
        body = (HELPERS / name).read_text()
        out[f"sudo/{name}/new"] = through_sudo(name, document)
        out[f"sudo/{name}/program-alone"] = through_sudo(name, nopasswd)
        # What an earlier release installed: its interpreter looked up on PATH, its grant with no PATH of its own.
        (HELPERS / name).write_text(old_line + body.split("\n", 1)[1])
        out[f"sudo/{name}/installed"] = through_sudo(name, nopasswd)
        out[f"sudo/{name}/installed-grant"] = through_sudo(name, document)
        rule = release / "scripts" / "ticket_board" / "sudo_secure_path.py"
        if rule.exists():
            sh("/usr/bin/python3", "-I", str(rule), "install")
            out[f"sudo/{name}/installed-rule"] = through_sudo(name, nopasswd, "@includedir /etc/sudoers.d")
        (HELPERS / name).write_text(body)
    for name in ("switchyard-publish-ref", "switchyard-integrate-main"):
        done = subprocess.run(
            ["/usr/bin/python3", "-I", "-B", "-c", ENVIRONMENT_AFTER, str(HELPERS / name), "--help"],
            env={**PLANTED, "PATH": f"{caller}:/usr/bin:/bin", "SUDO_UID": str(UID), "TERM": "xterm", "LANG": "C.UTF-8"},
            capture_output=True, text=True, stdin=subprocess.DEVNULL, cwd="/")
        out[f"environment/{name}"] = json.loads(done.stdout) if done.returncode == 0 else done.stderr[-800:]

    # Each way a release becomes current, with the rule missing.
    if (release / "scripts" / "ticket_board" / "sudo_secure_path.py").exists():
        put_in_place(release, out)
    # The installer's rule: installed once, refused by visudo never, and what a host without secure_path is told.
    rule = release / "scripts" / "ticket_board" / "sudo_secure_path.py"
    if rule.exists():
        installed_rule = Path("/etc/sudoers.d/40-switchyard-secure-path")
        out["rule/mode"] = f"{installed_rule.stat().st_mode & 0o7777:04o}"
        for name, lines in (("unset", ()), ("set", ('Defaults secure_path="/usr/bin"',))):
            sudoers(*lines)
            from scripts import project_status
            from scripts.ticket_board import sudo_secure_path

            sudo_secure_path.SUDO, said = str(COPY / "sudo"), io.StringIO()
            if name == "unset":
                installed_rule.rename("/run/rule")
                out["status/no-rule"] = project_status._sudo_warnings()
                Path("/run/rule").rename(installed_rule)
            with contextlib.redirect_stderr(said):
                code = sudo_secure_path.main(["check"])
            out[f"rule/{name}"] = [code, said.getvalue()]
            out[f"status/{name}"] = project_status._sudo_warnings()
        before = installed_rule.read_bytes()
        installed_rule.chmod(0o640)
        planted(Path("/run/bad/visudo"), "echo refused; exit 1")
        sudo_secure_path.SECURE_PATH, kept = f"/run/bad:{sudo_secure_path.SECURE_PATH}", sudo_secure_path.SECURE_PATH
        out["rule/refused"] = [sudo_secure_path.install(Path("/etc/sudoers.d")), installed_rule.read_bytes() == before,
                               sorted(path.name for path in Path("/etc/sudoers.d").iterdir())]
        sudo_secure_path.SECURE_PATH = kept
        ran_as()
    return out


def put_in_place(release: Path, out: dict) -> None:
    """Every way a release becomes current, each begun with no rule: what was there when `current` moved, and after."""
    # `ln` first on root's own PATH here: it says whether the rule was there, and is then the real one.
    ln = Path("/run/watch/ln")
    planted(ln, f"[ -f {RULE} ] && echo yes >>/run/watch/said || echo no >>/run/watch/said\nexec /usr/bin/ln \"$@\"")
    env = {"PATH": f"{ln.parent}:/usr/bin:/bin", "HOME": "/root", "LANG": "C.UTF-8",
           "SWITCHYARD_INSTALL_PATH": "/data/bin/switchyard"}
    Path("/root").mkdir(exist_ok=True)
    installer = release / "scripts" / "install-switchyard"

    def installed(name: str, *arguments: str, **more: str) -> None:
        RULE.unlink(missing_ok=True)
        done = subprocess.run([str(installer), *arguments], env={**env, **more}, cwd="/", stdin=subprocess.DEVNULL,
                              capture_output=True, text=True)
        said = Path("/run/watch/said")
        out[f"place/{name}"] = [done.returncode, said.read_text().split() if said.exists() else [], RULE.is_file(),
                                (done.stdout + done.stderr)[-600:]]
        said.unlink(missing_ok=True)

    installed("activate", "--activate-release", release.name)
    source = Path("/data/source")
    shutil.copytree(release, source, symlinks=True)
    for words in (("init", "-q"), ("add", "-A"), ("-c", "user.name=x", "-c", "user.email=x@x", "commit", "-qm", "x")):
        sh("git", "-C", str(source), *words)
    installed("apply", "--apply", SWITCHYARD_SOURCE_REPO=str(source))

    second = release.with_name("b" * 40)
    shutil.copytree(release, second, symlinks=True)
    (second / ".switchyard-release.json").write_text(json.dumps({"commit": second.name}))
    carried = second / "scripts" / "ticket_board" / "sudo_secure_path.py"
    text = carried.read_text()
    assert text.count("# Switchyard: sudo") == 1, "the rule's first line, which this release changes"
    carried.write_text(text.replace("# Switchyard: sudo", NEXT_RULE))
    old = release.with_name("c" * 40)  # from before SYRD-1143: it carries no rule
    shutil.copytree(release, old, symlinks=True)
    (old / ".switchyard-release.json").write_text(json.dumps({"commit": old.name}))
    (old / "scripts" / "ticket_board" / "sudo_secure_path.py").unlink()

    def activated(name: str, *arguments: str) -> None:
        RULE.unlink(missing_ok=True)
        done = subprocess.run(["/usr/bin/python3", "-I", "-B", "-c", ACTIVATE, str(release), str(RULE), *arguments],
                              env=env, cwd="/", stdin=subprocess.DEVNULL, capture_output=True, text=True)
        said = done.stdout + done.stderr
        try:
            code, moved = json.loads(done.stdout.strip().splitlines()[-1])
        except (IndexError, ValueError):
            code, moved = done.returncode, []
        out[f"place/{name}"] = [code, moved, RULE.is_file(), said[-900:], Path("/opt/switchyard/current").resolve().name]
        out[f"rule-written/{name}"] = RULE.read_text() if RULE.is_file() else ""

    activated("shared", "--commit", second.name)
    activated("shared-again", "--commit", second.name)
    activated("shared-old", "--commit", old.name)
    activated("shared-rollback", "--rollback")
    away = RULE.parent.rename("/run/no-sudoers.d")
    activated("shared-refused", "--commit", release.name)
    away.rename(RULE.parent)
    sh("/usr/bin/python3", "-I", str(release / "scripts" / "ticket_board" / "sudo_secure_path.py"), "install")


def run(tree: Path) -> dict:
    with tempfile.TemporaryDirectory(prefix="syrd1143.") as tmp:
        stage = Path(tmp)
        stage.chmod(0o755)
        code = stage / "tree"
        for part in ("scripts", "config", "examples", "skills", "docs"):
            if (tree / part).exists():
                shutil.copytree(tree / part, code / part, symlinks=True, ignore=shutil.ignore_patterns("__pycache__"))
        if (tree / "switchyard").exists():
            shutil.copy2(tree / "switchyard", code / "switchyard")
        subprocess.run(["chmod", "-R", "a+rX", str(stage)], check=True)
        env = {key: value for key, value in os.environ.items()
               if not key.startswith(("TICKET_BOARD_", "DIRECTORCTL", "TMUX", "SWITCHYARD_"))}
        child = subprocess.run(
            ["unshare", "--map-auto", "--map-root-user", "--mount", "--propagation", "private", "--pid", "--fork",
             "--mount-proc", "--net", sys.executable, str(Path(__file__).resolve()), "--inner", str(code), tmp],
            capture_output=True, text=True, env={**env, "PYTHONDONTWRITEBYTECODE": "1"}, stdin=subprocess.DEVNULL)
        assert child.returncode == 0, child.stdout[-2000:] + child.stderr[-4000:]
        return json.loads(child.stdout.strip().splitlines()[-1])


GRANTED = ("switchyard-tenant-control", "switchyard-display-attach", "switchyard-publish-ref",
           "switchyard-integrate-main")


def before(out: dict) -> None:
    for key in ("copilot/validate", "copilot/command", "copilot/no-owner"):
        check("0" in out[key], f"before, {key}: the role's program runs as root: {out[key]}")
    for name in ("own", "shared", "mixed"):
        for way in ("option", "variable"):
            check("0" in out[f"cache/{name}/{way}"][1],
                  f"before, cache {name} by {way}: the program its configuration names runs as root: "
                  f"{out[f'cache/{name}/{way}']}")
    for command in ("add-role", "set-vcs-close-role"):
        for field in UNIT_FIELDS:
            check(any(line.startswith(LINE) for line in out[f"unit/{command}/{field}/line"].splitlines()),
                  f"before, {command}, {field}: the project's second line is a line of the unit root installs")
        check(not out[f"workflow/{command}/record"].startswith("refused"),
              f"before, {command}: a workflow only root's record names goes unseen")
    for name in GRANTED:
        check(out[f"sudo/{name}/new"][0] == ["0"],
              f"before, {name}: the caller's own python3 runs as root: {out[f'sudo/{name}/new']}")


def after(out: dict) -> None:
    owner = [str(UID)]
    for key in ("copilot/validate", "copilot/command"):
        check(out[key] == owner, f"{key}: the role's program runs as the project's account alone: {out[key]}")
        check(out[f"{key}-model"], f"{key}: and what it says it takes is still used")
    check(out["copilot/no-owner"] == [], f"with no account to ask as, root runs nothing: {out['copilot/no-owner']}")
    for name in ("own", "shared"):
        for way in ("option", "variable"):
            answer, uids = out[f"cache/{name}/{way}"]
            check("0" not in uids, f"cache {name} by {way}: nothing its configuration names runs as root: {uids} {answer}")
    for way in ("option", "variable"):
        answer, uids = out[f"cache/mixed/{way}"]
        check(uids == [], f"cache mixed by {way}: root's directory with the project's configuration is not read: {answer}")
    for name in ("roots", "owners"):
        check(out[f"cache/good/{name}"], f"a sound cache, {name}: still resolves for root")
    for command in ("add-role", "set-vcs-close-role"):
        plain = out[f"unit/{command}/plain"]
        check(plain.startswith("[Unit]") or "ExecStart=" in plain, f"{command}: the project's own plan renders: {plain[:300]}")
        for field in UNIT_FIELDS:
            said = out[f"unit/{command}/{field}/line"]
            check(said.startswith("refused: ") and field in said and "control character" in said,
                  f"{command}, {field}: a second line is refused: {said[:300]}")
        for field in OTHER_VALUES:
            said = out[f"unit/{command}/{field}/other"]
            check(said.startswith("refused: ") and field in said if field in REFUSED_AT_LOAD else said == plain,
                  f"{command}, {field}: another value of the project's changes nothing root installs: {said[:300]}")
        check(out[f"workflow/{command}/workflow-record-broken"].startswith("refused: "),
              f"{command}, a workflow record that cannot be used: refused: "
              f"{out[f'workflow/{command}/workflow-record-broken'][:200]}")
        for name in ("files", "record", "workflow-record", "board"):
            check("runs a declared workflow" in out[f"workflow/{command}/{name}"],
                  f"{command}, a workflow known from the {name}: refused: {out[f'workflow/{command}/{name}'][:200]}")
        check("Start the board" in out[f"workflow/{command}/board-silent"],
              f"{command}, a board that does not answer: {out[f'workflow/{command}/board-silent'][:200]}")
        check(out[f"record/{command}/line"].startswith("refused: ") and "control character" in out[f"record/{command}/line"],
              f"{command}, root's own record with a second line: refused: {out[f'record/{command}/line'][:200]}")
        check(f"sudo switchyard upgrade {SLUG}" in out[f"record/{command}/none"],
              f"{command}, no record of root's: refused, naming what makes one: {out[f'record/{command}/none'][:300]}")
    for name, (given, recorded) in out["fields"].items():
        check(given == recorded, f"root's own record gives {name}: {given} {recorded}")
    for name in ("switchyard-publish-ref", "switchyard-integrate-main"):
        check(out[f"environment/{name}"] == {"SUDO_UID": str(UID), "TERM": "xterm", "LANG": "C.UTF-8", "HOME": "/root",
                                             "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"},
              f"{name}: nothing else of its caller's environment is left: {out[f'environment/{name}']}")
    for name in ("activate", "apply"):
        code, before_link, there, said = out[f"place/{name}"]
        check(code == 0 and before_link == ["yes"] and there,
              f"install-switchyard, {name}: the rule is written before the release is current: {out[f'place/{name}']}")
    for name, moved, current in (("shared", [True], "b"), ("shared-again", [], "b"), ("shared-old", [True], "c"),
                                 ("shared-rollback", [True], "b")):
        answer = out[f"place/{name}"]
        check(answer[:3] == [0, moved, True] and answer[4] == current * 40,
              f"install-shared-release, {name}: the rule is written before the release is current: {answer}")
    # The release that runs the command is "a" throughout; "b" carries another rule, and "c" none.
    for name, theirs in (("shared", True), ("shared-again", True), ("shared-old", False), ("shared-rollback", True)):
        written = out[f"rule-written/{name}"]
        check(written.startswith(NEXT_RULE) is theirs and "secure_path=" in written,
              f"install-shared-release, {name}: the rule written is the one the release carries, "
              f"or this one's where it carries none: {written}")
    answer = out["place/shared-refused"]
    check(answer[:3] == [0, [False], False] and "was not installed" in answer[3] and answer[4] == "a" * 40,
          f"install-shared-release, a rule that cannot be written: a warning, and the release goes in: {answer}")
    for char, fields in out["plan/characters"].items():
        check(fields == ([] if char in (repr("\t"), repr(" ")) else ["project_name"]),
              f"a plan value with {char}: {'taken' if char in (repr(chr(9)), repr(' ')) else 'refused'}: {fields}")
    for name in GRANTED:
        for how in ("new", "program-alone", "installed-grant", "installed-rule"):
            uids, said = out[f"sudo/{name}/{how}"]
            check(uids == [] and "command not found" not in said and "a password is required" not in said,
                  f"{name}, {how}: the caller's python3 is not run: {uids} {said}")
        check(out[f"sudo/{name}/installed"][0] == ["0"],
              f"{name}, as an earlier release installed it: still run, so the two above are what stops it: "
              f"{out[f'sudo/{name}/installed']}")
    check(out["rule/mode"] == "0440", f"the installer's rule is 0440: {out['rule/mode']}")
    code, said = out["rule/unset"]
    check(code == 0 and "sets no secure_path" in said and "Defaults secure_path=" in said,
          f"a host with no secure_path is told, with the line that sets it: {code} {said}")
    check(out["rule/set"] == [0, ""], f"a host with one is told nothing: {out['rule/set']}")
    check(len(out["status/unset"]) == 1 and "sets no secure_path" in out["status/unset"][0] and out["status/set"] == [],
          f"and `switchyard status` says the same: {out['status/unset']} {out['status/set']}")
    check("do not depend on it" in out["status/unset"][0] and "is missing" not in out["status/unset"][0]
          and "is missing" in out["status/no-rule"][0] and "sudo_secure_path.py install`" in out["status/no-rule"][0],
          f"where the rule is missing too, the command that writes it: {out['status/no-rule']}")
    why, unchanged, names = out["rule/refused"]
    check(why.startswith("visudo refuses it") and unchanged and names == ["40-switchyard-secure-path"],
          f"a rule visudo refuses is not installed and leaves nothing behind: {out['rule/refused']}")


def main() -> int:
    if len(sys.argv) == 4 and sys.argv[1] == "--inner":
        print(json.dumps(inner(Path(sys.argv[2]), Path(sys.argv[3])), default=str))
        return 0
    if len(sys.argv) == 2 and sys.argv[1] == "--dump":
        print(json.dumps(run(ROOT), indent=1))
        return 0
    if os.environ.get("SYRD1143_SKIP_BEFORE") != "1":
        with tempfile.TemporaryDirectory(prefix="syrd1143-before.") as tmp:
            os.chmod(tmp, 0o755)
            before(run(base.tree_at(BEFORE, Path(tmp) / "before")))
    after(run(ROOT))
    print(f"root_program_starts_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
