#!/usr/bin/env python3
"""SYRD-1007: an upgrade leaves the tenant's workflow projection as the board's declaration projects it.

sapi, on the host (f3a74ca) and in its project VM (d0060ba, bb2fc2d): right after `switchyard upgrade sapi`,
`set-role-runtime sapi main --cli codex --dry-run` said main's tenant projection did not match the board's declared
workflow in `.switchyard/provision/workflow.json`, and only a no-op runtime switch -- which restarts the role, and
refuses mid-turn -- brought it back, until the next upgrade. The upgrade's artifacts phase re-renders the tenant's
copies of root's generated files and republishes any that differ, and for a declared workflow that set held
`workflow.json` as root's own record (`project`, `digest`, `document`) where the tenant's projection is the bare
document `workflow apply` writes. Now the tenant's copy is the projection; root's record is root's alone.

The tenant here is workflow-driven the way `workflow apply` makes one (`role_runtime_projection_test.Tenant`: the
real `projection_files` through the real `apply_files`), with a real `build_plan` plan beside it. The refresh is the
real one, unprivileged, writing only into this test's temporary tree; the verdict is `noop_repair`, which is what
`set-role-runtime` asks. No live tenant, board, root directory or install is touched.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from dataclasses import asdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import role_runtime_projection_test as rp  # noqa: E402
from scripts import team_launcher as launcher  # noqa: E402
from scripts import workflow_manage  # noqa: E402
from scripts.runtime_projection import noop_repair  # noqa: E402
from scripts.ticket_board.project_provision import build_plan, render_workflow_record, workflow_record_document  # noqa: E402
from scripts.workflow_launcher import projection_files  # noqa: E402

CHECKS = 0
PROJECT = "porter"


def check(condition: object, detail: object) -> None:
    global CHECKS
    assert condition, detail
    CHECKS += 1


class Upgraded:
    """A projected tenant with a real plan, and the upgrade's tenant refresh run against it."""

    def __init__(self, tmp: Path, *, plan_workflow: dict | None = None) -> None:
        self.tenant = rp.Tenant(tmp)
        self.document = rp.declared()
        self.plan = build_plan(project=PROJECT, owner_user=os.environ.get("USER") or "nobody", owner_home=tmp,
                               workflow=self.document)
        data = asdict(self.plan)
        if plan_workflow is not None:
            data["workflow"] = plan_workflow
        self.tenant.plan.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        workflow_manage.apply_files(projection_files(self.tenant.config_path, self.document))
        self.workflow = self.tenant.workflow

    def projected(self) -> str:
        """`workflow.json` as `workflow apply` writes it for the board's document."""
        return projection_files(self.tenant.config_path, self.document)[self.workflow]

    def stale(self) -> list[str]:
        """What `set-role-runtime` to the runtime the role already has would call stale."""
        found = noop_repair(self.tenant.config_path, self.document, role_name="audit", runtime="claude", declared=True)
        return sorted(path.name for path in found)

    def refresh(self, *, dry_run: bool = False):
        config = launcher.load_project_config(PROJECT, self.tenant.config_path)
        return launcher.refresh_generated_project_runtime_artifacts(config, config_path=self.tenant.config_path,
                                                                     dry_run=dry_run)


def sandbox(case):
    def run() -> None:
        with tempfile.TemporaryDirectory(prefix="syrd1007.") as tmp:
            previous = os.environ.get("HOME")
            os.environ["HOME"] = tmp  # nothing here may reach the real home
            try:
                case(Path(tmp))
            finally:
                if previous is None:
                    os.environ.pop("HOME", None)
                else:
                    os.environ["HOME"] = previous
    run.__name__ = case.__name__
    return run


def listed(result) -> list[str]:
    """The generated files the refresh says it refreshed, or could."""
    message = result.message.split("; ")[0]
    return [name.strip() for name in message.split(": ", 1)[1].split(",")] if ": " in message else []


@sandbox
def test_an_upgrade_leaves_a_current_projection_current(tmp: Path) -> None:
    fx = Upgraded(tmp)
    check(fx.stale() == [], f"the tenant starts projected as the board declares: {fx.stale()}")
    for upgrade in ("first", "second"):
        result = fx.refresh()
        check("workflow.json" not in listed(result),
              f"the {upgrade} upgrade finds the projection current and does not republish it: {result.message}")
        check(fx.workflow.read_text(encoding="utf-8") == fx.projected(),
              f"after the {upgrade} upgrade workflow.json is byte for byte what `workflow apply` writes")
        check(fx.stale() == [],
              f"after the {upgrade} upgrade `set-role-runtime` finds nothing to bring in line (the ticket's "
              f"'does not match the board's declared workflow in .../workflow.json'): {fx.stale()}")
    from scripts.workflow_launcher import tenant_workflow_copy

    # Whatever order the plan's document is held in, the copy is `workflow apply`'s bytes.
    shuffled = json.loads(json.dumps(fx.document), object_pairs_hook=lambda pairs: dict(reversed(pairs)))
    record = json.dumps({"project": PROJECT, "digest": "", "document": shuffled}).encode("utf-8")
    check(tenant_workflow_copy({"workflow.json": record}, project=PROJECT)["workflow.json"].decode("utf-8")
          == fx.projected(), "a record held in any key order gives the projection byte for byte")
    check(set(json.loads(fx.workflow.read_text(encoding="utf-8"))) >= {"schema", "roles", "stages", "transitions"}
          and "digest" not in json.loads(fx.workflow.read_text(encoding="utf-8")),
          "the tenant holds the bare document, never root's record")


@sandbox
def test_the_record_provisioning_leaves_is_brought_into_line(tmp: Path) -> None:
    fx = Upgraded(tmp)
    record = render_workflow_record(fx.plan)
    fx.workflow.write_text(record, encoding="utf-8")
    check(fx.stale() == ["workflow.json"], f"root's record where the projection belongs is stale: {fx.stale()}")
    result = fx.refresh(dry_run=True)
    check("workflow.json" in listed(result) and result.message.startswith(
        f"switchyard: {PROJECT} generated runtime artifacts can be refreshed: "),
          f"a dry run says the copy can be refreshed: {result.message}")
    check(fx.workflow.read_text(encoding="utf-8") == record, "and writes nothing")
    result = fx.refresh()
    check("workflow.json" in listed(result), f"the upgrade republishes it: {result.message}")
    check(fx.workflow.read_text(encoding="utf-8") == fx.projected() and fx.stale() == [],
          f"as the projection, which `set-role-runtime` then agrees with: {fx.stale()}")


@sandbox
def test_a_plan_document_that_does_not_validate_leaves_the_copy(tmp: Path) -> None:
    broken = json.loads(json.dumps(rp.declared()))
    broken["schema"] = "not-a-workflow-schema"
    fx = Upgraded(tmp, plan_workflow=broken)
    before = fx.workflow.read_bytes()
    result = fx.refresh()
    check("workflow.json" not in listed(result) and fx.workflow.read_bytes() == before,
          f"root never writes an unvalidated document as the tenant's projection; the copy is left: {result.message}")


def test_the_tenant_copies_and_roots_record() -> None:
    from scripts.workflow_launcher import tenant_workflow_copy

    document = rp.declared()
    with tempfile.TemporaryDirectory(prefix="syrd1007.") as tmp:
        plan = build_plan(project=PROJECT, owner_user="syrd1007-owner", owner_home=Path(tmp), workflow=document)
        rendered = launcher.render_privileged_artifacts(plan)
    record = json.loads(rendered["workflow.json"].decode("utf-8"))
    check(set(record) == {"project", "digest", "document"}
          and workflow_record_document(record, project=PROJECT)[0] is not None,
          "root's own render still gives the digest-carrying record root installs and reads back")
    copies = tenant_workflow_copy(rendered, project=PROJECT)
    check({name: body for name, body in copies.items() if name != "workflow.json"}
          == {name: body for name, body in rendered.items() if name != "workflow.json"},
          "every other generated file is the tenant's copy byte for byte")
    check(json.loads(copies["workflow.json"]) == json.loads(json.dumps(rp.validate(document, project=PROJECT)))
          and copies["workflow.json"].endswith(b"}\n"),
          "the tenant's workflow.json is the record's document, validated for the project")
    check(tenant_workflow_copy({"plan.json": b"p"}, project=PROJECT) == {"plan.json": b"p"},
          "no declared workflow: nothing added")
    # A whole, valid workflow of another project's: refused only because it is not this project's.
    other = json.loads(rp.EXAMPLE.read_text(encoding="utf-8"))
    other["project"] = "elsewhere"
    for role in other["roles"]:
        if role.get("target"):
            role["target"] = role["target"].replace("cerulean-", "elsewhere-", 1)
    check(rp.validate(other, project="elsewhere")["project"] == "elsewhere", "the other project's document is valid")
    for label, body in (("another project's document", json.dumps({"project": PROJECT, "document": other}).encode()),
                        ("an invalid document", json.dumps({"document": {"schema": "nope"}}).encode()),
                        ("a record with no document", b'{"project": "porter"}'),
                        ("a body that is not JSON", b"\xff not json"),
                        ("a record that is not an object", b'["porter"]')):
        try:
            got = tenant_workflow_copy({"workflow.json": body, "plan.json": b"p"}, project=PROJECT)
        except Exception as exc:  # noqa: BLE001 - a raise is the upgrade stopping, and is asserted against
            got = exc
        check(got == {"plan.json": b"p"}, f"{label}: left out, so the tenant's copy is not touched: {got!r}")


def main() -> int:
    for case in (test_an_upgrade_leaves_a_current_projection_current,
                 test_the_record_provisioning_leaves_is_brought_into_line,
                 test_a_plan_document_that_does_not_validate_leaves_the_copy,
                 test_the_tenant_copies_and_roots_record):
        case()
        print(f"ok {case.__name__}")
    print(f"tenant_workflow_copy_test: {CHECKS} checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
