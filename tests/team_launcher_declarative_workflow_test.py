#!/usr/bin/env python3
"""Portable role projection and exported-release provisioning without live tenants."""

import copy
import importlib.machinery
import importlib.util
import json
import os
import pwd
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import live_boundary  # noqa: E402

live_boundary.isolate()  # SYRD-627: no live home, pane store or runtime directory, here or in a child

from root_tree_stand_in import root_alone, roots_own
from scripts.ticket_board.workflow_config import validate
from scripts.workflow_launcher import (
    board_unit_role_account_gap,
    project_roles,
    projection_files,
    prepare_role,
    assign_projection_owner,
)
from scripts import workflow_launcher
from scripts.workflow_manage import apply_files, assert_projection_writable
from scripts import team_launcher as launcher


def rejects(fn):
    try:
        fn()
    except ValueError:
        return
    raise AssertionError("expected invalid configuration rejection")


def provisioning_ownership(owner):
    """Run real file generation/chown in an isolated user namespace."""
    sys.path.insert(0, str(ROOT / "tests"))
    from team_launcher_test_helpers import FakeRunner

    identity = pwd.getpwnam(owner)
    assert os.geteuid() == 0 and identity.pw_uid != 0
    with tempfile.TemporaryDirectory(prefix="workflow-owner-") as tmp:
        root = Path(tmp)
        root.chmod(0o755)
        repository = root / "repository"
        repository.mkdir()
        for configured in (False, True):
            output = root / str(configured) / "provision"
            output.mkdir(parents=True)
            artifact = output.parent / "cerulean.project.json"
            artifact.write_text("{}")
            receipt = output / "desktop-receipt.json"
            receipt.write_text("protected receipt")
            unrelated = output / "unrelated" / "keep"
            unrelated.parent.mkdir()
            unrelated.write_text("unrelated")
            policy = root / "workflow.json"
            policy.write_text((ROOT / "examples/workflows/inspection.json").read_text())
            host = FakeRunner()
            assigned = []

            def runner(args, **kwargs):
                if args[0] == "chown":
                    assert len(args) == 3 and args[1] == f"{owner}:{owner}"
                    path = Path(args[-1])
                    assert path.is_relative_to(root)
                    assigned.append(path)
                    return subprocess.run(args, **kwargs)
                # Provisioning/services/auth commands remain simulated. Only
                # scoped chown executes, against disposable namespace files.
                return host(args, **kwargs)

            # The checkout stands in for root's installed release (SYRD-630),
            # and output stands in for a root-alone output dir (SYRD-759).
            os.environ[launcher.PRIVILEGED_PROVISION_ROOT_ENV] = str(root / "etc-provision")
            __import__("owner_home_sandbox").hold_owner_root(owner, root, ids=(identity.pw_uid, identity.pw_gid))
            with roots_own(ROOT), root_alone(output):
                provisioned = launcher.new_project_command(
                    "cerulean",
                    owner_user=owner,
                    owner_home=root / "owner-home",
                    repository=repository,
                    source_repo=ROOT,
                    output_dir=output,
                    workflow_config=policy if configured else None,
                    execute=True,
                    runner=runner,
                    port_in_use=lambda port: False,
                    socket_exists=lambda path: False,
                    print_func=lambda text: None,
                )
            assert provisioned == 0
            config = output / "cerulean.json"
            raw = json.loads(config.read_text())
            layout = Path(raw["layout"])
            if not layout.is_absolute():
                layout = output / layout
            expected = {output, config, layout, output / "plan.json", artifact}
            if (output / "workflow.json").exists():
                expected.add(output / "workflow.json")
            # SYRD-667 / SYRD-607: new_project_command assigns launcher controls
            # (cerulean.json, layout) by descriptor (os.fchown); plan.json and
            # workflow.json are published as root-owned records in provision/
            # until operator-commands.sh (simulated by FakeRunner here) hands
            # the provision directory to the tenant.
            launcher_controls = {config, layout}
            assert all(p.stat().st_uid == identity.pw_uid for p in launcher_controls), [
                (str(p), p.stat().st_uid, identity.pw_uid) for p in launcher_controls
            ]
            assert all(p.stat().st_gid == identity.pw_gid for p in launcher_controls)
            assert receipt.stat().st_uid == unrelated.stat().st_uid == 0
            assert unrelated.parent.stat().st_uid == 0
            assert receipt.read_text() == "protected receipt"
            # Simulate operator-commands.sh handing the project's .switchyard
            # and provision directory + records to the tenant before the tenant
            # runs workflow projection below.
            for p in expected - launcher_controls:
                os.chown(p, identity.pw_uid, identity.pw_gid)
            os.chown(output.parent, identity.pw_uid, identity.pw_gid)
            unit = output / json.loads((output / "plan.json").read_text())["board_unit"]
            assert unit.is_file() and unit.stat().st_uid == 0, unit
            child = os.fork()
            if child == 0:
                try:
                    os.setgid(identity.pw_gid)
                    os.setuid(identity.pw_uid)
                    replacement = output / "plan.tmp"
                    replacement.write_bytes((output / "plan.json").read_bytes())
                    replacement.replace(output / "plan.json")
                    (output / "workflow.json").write_text(policy.read_text())
                    # The tenant, not root, runs workflow projection. The unit
                    # is unchanged because roles are PostgreSQL/process data.
                    document = json.loads(policy.read_text())
                    assert not os.access(unit, os.W_OK), unit
                    files = projection_files(config, document)
                    assert unit not in files, sorted(f.name for f in files)
                    assert_projection_writable(files)
                    apply_files(files)
                    written = json.loads((output / "plan.json").read_text())
                    assert written["role_accounts"] == []
                    assert (
                        json.loads(config.read_text())["roles"]
                        == project_roles(json.loads(config.read_text()), document)["roles"]
                    )
                    assert board_unit_role_account_gap(written, output) == []
                except BaseException:
                    import traceback

                    traceback.print_exc()
                    os._exit(1)
                os._exit(0)
            assert os.waitpid(child, 0)[1] == 0


def main():
    owner = pwd.getpwuid(os.geteuid()).pw_name
    command = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--ownership-child",
        owner,
    ]
    if os.geteuid() != 0:
        command = ["unshare", "--user", "--map-auto", "--map-root-user", *command]
    else:
        command[-1] = "www-data"
    subprocess.run(command, check=True)
    with tempfile.TemporaryDirectory(prefix="workflow-export-") as tmp:
        root = Path(tmp)
        release = root / "release"
        shutil.copytree(ROOT / "scripts", release / "scripts")
        cfg = json.loads((ROOT / "examples/workflows/inspection.json").read_text())
        onboarding = root / "INSPECTOR_ONBOARDING.md"
        onboarding.write_text(
            "Inspect the actual served release. File reproducible findings. Do not implement fixes.\n"
        )
        next(r for r in cfg["roles"] if r["name"] == "inspector")["onboarding"] = str(
            onboarding
        )
        for enabled in [True, False]:
            document = copy.deepcopy(cfg)
            if not enabled:
                # Disable inspection by data: retire its role and remove its empty stage.
                inspector = next(
                    r for r in document["roles"] if r["name"] == "inspector"
                )
                inspector.update(active=False, slot=None)
                document["remove_stages"] = ["inspection"]
                for role in document["roles"]:
                    if role.get("slot") is not None:
                        role["slot"] -= 1
                document["stages"] = [
                    s for s in document["stages"] if s["name"] != "inspection"
                ]
                document["transitions"] = [
                    tr for tr in document["transitions"] if tr["from"] != "inspection"
                ]
                for tr in document["transitions"]:
                    if tr["to"] == "inspection":
                        tr["to"] = "audit"
            document = validate(document)
            policy = root / f"workflow-{enabled}.json"
            policy.write_text(json.dumps(document))
            output = root / f"provision-{enabled}"
            command = [
                sys.executable,
                str(release / "scripts/ticket_board/project_provision.py"),
                "--project",
                "cerulean",
                "--owner-user",
                "cerulean-worker",
                "--workflow-config",
                str(policy),
                "--output-dir",
                str(output),
            ]
            # Execute the standalone entry point from an export with no .git and unrelated cwd.
            proc = subprocess.run(command, cwd=root, capture_output=True, text=True)
            assert proc.returncode == 0, proc.stderr
            plan = json.loads((output / "plan.json").read_text())
            assert plan["workflow"] == document
            assert (
                "apply_declared_workflow"
                in (output / "cerulean-workflow.sql").read_text()
            )
            assert (
                "DELETE FROM ticket_board.workflow_stages"
                not in (output / "cerulean-workflow.sql").read_text()
            )
            # Full generated launcher uses the declared visible count, not the
            # legacy designer/auditor defaults; metadata survives artifact reuse.
            artifact = output / "cerulean.project.json"
            artifact.write_text("{}")
            provision = launcher._project_board_provision_from_json(
                output / "plan.json"
            )
            generated = launcher.write_new_project_launcher_artifacts(
                provision,
                output,
                repository=root / "project",
                artifact_path=artifact,
                print_func=lambda text: None,
            )
            actual = json.loads(generated.read_text())
            assert sum("slot" in role for role in actual["roles"]) == (
                6 if enabled else 5
            )
            assert json.loads(
                (output / "cerulean-konsole-layout.json").read_text()
            ) == launcher._new_project_layout_payload(6 if enabled else 5)
            assert json.loads(artifact.read_text())["workflow"] == document

            raw = {
                "project": "cerulean",
                "layout": "layout.json",
                "repository": str(root / "project"),
                "worktree_base": str(root / "worktrees"),
                "desktop_access": {"mode": "headless"},
                "roles": [
                    {
                        "role": "designer",
                        "slot": 0,
                        "cli": ["claude", "--model", "sonnet"],
                        "env": {
                            "KEEP": "retained",
                            "SWITCHYARD_DESIGNER_ONBOARDING": "old",
                        },
                        "workdir": str(root / "old-designer"),
                    }
                ],
            }
            projected = project_roles(raw, document)
            roles = {r["role"]: r for r in projected["roles"]}
            assert ("inspector" in roles) == enabled and "designer" not in roles
            assert projected["retired_workflow_roles"]["designer"] == raw["roles"][0]
            assert projected["desktop_access"] == raw["desktop_access"]
            assert project_roles(projected, document) == projected
            if enabled:
                assert roles["inspector"]["cli"] == ["claude", "--model", "sonnet"]
                assert roles["inspector"]["env"]["TICKET_BOARD_ROLE_ONBOARDING"] == str(
                    onboarding
                )
                assert roles["inspector"]["slot"] == 0
                assert "SWITCHYARD_DESIGNER_ONBOARDING" not in roles["inspector"]["env"]
                assert roles["inspector"]["workdir"] == str(
                    root / "worktrees/inspector"
                )
                # Legacy account fields are migration input and never survive
                # projection, whether the role is existing or templated.
                isolated_raw = copy.deepcopy(raw)
                isolated_raw["roles"][0]["run_as_user"] = "cerulean-designer"
                isolated = project_roles(isolated_raw, document)
                assert all("run_as_user" not in role for role in isolated["roles"])
                assert project_roles(isolated, document) == isolated
                # Even colliding legacy account fields are erased; logical role
                # identity is no longer inferred from either account.
                collided = copy.deepcopy(isolated_raw)
                collided["roles"].append(
                    {"role": "main", "run_as_user": "cerulean-inspector"}
                )
                assert all("run_as_user" not in role for role in project_roles(collided, document)["roles"])
                iso_dir = root / "isolated-provision"
                shutil.copytree(output, iso_dir)
                iso_plan_path = iso_dir / "plan.json"
                iso_plan = json.loads(iso_plan_path.read_text())
                iso_plan["role_accounts"] = [["designer", "cerulean-designer"]]
                iso_plan_path.write_text(json.dumps(iso_plan))
                iso_config = iso_dir / "cerulean.json"
                iso_config.write_text(json.dumps(isolated_raw))
                (iso_dir / "layout.json").write_text("{}")
                iso_files = projection_files(iso_config, document)
                refreshed = json.loads(iso_files[iso_plan_path])
                assert refreshed["role_accounts"] == []
                assert ["inspector", str(root / "worktrees/inspector")] in [
                    list(entry) for entry in refreshed["role_worktrees"]
                ], refreshed["role_worktrees"]
                # The generated systemd unit is NOT part of the projection.
                # Provisioning keeps it out of tenant ownership because root
                # installs it, and this projection runs unprivileged as the
                # tenant: including it would make every role-prompt and workflow
                # apply on a root-provisioned project fail its writability
                # preflight. The refresh is an operator step, and the roles
                # waiting on it are named rather than left to be discovered.
                unit_path = iso_dir / iso_plan["board_unit"]
                assert unit_path.exists()
                assert unit_path not in iso_files, sorted(f.name for f in iso_files)
                assert "TICKET_BOARD_ROLE_ACCOUNTS" not in unit_path.read_text()
                assert workflow_launcher.board_unit_role_account_gap(refreshed, iso_dir) == []
            foreign = copy.deepcopy(document)
            next(r for r in foreign["roles"] if r["name"] == "main")[
                "target"
            ] = "foreign-main:0.0"
            rejects(lambda: project_roles(raw, foreign))
            config = output / "cerulean.json"
            config.write_text(json.dumps(raw))
            (output / "layout.json").write_text("{}")
            original = config.read_bytes()
            rejects(lambda: projection_files(config, foreign))
            assert config.read_bytes() == original
            files = projection_files(config, document)
            apply_files(files)
            before = {p: p.read_bytes() for p in files}
            apply_files(projection_files(config, document))
            assert before == {p: p.read_bytes() for p in files}
            assert (
                json.loads(config.read_text())["desktop_access"]
                == raw["desktop_access"]
            )
            loaded = launcher.load_project_config("cerulean", config)
            owned = []
            with patch.object(
                launcher,
                "ensure_owner_file",
                side_effect=lambda c, p, **kw: owned.append(p),
            ):
                assign_projection_owner(loaded, config, runner=lambda *a, **kw: None)
            assert (
                config.parent in owned
                and config in owned
                and output / "plan.json" in owned
            )
            assert all(
                p == config.parent or p in projection_files(config, document)
                for p in owned
            )

            assert ("inspector" in {r.role for r in loaded.roles}) == enabled
            if enabled:
                assert (
                    loaded.roles[0].role == "director"
                )  # identity remains independent of visual slot order
                # Shared prep path sees only inspector and cannot restart another role.
                events = []
                with patch.object(
                    launcher,
                    "ensure_project_worktrees",
                    side_effect=lambda c, **kw: (
                        events.append(("worktree", [r.role for r in c.roles]))
                        or type("Result", (), {"ok": True})()
                    ),
                ), patch.object(
                    launcher,
                    "ensure_generated_project_pane_hooks",
                    side_effect=lambda *a, **kw: events.append(("hooks",)),
                ), patch.object(
                    launcher,
                    "run_switchyard_launch_first_run_auth",
                    side_effect=lambda c, **kw: (
                        events.append(("trust", [r.role for r in c.roles]))
                        or launcher.FirstRunAuthReport({}, [])
                    ),
                ):
                    prepare_role(config, "inspector")
                assert events == [
                    ("worktree", ["inspector"]),
                    ("hooks",),
                    ("trust", ["inspector"]),
                ]
        # Execute the actual SessionStart helper to prove the remit is injected.
        loader = importlib.machinery.SourceFileLoader(
            "workflow_idle_hook", str(release / "scripts/ticket-board-pane-idle-hook")
        )
        spec = importlib.util.spec_from_loader(loader.name, loader)
        hook = importlib.util.module_from_spec(spec)
        loader.exec_module(hook)
        result = hook._session_start_additional_context_output(
            target="cerulean-inspector:0.0",
            payload={"source": "startup"},
            environ={
                "TICKET_BOARD_PROJECT": "cerulean",
                "TICKET_BOARD_ROLE_ONBOARDING": str(onboarding),
            },
        )
        assert (
            onboarding.read_text().strip()
            in result["hookSpecificOutput"]["additionalContext"]
        )
        # Direct-script execution of project_provision.py must also resolve
        # ticket_board.workflow_config inside workflow_record_document (SYRD-1073).
        direct_check = subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                (
                    "import json, pathlib, runpy, sys; "
                    "sys.path.insert(0, str(pathlib.Path(sys.argv[1]).parent)); "
                    "ns = runpy.run_path(sys.argv[1]); "
                    "doc = json.loads(sys.argv[2]); "
                    "rec = {'project': 'cerulean', 'document': doc, 'digest': ns['workflow_document_digest'](doc)}; "
                    "res = ns['workflow_record_document'](rec, project='cerulean'); "
                    "assert isinstance(res, tuple) and res[0] is not None and res[1] == '', res"
                ),
                str(ROOT / "scripts/ticket_board/project_provision.py"),
                json.dumps(document),
            ],
            capture_output=True,
            text=True,
        )
        assert direct_check.returncode == 0, direct_check.stderr
    print(
        "declarative launcher: exported enabled/disabled provisioning, project target guard, preserved designer/desktop, idempotent projection and SessionStart remit passed"
    )
    return 0


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--ownership-child":
        provisioning_ownership(sys.argv[2])
    else:
        raise SystemExit(main())
