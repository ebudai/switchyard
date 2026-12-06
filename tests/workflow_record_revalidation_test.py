#!/usr/bin/env python3
"""Re-recording root's workflow record that is intact but fails this release's validation (SYRD-994).

sapi's record was written by a release before SYRD-719: a documentation stage
and a librarian, `audit_kick_back`, and no `audit_documentation_kick_back`. Its
own digest matches, so nothing edited it -- but every release since refuses it,
and `adopt-workflow`, the repair SYRD-561 made for a stale record, refused to
replace "a record this cannot read". Resume-provision (and the VM move through
it) and the upgrade's record read refused with no way forward.

These cases drive the real command, as root, inside a user namespace -- as
`workflow_reconcile_test` does -- on a record of that shape: the example this
repository ships, with the documentation gate composed and Audit's
documentation return taken out. The board serves the composed document.
"""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import live_boundary  # noqa: E402

live_boundary.isolate()  # SYRD-627: no live home, pane store or runtime directory, here or in a child

from scripts import team_launcher as launcher  # noqa: E402
from scripts.ticket_board.documentation_gate import free_visible_slot, with_documentation_gate  # noqa: E402
from scripts.ticket_board.project_provision import workflow_document_digest  # noqa: E402

from adopt_workflow_test import (  # noqa: E402
    JOURNAL_ENV, SEAM, SLUG, adopt, adopting_fixture, board, declared_document, journal_entries, owner_patches,
)
from resume_provision_test import namespaces_available  # noqa: E402
from workflow_reconcile_test import moved_runtime  # noqa: E402

CHECKS = 0
REASON = "invalid documentation gate: Audit's documentation return (audit_documentation_kick_back)"


def check(condition: object, detail: object) -> None:
    global CHECKS
    assert condition, detail
    CHECKS += 1


def before_syrd719(document: dict) -> tuple[dict, dict]:
    """(the board's document, root's record from before SYRD-719), in sapi's shape.

    Root's record: the gate composed, less Audit's documentation return. The
    board's: the gate as this release composes it, and a role -- main2 --
    added on the board after root recorded.
    """
    gated = with_documentation_gate(copy.deepcopy(document))
    old = copy.deepcopy(gated)
    old["transitions"] = [t for t in old["transitions"] if t.get("action") != "audit_documentation_kick_back"]
    extra = copy.deepcopy(next(r for r in gated["roles"] if r["name"] == "main"))
    extra.update(name="main2", label="Main 2", target=extra["target"].replace("-main:", "-main2:"),
                 slot=free_visible_slot(gated))
    gated["roles"].append(extra)
    return gated, old


def resume_read(release: Path, home: Path) -> tuple[object, list[str]]:
    """What resume-provision's rebuild says about root's record: the plan and its objections."""
    holder, problem = launcher.read_plan_no_follow(launcher.privileged_baseline_plan_path(SLUG), require_root_owned=True)
    assert holder is not None, problem
    with owner_patches(home):
        identity = launcher.trusted_owner_identity(SLUG)
        source = Path(str(holder.data.get("source_repo") or release))
        return launcher._resume_plan_from_record(holder, identity, source_repo=source)


def privileged_cases() -> None:
    from scripts.workflow_adoption import write_workflow_record
    from scripts.workflow_reconcile import intact_unvalidated_record

    with tempfile.TemporaryDirectory(prefix="syrd994.") as tmp:
        root = Path(tmp)
        root.chmod(0o755)
        os.environ[SEAM] = str(root)
        os.environ[JOURNAL_ENV] = str(root / "journal")
        os.environ["PKEXEC_UID"] = "0"
        os.environ.pop("SUDO_USER", None)
        release, home, _installed, tenant_plan, _config_path = adopting_fixture(root)
        live, old = before_syrd719(tenant_plan.workflow)
        record = launcher.workflow_record_path(SLUG)
        write_workflow_record(SLUG, old)
        old_digest, live_digest = workflow_document_digest(old), workflow_document_digest(live)
        stored, problem = launcher.recorded_declared_workflow(SLUG)
        check(stored is None and REASON in problem, f"the fixture is sapi's case: intact, and refused: {problem}")
        check(json.loads(record.read_text())["digest"] == old_digest, "root's record matches its own digest")
        untouched = record.read_bytes()
        repair = f"pkexec switchyard adopt-workflow {SLUG}"

        # Resume-provision's record read: refused, and the repair is named beside the record's own problem.
        _plan, divergence = resume_read(release, home)
        check(divergence[:1] == [problem] and len(divergence) > 1 and divergence[1].endswith(repair),
              f"the record's problem, then the repair: {divergence[:2]}")

        # The upgrade's record read (a legacy tenant's rebuilt baseline) names it too, on its own line.
        from privileged_runtime_plan_boundary_test import PROJECT, Baseline, reconstruct

        write_workflow_record(PROJECT, before_syrd719(declared_document(PROJECT))[1])
        _none, project_problem = launcher.recorded_declared_workflow(PROJECT)
        check(REASON in project_problem, project_problem)
        _p, said = reconstruct(Baseline(workflow_problem=project_problem), {"port": 8353})
        check(said.splitlines() == [f"switchyard: {project_problem}",
                                    f"switchyard: root's workflow record for {PROJECT} is intact and only fails this "
                                    f"release's validation; re-record it from the board, previewing first: "
                                    f"pkexec switchyard adopt-workflow {PROJECT}"], said)
        edited_project = launcher.workflow_record_path(PROJECT)
        raw = json.loads(edited_project.read_text())
        edited_project.write_text(json.dumps({**raw, "digest": "0" * 64}))
        _none, edited_problem = launcher.recorded_declared_workflow(PROJECT)
        _p, said = reconstruct(Baseline(workflow_problem=edited_problem), {"port": 8353})
        check(said == f"switchyard: {edited_problem}" and "its own digest" in edited_problem,
              f"an edited record names no repair: {said}")

        # 1. Preview: intact, the validator's reason, both digests, the diff, the exact command; nothing written.
        status, said = adopt(root, home, board_reader=board(live))
        joined = "\n".join(said)
        check(status == 0, said[-4:])
        check(any("is intact" in line and f"fails this release's validation: {REASON}" in line for line in said),
              f"the preview says intact but invalid, with the reason: {said[:4]}")
        check(f"digest {old_digest}" in joined and f"digest {live_digest}" in joined, said[:6])
        check(any(line.startswith("    +") and "audit_documentation_kick_back" in line for line in said),
              f"the full line diff shows what root's record lacks: {said[:6]}")
        apply_line = f"pkexec switchyard adopt-workflow {SLUG} --apply --from-live {live_digest} --replacing {old_digest}"
        check(apply_line in joined, f"the exact apply command: {said[-4:]}")
        check(any('"name": "main2"' in line for line in said) and not any("--add-role" in line for line in said),
              "the board's added role is in the diff, and no role-only repair is offered over an invalid record")
        check(record.read_bytes() == untouched and journal_entries(root)[-1]["detail"] == "dry-run",
              "a preview writes nothing")

        # 2. --add-role over an invalid record: refused, naming --from-live; nothing written.
        status, said = adopt(root, home, apply=True, add_role="main2", from_live=live_digest,
                             replacing=old_digest, board_reader=board(live))
        check(status == 1 and any("refusing to add role main2" in line and f"--from-live {live_digest}" in line
                                  for line in said), said[-3:])
        check(record.read_bytes() == untouched, "refused: nothing written")

        # 3. A stale --replacing is refused, and nothing changes.
        status, said = adopt(root, home, apply=True, from_live=live_digest, replacing="e" * 64, board_reader=board(live))
        check(status == 1 and any(f"root now holds {old_digest}" in line for line in said), said[-3:])
        check(record.read_bytes() == untouched, "refused: nothing written")

        # 4. A board running that same invalid document: re-recording it would repair nothing.
        status, said = adopt(root, home, apply=True, from_live=old_digest, replacing=old_digest, board_reader=board(old))
        check(status == 1 and any("same document" in line for line in said) and record.read_bytes() == untouched,
              said[-3:])

        # 5. A board that moves while root writes: root's previous record -- intact, invalid -- comes back.
        third, _role, _before = moved_runtime(live)
        status, said = adopt(root, home, apply=True, from_live=live_digest, replacing=old_digest,
                             board_reader=lambda _c: (third if record.read_bytes() != untouched else live, ""))
        check(status == 1 and any("changed while root recorded it" in line for line in said), said[-3:])
        restored, _reason = intact_unvalidated_record(SLUG)
        check(restored is not None and workflow_document_digest(restored) == old_digest,
              "root's previous record was put back as it was")

        # 6. The reviewed digests re-record root from the board; resume's record read then succeeds.
        status, said = adopt(root, home, apply=True, from_live=live_digest, replacing=old_digest, board_reader=board(live))
        check(status == 0 and any("re-recorded" in line and f"{old_digest} -> {live_digest}" in line for line in said),
              said[-3:])
        stored, problem_after = launcher.recorded_declared_workflow(SLUG)
        check(stored == live and problem_after == "", problem_after)
        check(journal_entries(root)[-1]["detail"] == "re-recorded from the board", journal_entries(root)[-1])
        plan, divergence = resume_read(release, home)
        check(plan.workflow == live and problem not in divergence and not any(repair in d for d in divergence),
              f"resume rebuilds from the re-recorded workflow: {divergence}")

        # 7. Every other unusable record is refused as before, unchanged.
        for name, rewrite in (
            ("does not match its own digest", lambda r: {**r, "digest": "0" * 64}),
            ("names project", lambda r: {**r, "project": "another"}),
        ):
            mutated = json.dumps(rewrite({"project": SLUG, "digest": old_digest, "document": old}), indent=2)
            record.write_text(mutated)
            record.chmod(0o600)
            edited = record.read_bytes()
            check(intact_unvalidated_record(SLUG) == (None, ""), f"{name}: not an intact record")
            for kwargs in ({}, dict(apply=True, from_live=live_digest, replacing=old_digest)):
                status, said = adopt(root, home, board_reader=board(live), **kwargs)
                # As on main: a preview names the record's problem; a selection is refused before it is read.
                refusal = ([f"{name}", "refusing to replace a record this cannot read"] if not kwargs
                           else ["root holds none", "Nothing was changed"])
                check(status == 1 and all(any(words in line for line in said) for words in refusal),
                      f"{name} {kwargs}: refused as before: {said[-2:]}")
                check(record.read_bytes() == edited, f"{name}: nothing written")
            _plan, divergence = resume_read(release, home)
            check(any(name in d for d in divergence) and not any(repair in d for d in divergence),
                  f"{name}: resume refuses and names no repair: {divergence[:2]}")

        # 8. An intact, invalid record that root's reader would not read -- a symlink to a byte-identical record
        #    beside it, or one its group can write (in this namespace the reachable stand-in for "not root's":
        #    the owner and mode checks are the one `require_root_owned`) -- is refused as before (Audit, SYRD-994).
        write_workflow_record(SLUG, old)
        intact = record.read_bytes()
        aside = record.with_name("aside.json")

        def as_symlink() -> None:
            aside.write_bytes(intact)
            aside.chmod(0o600)
            record.unlink()
            record.symlink_to(aside.name)

        def group_writable() -> None:
            record.write_bytes(intact)
            record.chmod(0o660)

        for name, arrange, words in (("a symlink", as_symlink, "is a symlink"),
                                     ("a group-writable record", group_writable, "is mode 0660")):
            arrange()
            check(intact_unvalidated_record(SLUG) == (None, ""), f"{name}: not an intact record")
            for kwargs in ({}, dict(apply=True, from_live=live_digest, replacing=old_digest)):
                status, said = adopt(root, home, board_reader=board(live), **kwargs)
                check(status == 1 and not any("re-recorded" in line for line in said)
                      and (kwargs or any(words in line for line in said)),
                      f"{name} {kwargs}: refused as before: {said[-2:]}")
                check(record.read_bytes() == intact and (name != "a symlink" or record.is_symlink()),
                      f"{name}: nothing written")
            _plan, divergence = resume_read(release, home)
            check(any(words in d for d in divergence) and not any(repair in d for d in divergence),
                  f"{name}: resume refuses and names no repair: {divergence[:2]}")
            record.unlink()
            aside.unlink(missing_ok=True)
        write_workflow_record(SLUG, old)
        check(intact_unvalidated_record(SLUG)[0] is not None, "the intact, invalid record is back")

        # 9. Only the record's own refusal is set aside: a plan rebuild that would change what root installs, beside
        #    an intact and invalid record, still refuses, preview and apply alike.
        baseline = launcher.privileged_baseline_plan_path(SLUG)
        provisioned, mode = baseline.read_bytes(), baseline.stat().st_mode & 0o777
        baseline.write_text(json.dumps({**json.loads(provisioned), "board_log": "/var/log/syrd994-elsewhere.log"}))
        baseline.chmod(mode)
        for kwargs in ({}, dict(apply=True, from_live=live_digest, replacing=old_digest)):
            status, said = adopt(root, home, board_reader=board(live), **kwargs)
            check(status == 1 and any("board_log" in line for line in said)
                  and any("root cannot rebuild its plan" in line for line in said),
                  f"a plan divergence {kwargs}: refused: {said[-3:]}")
            check(record.read_bytes() == intact, "a plan divergence: nothing written")
        baseline.write_bytes(provisioned)
        baseline.chmod(mode)
        status, said = adopt(root, home, apply=True, from_live=live_digest, replacing=old_digest, board_reader=board(live))
        check(status == 0 and any("re-recorded" in line for line in said),
              f"the plan as provisioned again: the same apply re-records: {said[-2:]}")


def main() -> int:
    if "--privileged-child" in sys.argv:
        privileged_cases()
        print(f"workflow_record_revalidation_test: privileged child {CHECKS} checks ok")
        return 0
    if not namespaces_available():
        print("workflow_record_revalidation_test: FAILED: user namespaces are unavailable, so the cases did not run")
        return 1
    done = subprocess.run(["unshare", "--user", "--map-root-user", sys.executable, __file__, "--privileged-child"],
                          text=True, capture_output=True)
    print(done.stdout.strip())
    if done.returncode != 0 or "privileged child" not in done.stdout:
        print(done.stderr[-3000:])
        print("workflow_record_revalidation_test: FAILED in the privileged child")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
