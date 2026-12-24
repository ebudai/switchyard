#!/usr/bin/env python3
"""SYRD-52: a plan written by an older release must be migrated, not rejected.

Every release that adds a field to the generated plan used to make every
already provisioned tenant unupgradable: `refresh_generated_project_runtime_artifacts`
parses the tenant's document straight into the current strict shape before it
can reach the root-owned baseline or regenerate anything, so the live board
stopped at `plan.json is missing provision field 'role_control_sudoers_name'`.

The migration is derived, never guessed: a field the plan declares a default
for takes that default -- which for the authority fields is the "not configured
yet" state -- and a field without one is a generated name taken from a
reference plan built by the same `build_plan` provisioning uses. The root
branch runs in a user namespace against a genuinely distinct tenant uid.
"""

from __future__ import annotations

import json
import os
import pwd
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import live_boundary  # noqa: E402

live_boundary.isolate()  # SYRD-627: no live home, pane store or runtime directory, here or in a child

from scripts import team_launcher as launcher
from scripts.ticket_board.project_provision import (
    PLAN_BASELINE_FIELDS,
    build_plan,
    tenant_control_grant_document,
    tenant_control_grant_name,
    tenant_control_grant_path,
    plan_field_defaults,
    plan_field_names,
    write_artifacts,
)

# The field set of a plan written before the current release: exactly the keys
# the live registered tenant's plan.json carries. Fixture data, so the cases
# below are the shape that actually failed rather than one invented to pass.
LEGACY_PLAN_FIELDS = (
    "admin_database_url",
    "asset_dir",
    "assignee_roles",
    "audit_roles",
    "board_current",
    "board_database_url",
    "board_log",
    "board_root",
    "board_service_traversal",
    "board_unit",
    "caller_roles",
    "canary_unit",
    "commit_git_dir",
    "database",
    "draft_roles",
    "frame_dir",
    "implementer_roles",
    "listener_database_url",
    "listener_log",
    "listener_role",
    "listener_unit",
    "operation_allowed_roles",
    "owner_home",
    "owner_user",
    "polkit_name",
    "port",
    "project",
    "project_name",
    "runtime_directory",
    "service_role",
    "service_user",
    "socket_path",
    "source_repo",
    "ticket_prefix",
    "tmpfiles_name",
    "workflow",
    "workflow_seed",
)


def fields_added_since_the_legacy_release() -> tuple[str, ...]:
    return tuple(name for name in plan_field_names() if name not in LEGACY_PLAN_FIELDS)


def write_legacy_plan(plan_path: Path) -> tuple[str, ...]:
    """Roll a current plan.json back to the field set an older release wrote."""
    stored = json.loads(plan_path.read_text(encoding="utf-8"))
    dropped = tuple(sorted(name for name in stored if name not in LEGACY_PLAN_FIELDS))
    for name in dropped:
        del stored[name]
    plan_path.write_text(json.dumps(stored, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return dropped


def test_the_shape_that_failed_is_the_shape_under_test() -> None:
    """The live tenant stopped on role_control_sudoers_name; SYRD-50 added two more."""
    # The registered tenant's own plan satisfies the declared baseline, so it is
    # an older plan to be migrated rather than a document to be refused.
    assert PLAN_BASELINE_FIELDS <= set(LEGACY_PLAN_FIELDS), sorted(
        PLAN_BASELINE_FIELDS - set(LEGACY_PLAN_FIELDS)
    )
    added = fields_added_since_the_legacy_release()
    assert "role_control_sudoers_name" in added, added
    # SYRD-50's passwordless tenant control.
    assert "tenant_control_sudoers_name" in added, added
    assert "control_user" in added, added
    # SYRD-39's per-role accounts, absent from any plan written before it.
    for name in ("role_accounts", "roles_group", "role_worktrees"):
        assert name in added, added


def test_the_migration_is_derived_rather_than_hardcoded() -> None:
    """Two unrelated tenants, and every filled field tracks that tenant's own data."""
    tenants = (
        ("porter", "porter-agent", "/srv/porter-home", 20101, "Porter Board"),
        ("mefp", "mefp-owner", "/var/lib/mefp", 41999, "MEFP"),
    )
    defaults = plan_field_defaults()
    with tempfile.TemporaryDirectory(prefix="plan-migration-derivation.") as tmp:
        for project, owner, home, port, name in tenants:
            reference = build_plan(
                project=project,
                project_name=name,
                owner_user=owner,
                owner_home=Path(home),
                port=port,
                source_repo=ROOT,
            )
            plan_path = Path(tmp) / f"{project}.json"
            write_artifacts(reference, Path(tmp), enable_owner_linger=False)
            shutil.move(str(Path(tmp) / "plan.json"), plan_path)
            dropped = write_legacy_plan(plan_path)
            assert dropped == tuple(sorted(fields_added_since_the_legacy_release())), dropped

            migrated: list[str] = []
            plan = launcher._project_board_provision_from_json(plan_path, migrated=migrated)
            assert sorted(migrated) == sorted(dropped), (migrated, dropped)
            for field in dropped:
                if field in defaults:
                    # A field the plan declares a default for is a thing this
                    # tenant has not configured. Filling it from the reference
                    # would invent a control bridge or a role-account table for
                    # accounts that do not exist.
                    assert getattr(plan, field) == defaults[field], field
                else:
                    assert getattr(plan, field) == getattr(reference, field), field
            # Nothing the document already recorded is replaced.
            recorded = json.loads(plan_path.read_text(encoding="utf-8"))
            for field in recorded:
                if field in ("workflow", "operation_allowed_roles"):
                    continue
                value = getattr(plan, field)
                stored = recorded[field]
                if isinstance(value, tuple):
                    value = list(value)
                assert value == stored, (project, field, value, stored)
            # And the derived names are this tenant's, not the other's.
            assert plan.role_control_sudoers_name == reference.role_control_sudoers_name
            assert project in plan.role_control_sudoers_name
            assert project in plan.tenant_control_sudoers_name
            assert plan.owner_home == home and plan.port == port


def test_a_document_that_is_not_a_plan_is_still_refused() -> None:
    """Migration completes an older plan; it must not invent a tenant.

    A stub naming only an identity records no board root, database or release
    path, and filling those from a reference would fabricate a tenant that was
    never provisioned -- and hand it to the release and rollback paths as if it
    had been.
    """
    with tempfile.TemporaryDirectory(prefix="plan-migration-refusal.") as tmp:
        plan_path = Path(tmp) / "plan.json"
        plan_path.write_text(json.dumps({"project": "porter"}), encoding="utf-8")
        try:
            launcher._project_board_provision_from_json(plan_path)
        except SystemExit as exc:
            assert "owner_home" in str(exc), exc
        else:
            raise AssertionError("a plan with no identity was accepted")

        stub = {
            "project": "porter",
            "owner_user": "porter-agent",
            "owner_home": "/srv/porter-home",
        }
        plan_path.write_text(json.dumps(stub), encoding="utf-8")
        try:
            launcher._project_board_provision_from_json(plan_path)
        except SystemExit as exc:
            assert "is missing provision field" in str(exc), exc
        else:
            raise AssertionError("a stub was completed into a tenant")

        # Dropping one baseline field from a real plan is refused the same way:
        # the migration fills what a release added, never what a plan lost.
        reference = build_plan(
            project="porter",
            owner_user="porter-agent",
            owner_home=Path("/srv/porter-home"),
            source_repo=ROOT,
        )
        write_artifacts(reference, Path(tmp), enable_owner_linger=False)
        write_legacy_plan(plan_path.with_name("plan.json"))
        complete = json.loads((Path(tmp) / "plan.json").read_text(encoding="utf-8"))
        for field in sorted(PLAN_BASELINE_FIELDS):
            damaged = {name: value for name, value in complete.items() if name != field}
            plan_path.write_text(json.dumps(damaged), encoding="utf-8")
            try:
                launcher._project_board_provision_from_json(plan_path)
            except SystemExit as exc:
                assert field in str(exc) or "owner_home" in str(exc), (field, exc)
                continue
            raise AssertionError(f"a plan missing {field} was completed")


def _fixture_tenant(root: Path, owner: str, *, project: str = "porter") -> tuple[Path, Path, object]:
    """A provisioned tenant whose plan.json is then rolled back to the old shape."""
    provision = root / "provision"
    provision.mkdir()
    repository = root / "repository"
    repository.mkdir()
    plan = build_plan(
        project=project,
        project_name=project.title(),
        owner_user=owner,
        owner_home=Path(pwd.getpwnam(owner).pw_dir),
        source_repo=ROOT,
    )
    write_artifacts(plan, provision, enable_owner_linger=False)
    config_path = launcher.write_new_project_launcher_artifacts(
        plan, provision, repository=repository, print_func=lambda _text: None
    )
    return provision, config_path, plan


def unprivileged_migration() -> None:
    """The branch a tenant runs: no root, so only the tenant's own copies move."""
    project = "porter"
    owner = pwd.getpwuid(os.geteuid()).pw_name
    with tempfile.TemporaryDirectory(prefix="plan-migration-tenant.") as tmp:
        root = Path(tmp)
        provision, config_path, plan = _fixture_tenant(root, owner, project=project)
        os.environ["SWITCHYARD_PRIVILEGED_PROVISION_ROOT"] = str(root / "etc-switchyard")
        plan_path = provision / "plan.json"
        dropped = write_legacy_plan(plan_path)
        config = launcher.load_project_config(project, config_path)

        def runner(args, **kwargs):
            return subprocess.CompletedProcess(args, 0, "", "")

        before = plan_path.read_text(encoding="utf-8")
        outcome = launcher.refresh_generated_project_runtime_artifacts(
            config, config_path=config_path, dry_run=True, runner=runner, print_func=lambda _t: None
        )
        # It reports the migration, and it reports it without writing.
        assert not outcome.changed, outcome.message
        assert "migrated" in outcome.message, outcome.message
        for field in dropped:
            assert field in outcome.message, (field, outcome.message)
        assert plan_path.read_text(encoding="utf-8") == before, "the dry run rewrote the plan"

        outcome = launcher.refresh_generated_project_runtime_artifacts(
            config, config_path=config_path, runner=runner, print_func=lambda _t: None
        )
        assert outcome.changed, outcome.message
        assert "migrated" in outcome.message, outcome.message
        stored = json.loads(plan_path.read_text(encoding="utf-8"))
        for field in dropped:
            assert field in stored, field
        defaults = plan_field_defaults()
        assert stored["role_control_sudoers_name"] == plan.role_control_sudoers_name
        assert stored["tenant_control_sudoers_name"] == plan.tenant_control_sudoers_name
        assert stored["control_user"] == defaults["control_user"]
        assert stored["role_accounts"] == list(defaults["role_accounts"])

        # Idempotent: a second run has nothing left to migrate and nothing to write.
        again = launcher.refresh_generated_project_runtime_artifacts(
            config, config_path=config_path, runner=runner, print_func=lambda _t: None
        )
        assert not again.changed, again.message
        assert "already current" in again.message, again.message
        assert "migrated" not in again.message, again.message


# --- SYRD-226: the documented repair must work on the plan it exists for ----
#
# Live mefp dry-run: "plan.json is missing provision field 'commit_git_dir' and
# no reference plan can be built for it; re-provision the project", while
# `switchyard upgrade <project> --commit-git-dir <path>` is the documented
# repair. `commit_git_dir` is a baseline field -- missing, it is unresolved
# whether or not a reference plan exists -- and the operator's value was only
# applied AFTER the parse had refused the document.

COMMIT_STORE = "/data/git/porter-fixpatch.git"


def _legacy_without_commit_store(plan_path: Path) -> dict:
    """An old plan with no commit_git_dir, whose reference plan also fails.

    The reference fails for an unrelated recorded value: a project name the
    current validator rejects (a tab, which older releases let through). So the
    only way this document can be completed is from the command line.
    """
    stored = json.loads(plan_path.read_text(encoding="utf-8"))
    del stored["commit_git_dir"]
    stored["project_name"] = "Porter\tFixpatch"
    plan_path.write_text(json.dumps(stored, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    assert launcher._plan_migration_reference(stored) is None, "the reference plan was built"
    return stored


def unprivileged_commit_store_repair() -> None:
    project = "porter"
    owner = pwd.getpwuid(os.geteuid()).pw_name
    with tempfile.TemporaryDirectory(prefix="plan-migration-commit-store.") as tmp:
        root = Path(tmp)
        provision, config_path, _plan = _fixture_tenant(root, owner, project=project)
        os.environ["SWITCHYARD_PRIVILEGED_PROVISION_ROOT"] = str(root / "etc-switchyard")
        plan_path = provision / "plan.json"
        legacy = _legacy_without_commit_store(plan_path)
        config = launcher.load_project_config(project, config_path)

        def runner(args, **kwargs):
            return subprocess.CompletedProcess(args, 0, "", "")

        def refresh(**kwargs):
            return launcher.refresh_generated_project_runtime_artifacts(
                config, config_path=config_path, runner=runner, print_func=lambda _t: None, **kwargs
            )

        # Without the operator's value it is still refused -- that is correct.
        outcome = refresh(dry_run=True)
        assert not outcome.changed
        assert "missing provision field 'commit_git_dir'" in outcome.message, outcome.message
        # And it names the supported repair rather than a re-provision, which
        # would discard the tenant it is meant to keep.
        assert "--commit-git-dir" in outcome.message, outcome.message
        assert "re-provision" not in outcome.message, outcome.message

        # With it: the dry run says what it would persist and writes nothing.
        before = plan_path.read_bytes()
        outcome = refresh(dry_run=True, commit_git_dir=COMMIT_STORE)
        assert not outcome.changed, outcome.message
        assert "cannot be refreshed" not in outcome.message, outcome.message
        assert "commit_git_dir (from the command line)" in outcome.message, outcome.message
        assert plan_path.read_bytes() == before, "the dry run rewrote the plan"

        # Apply persists it, and keeps every choice the tenant recorded.
        outcome = refresh(commit_git_dir=COMMIT_STORE)
        assert outcome.changed, outcome.message
        stored = json.loads(plan_path.read_text(encoding="utf-8"))
        assert stored["commit_git_dir"] == COMMIT_STORE, stored.get("commit_git_dir")
        for field in ("project_name", "port", "ticket_prefix", "database", "owner_user", "board_root"):
            assert stored[field] == legacy[field], (field, stored[field], legacy[field])

        # Repaired for good: a plain upgrade no longer needs the flag.
        again = refresh(dry_run=True)
        assert "cannot be refreshed" not in again.message, again.message


def privileged_commit_store_repair(owner: str) -> None:
    """At root: a baseline as old as the plan, repaired from the command line."""
    project = "porter"
    assert os.geteuid() == 0
    with tempfile.TemporaryDirectory(prefix="plan-migration-commit-store-root.") as tmp:
        root = Path(tmp)
        root.chmod(0o755)
        provision, config_path, plan = _fixture_tenant(root, owner, project=project)
        privileged_root = root / "etc-switchyard"
        os.environ["SWITCHYARD_PRIVILEGED_PROVISION_ROOT"] = str(privileged_root)
        subprocess.run(["chown", "-R", f"{owner}:{owner}", str(provision)], check=True)
        config = launcher.load_project_config(project, config_path)
        plan_path = provision / "plan.json"
        mirror = privileged_root / project

        def runner(args, **kwargs):
            if args[0] == "chown":
                return subprocess.run(args, **kwargs)
            return subprocess.CompletedProcess(args, 0, "", "")

        def refresh(**kwargs):
            return launcher.refresh_generated_project_runtime_artifacts(
                config, config_path=config_path, runner=runner, print_func=lambda _t: None, **kwargs
            )

        # Root's own baseline exists -- then both documents are rolled back to
        # a release that predates commit_git_dir.
        assert refresh().changed
        baseline_path = mirror / "plan.json"
        _legacy_without_commit_store(plan_path)
        root_doc = json.loads(baseline_path.read_text(encoding="utf-8"))
        del root_doc["commit_git_dir"]
        baseline_path.write_text(json.dumps(root_doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")

        outcome = refresh()
        assert "missing provision field 'commit_git_dir'" in outcome.message, outcome.message

        staged = {path.name: path.read_bytes() for path in mirror.iterdir() if path.is_file()}
        outcome = refresh(dry_run=True, commit_git_dir=COMMIT_STORE)
        assert "unusable" not in outcome.message and "cannot be refreshed" not in outcome.message, (
            outcome.message)
        assert {path.name: path.read_bytes() for path in mirror.iterdir() if path.is_file()} == staged, (
            "the dry run changed root's staged artifacts")

        outcome = refresh(commit_git_dir=COMMIT_STORE)
        assert outcome.changed, outcome.message
        assert json.loads(baseline_path.read_text(encoding="utf-8"))["commit_git_dir"] == COMMIT_STORE
        assert json.loads(plan_path.read_text(encoding="utf-8"))["commit_git_dir"] == COMMIT_STORE
        unit = (mirror / plan.board_unit).read_text(encoding="utf-8")
        assert f"TICKET_BOARD_COMMIT_GIT_DIR={COMMIT_STORE}" in unit, unit
        carriers = sorted(
            path.name for path in mirror.iterdir()
            if path.is_file() and COMMIT_STORE in path.read_text(encoding="utf-8", errors="replace")
        )
        print(f"  commit store staged in: {carriers}")
        assert any(name.endswith(".sh") for name in carriers), (
            "the generated operator sequence does not carry the repaired store", carriers)


def privileged_migration(owner: str) -> None:
    """The root branch: the mirror is staged from root's own baseline."""
    project = "porter"
    identity = pwd.getpwnam(owner)
    assert os.geteuid() == 0 and identity.pw_uid != 0
    with tempfile.TemporaryDirectory(prefix="plan-migration-root.") as tmp:
        root = Path(tmp)
        root.chmod(0o755)
        provision, config_path, plan = _fixture_tenant(root, owner, project=project)
        privileged_root = root / "etc-switchyard"
        os.environ["SWITCHYARD_PRIVILEGED_PROVISION_ROOT"] = str(privileged_root)
        subprocess.run(["chown", "-R", f"{owner}:{owner}", str(provision)], check=True)
        config = launcher.load_project_config(project, config_path)
        plan_path = provision / "plan.json"
        mirror = privileged_root / project

        def runner(args, **kwargs):
            if args[0] == "chown":
                return subprocess.run(args, **kwargs)
            return subprocess.CompletedProcess(args, 0, "", "")

        def refresh(**kwargs):
            said: list[str] = []
            outcome = launcher.refresh_generated_project_runtime_artifacts(
                config, config_path=config_path, runner=runner, print_func=said.append, **kwargs
            )
            return outcome, said

        write_legacy_plan(plan_path)
        legacy = plan_path.read_text(encoding="utf-8")

        # Dry run at root reports the migration and stages nothing.
        outcome, _said = refresh(dry_run=True)
        assert "migrated" in outcome.message, outcome.message
        assert "role_control_sudoers_name" in outcome.message, outcome.message
        assert not mirror.exists(), "the dry run staged a privileged mirror"
        assert plan_path.read_text(encoding="utf-8") == legacy, "the dry run rewrote the plan"

        outcome, _said = refresh()
        assert outcome.changed, outcome.message
        assert (mirror / "plan.json").stat().st_uid == 0
        # Root's install carries the regenerated names, from its own baseline.
        assert (mirror / plan.role_control_sudoers_name).is_file(), sorted(
            path.name for path in mirror.iterdir()
        )
        baseline = json.loads((mirror / "plan.json").read_text(encoding="utf-8"))
        assert baseline["role_control_sudoers_name"] == plan.role_control_sudoers_name
        assert baseline["tenant_control_sudoers_name"] == plan.tenant_control_sudoers_name
        # The project account runs every role: root's baseline names no account per role (SYRD-69).
        assert baseline["role_accounts"] == [], baseline["role_accounts"]

        # Idempotent at root too.
        again, _said = refresh()
        assert not again.changed, again.message
        assert "already current" in again.message, again.message

        # An unsafe override in a legacy document is refused, not migrated in.
        # Root's baseline already exists here, so the mirror is rebuilt from
        # scratch for each field to make the refusal the observation.
        pristine = plan_path.read_text(encoding="utf-8")

        def rebuild() -> None:
            if mirror.exists():
                shutil.rmtree(mirror)

        def refuses(field: str, value: object) -> None:
            rebuild()
            stored = json.loads(pristine)
            stored[field] = value
            plan_path.write_text(json.dumps(stored, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            outcome, _said = refresh()
            assert "cannot establish a root-owned baseline" in outcome.message, (field, outcome.message)
            assert field in outcome.message, (field, outcome.message)
            assert not mirror.exists(), field

        refuses("role_control_sudoers_name", "00-porter-anything")
        refuses("tenant_control_sudoers_name", "00-porter-anything")
        refuses("control_user", "root")

        # And a role-account table the document invents is ignored rather than
        # installed: the migration never turns a tenant claim into authority.
        rebuild()
        stored = json.loads(pristine)
        stored["role_accounts"] = [["director", "root"], ["main", "porter-smuggled"]]
        plan_path.write_text(json.dumps(stored, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        outcome, said = refresh()
        assert outcome.changed, outcome.message
        unit = (mirror / plan.board_unit).read_text(encoding="utf-8")
        # No account speaks for a role any more: the board asks which registered process is calling (SYRD-69).
        assert "TICKET_BOARD_ROLE_ACCOUNTS" not in unit, unit
        assert "Environment=TICKET_BOARD_PROCESS_AUTHORITY=1" in unit.splitlines(), unit
        assert "porter-smuggled" not in unit, unit
        assert json.loads((mirror / "plan.json").read_text(encoding="utf-8"))["role_accounts"] == []


def install_root_owned_grant(project: str, owner: str, controller: str) -> Path:
    """The bridge the operator's first pass installs, at the real pinned path.

    Written as this namespace's root onto a tmpfs mounted over /usr/local/lib,
    so it is genuinely uid 0 and not group- or world-writable -- which is the
    only thing `resolve_control_user` accepts as an authority.
    """
    grant = Path(tenant_control_grant_path(project))
    grant.parent.mkdir(parents=True, exist_ok=True)
    grant.write_text(
        tenant_control_grant_document(
            project=project, owner_user=owner, control_user=controller
        )
        + "\n",
        encoding="utf-8",
    )
    os.chown(grant, 0, 0)
    grant.chmod(0o644)
    return grant


def two_pass_controller(owner: str) -> None:
    """The SYRD-19/SYRD-50 lifecycle: reconstruct, install the bridge, upgrade again.

    Pass one has no grant, so the reconstructed baseline records no controller
    and stages no tenant-control artifacts. The operator then installs the
    root-owned grant for a human. Pass two must pick that controller up from the
    grant -- not from the tenant's document, and not from whoever is running the
    upgrade -- and stage the bridge's files so an ordinary upgrade can repair
    them.
    """
    project = "porter"
    identity = pwd.getpwnam(owner)
    assert os.geteuid() == 0 and identity.pw_uid != 0
    controller = "nobody"
    assert pwd.getpwnam(controller).pw_uid != identity.pw_uid
    # A real root-run upgrade arrives through sudo, so the human at the keyboard
    # is resolvable throughout. Deliberately somebody other than the granted
    # controller: running the upgrade must not be what decides who may drive the
    # tenant, and with the operator invisible that could not be observed.
    operator = "daemon"
    assert operator not in (controller, owner)
    os.environ["SUDO_UID"] = str(pwd.getpwnam(operator).pw_uid)
    with tempfile.TemporaryDirectory(prefix="plan-migration-two-pass.") as tmp:
        root = Path(tmp)
        root.chmod(0o755)
        provision, config_path, plan = _fixture_tenant(root, owner, project=project)
        privileged_root = root / "etc-switchyard"
        os.environ["SWITCHYARD_PRIVILEGED_PROVISION_ROOT"] = str(privileged_root)
        subprocess.run(["chown", "-R", f"{owner}:{owner}", str(provision)], check=True)
        config = launcher.load_project_config(project, config_path)
        plan_path = provision / "plan.json"
        mirror = privileged_root / project
        write_legacy_plan(plan_path)

        def runner(args, **kwargs):
            if args[0] == "chown":
                return subprocess.run(args, **kwargs)
            return subprocess.CompletedProcess(args, 0, "", "")

        def refresh():
            return launcher.refresh_generated_project_runtime_artifacts(
                config, config_path=config_path, runner=runner, print_func=lambda _t: None
            )

        grant_artifact = tenant_control_grant_name(project)
        sudoers_artifact = plan.tenant_control_sudoers_name

        # Pass one: no grant anywhere, so no controller and no bridge files --
        # and running the upgrade does not make the operator the controller,
        # even though sudo can name them.
        from scripts.ticket_board.project_provision import invoking_human

        assert invoking_human() == operator, invoking_human()
        assert not Path(tenant_control_grant_path(project)).exists()
        outcome = refresh()
        assert outcome.changed, outcome.message
        baseline = json.loads((mirror / "plan.json").read_text(encoding="utf-8"))
        assert baseline["control_user"] == "", baseline["control_user"]
        assert baseline["control_user"] != operator, baseline["control_user"]
        assert not (mirror / grant_artifact).exists(), sorted(p.name for p in mirror.iterdir())
        assert not (mirror / sudoers_artifact).exists(), sorted(p.name for p in mirror.iterdir())
        tenant = json.loads(plan_path.read_text(encoding="utf-8"))
        assert tenant["control_user"] == "", tenant["control_user"]

        # The operator's generated script installs the bridge for a human.
        install_root_owned_grant(project, owner, controller)

        # Pass two: the same ordinary upgrade, and the durable plan learns it.
        outcome = refresh()
        assert outcome.changed, outcome.message
        baseline = json.loads((mirror / "plan.json").read_text(encoding="utf-8"))
        assert baseline["control_user"] == controller, baseline["control_user"]
        tenant = json.loads(plan_path.read_text(encoding="utf-8"))
        assert tenant["control_user"] == controller, tenant["control_user"]
        # And the bridge's own files are staged, so upgrade can repair them.
        for name in (grant_artifact, sudoers_artifact):
            assert (mirror / name).is_file(), sorted(p.name for p in mirror.iterdir())
            assert (mirror / name).stat().st_uid == 0, name
            assert controller in (mirror / name).read_text(encoding="utf-8"), name
            assert (provision / name).is_file(), name

        # Idempotent: a third pass reinstalls the same human and changes nothing.
        assert not refresh().changed

        # Only a root-owned, root-writable grant is an authority. In each case
        # below the durable record must go back to recording no controller, and
        # nothing root stages may be rewritten to name the attempted one. (The
        # files staged by the legitimate pass above stay where they are: this
        # branch does not prune a privileged artifact it no longer renders, and
        # that is not what these cases are about.)
        def records_no_controller(what: str) -> None:
            refresh()
            recorded = json.loads((mirror / "plan.json").read_text(encoding="utf-8"))
            assert recorded["control_user"] == "", (what, recorded["control_user"])
            assert recorded["control_user"] != operator, what
            tenant_copy = json.loads(plan_path.read_text(encoding="utf-8"))
            assert tenant_copy["control_user"] == "", (what, tenant_copy["control_user"])
            staged_grant = mirror / grant_artifact
            if staged_grant.exists():
                # Still the legitimate controller's, untouched -- never rewritten
                # to the one the unusable grant or the tenant document names.
                authorized = json.loads(staged_grant.read_text(encoding="utf-8"))["authorized_user"]
                assert authorized == controller, (what, authorized)
            staged_sudoers = mirror / sudoers_artifact
            if staged_sudoers.exists():
                rule = staged_sudoers.read_text(encoding="utf-8")
                assert f"{owner} ALL=(root)" not in rule, (what, rule)
                assert f"{controller} ALL=(root)" in rule, (what, rule)

        # A grant the tenant could have written is not an authority, and the
        # operator is not made the controller by having run the upgrade.
        grant = Path(tenant_control_grant_path(project))
        grant.write_text(
            tenant_control_grant_document(
                project=project, owner_user=owner, control_user=owner
            )
            + "\n",
            encoding="utf-8",
        )
        os.chown(grant, identity.pw_uid, identity.pw_gid)
        records_no_controller("a grant owned by the tenant")

        # A grant root owns but anyone may write is no better.
        os.chown(grant, 0, 0)
        grant.chmod(0o646)
        records_no_controller("a world-writable grant")

        # And the tenant naming its own controller in plan.json changes nothing:
        # with the grant gone there is no controller, whatever the document says.
        grant.unlink()
        stored = json.loads(plan_path.read_text(encoding="utf-8"))
        stored["control_user"] = owner
        plan_path.write_text(json.dumps(stored, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        records_no_controller("the tenant naming its own controller")


def main() -> int:
    test_the_shape_that_failed_is_the_shape_under_test()
    test_the_migration_is_derived_rather_than_hardcoded()
    test_a_document_that_is_not_a_plan_is_still_refused()
    unprivileged_migration()
    unprivileged_commit_store_repair()
    owner = pwd.getpwuid(os.geteuid()).pw_name
    for entry in ("--root-child", "--two-pass-child", "--commit-store-child"):
        command = [sys.executable, str(Path(__file__).resolve()), entry, owner]
        if os.geteuid() != 0:
            # --mount so the grant can be installed at its real pinned path on a
            # tmpfs of this namespace's own, leaving the host's untouched.
            command = ["unshare", "--user", "--map-auto", "--map-root-user", "--mount", *command]
        else:
            command[-1] = "www-data"
        subprocess.run(command, check=True)
    print("team_launcher_plan_migration_test: ok")
    return 0


def _private_tenant_control_root() -> None:
    """A writable /usr/local/lib for this namespace, and for nothing else."""
    Path("/usr/local/lib").mkdir(parents=True, exist_ok=True)
    subprocess.run(["mount", "-t", "tmpfs", "tmpfs", "/usr/local/lib"], check=True)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--root-child":
        privileged_migration(sys.argv[2])
    elif len(sys.argv) == 3 and sys.argv[1] == "--commit-store-child":
        privileged_commit_store_repair(sys.argv[2])
    elif len(sys.argv) == 3 and sys.argv[1] == "--two-pass-child":
        _private_tenant_control_root()
        two_pass_controller(sys.argv[2])
    else:
        raise SystemExit(main())
