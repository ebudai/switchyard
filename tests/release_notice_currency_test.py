#!/usr/bin/env python3
"""SYRD-918: a held "release ready" notice is judged again when it is delivered, not delivered as it was queued.

sapi was drained for a day; each ./install meanwhile queued a notice "ready for sapi, which runs f05a1b37" (d5cdb26c,
1d116d91 -- whose deploy rolled back on syrd -- 17f3ee55, 9b8642e3). After sapi upgraded to 9b8642e3 they came out one
by one, each older than what ran and naming a release that no longer did. Here:
* the rules (`release_notice_currency.stale_reason`), with the board's answers stood in for: the running release, a
  later announcement, a deploy since queueing ordered by the board's record or by release directories;
* the text a still-current notice is typed with names what runs now;
* root's side: a release the deployed one already contains is skipped, by ancestry in a real git checkout;
* sapi's day on a production-built board (SYRD-772's rig, real server and listener): four notices queued while the
  Director's pane was away, the project upgraded to the last, the hold released -- none is delivered, each drop is
  traced with why; then a newer release is announced and is delivered naming the release that actually runs.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests"), str(ROOT / "scripts")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

from scripts import release_notice as rn  # noqa: E402
from scripts.ticket_board import release_notice_currency as cur  # noqa: E402

CHECKS = 0
F05, D5C, D11, F17, B96, NEWER = "f05a1b37" + "0" * 32, "d5cdb26c" + "0" * 32, "1d116d91" + "0" * 32, \
    "17f3ee55" + "0" * 32, "9b8642e3" + "0" * 32, "c" * 40


def check(condition: object, detail: str) -> None:
    global CHECKS
    CHECKS += 1
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")


class Conn:
    """The board's two answers: the latest notice after this one, and whether the running release was announced first."""

    def __init__(self, later: str | None = None, older: bool | None = None) -> None:
        self.later, self.older, self.asked = later, older, []

    def execute(self, sql: str, params: tuple):
        self.asked.append((sql, params))
        if "later.noticed_at > this.noticed_at" in sql:
            row = {"commit": self.later} if self.later else None
        else:
            row = {"older": self.older} if self.older is not None else None
        return SimpleNamespace(fetchone=lambda: row)


def notice(commit: str, current: str = F05) -> dict:
    return {"kind": cur.KIND, "commit": commit, "current": current, "id": "SAPI-1", "target_role": "director"}


def test_the_rules() -> None:
    check(cur.stale_reason(Conn(), notice(B96), running=B96) == f"it runs {B96[:12]} already",
          "the release it announces is the one running")
    check(cur.stale_reason(Conn(later=B96), notice(D5C), running=F05) == f"a later release, {B96[:12]}, was announced since",
          "a later announcement supersedes a held one, even before anything is deployed")
    check(cur.stale_reason(Conn(), notice(NEWER), running=F05) is None, "nothing deployed since it was queued: it holds")
    check(cur.stale_reason(Conn(), notice(NEWER), running="") is None,
          "a listener that cannot say what runs (a checkout) changes nothing")
    check(cur.stale_reason(Conn(older=True), notice(NEWER), running=B96) is None,
          "deployed since, but the running release was announced before this one: this one is newer and holds")
    check(cur.stale_reason(Conn(older=False), notice(D11), running=B96) == f"it deployed {B96[:12]} since, which is "
          "the newer release", "deployed since, and the running release is the newer one: stale")
    check(cur.stale_reason(Conn(), {"kind": cur.KIND, "commit": "nope"}, running=B96) is None,
          "a notice with no exact commit is left to the checks it always had")
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp_name:
        releases = Path(tmp_name)
        for name, when in ((D11, 1000), (B96, 2000), (NEWER, 3000)):
            (releases / name).mkdir()
            os.utime(releases / name, (when, when))
        check(cur.stale_reason(Conn(), notice(D11), running=B96, root=releases) is not None,
              "never announced here, the running release is ordered by its directory: installed later, so stale")
        check(cur.stale_reason(Conn(), notice(NEWER), running=B96, root=releases) is None,
              "and one installed after the running release holds")
        check(cur.stale_reason(Conn(), notice(NEWER), running=B96, root=releases / "missing") is None,
              "no way to order them: it holds (the text still names what runs)")
        check(cur.stale_reason(Conn(), notice(NEWER), running="", root=releases) is None,
              "a listener that cannot name its release orders nothing by directory, whatever is there")


def test_the_listener_knows_its_own_release() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp_name:
        module = Path(tmp_name) / "opt" / "releases" / B96 / "scripts" / "ticket_board" / "release_notice_currency.py"
        module.parent.mkdir(parents=True)
        module.write_text("")
        link = Path(tmp_name) / "current"
        link.symlink_to(Path(tmp_name) / "opt" / "releases" / B96)
        via = link / "scripts" / "ticket_board" / "release_notice_currency.py"
        check(cur.running_release(module) == B96 and cur.running_release(via) == B96,
              "the release its own code is in, through a `current` link too (syrd's live tree)")
        check(cur.release_root(via) == Path(tmp_name).resolve() / "opt" / "releases",
              "and the directory its release was installed in, beside the others")
        check(cur.running_release(ROOT / "scripts" / "ticket_board" / "release_notice_currency.py") == ""
              and cur.release_root(ROOT / "scripts" / "ticket_board" / "release_notice_currency.py") is None,
              "from a checkout: nothing, so nothing is judged by it")


def test_only_release_notices_are_judged_so() -> None:
    other = json.dumps({"kind": "audit_return", "commit": D11, "current": F05, "id": "SAPI-2"})
    saved = cur.running_release
    try:
        cur.running_release = lambda: D11
        check(cur.premise(Conn(later=B96), "audit_return", other) is None
              and cur.delivered_text("audit_return", other, f"x, which runs {F05}.") == f"x, which runs {F05}.",
              "another notice that happens to carry a commit and a current is neither judged nor rewritten")
        release = json.dumps(notice(D11))
        check(cur.premise(Conn(), cur.KIND, release) == f"it runs {D11[:12]} already"
              and cur.premise(Conn(), cur.KIND, "not json") is None and cur.premise(Conn(), cur.KIND, "[1]") is None,
              "a release notice is, and a payload that is not an object is left alone")
    finally:
        cur.running_release = saved


def test_the_text_names_what_runs_now() -> None:
    message = rn.message("sapi", F05, NEWER, ["SYRD-1: one"])
    typed = cur.current_text(notice(NEWER), message, running=B96)
    check(f"ready for sapi, which runs {B96}." in typed and f"which runs {F05}." not in typed,
          f"the release it runs now, read at send time: {typed[:200]}")
    check(f"What changed since {F05[:12]}, which it ran when this was queued (1 commit)" in typed,
          f"and the commit list says what it was counted from: {typed}")
    check(cur.current_text(notice(NEWER), message, running=F05) == message
          and cur.current_text(notice(NEWER), message, running="") == message,
          "nothing deployed since, or no way to say: the text as queued")


def test_root_skips_a_release_the_deployed_one_contains() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp_name:
        repo = Path(tmp_name)
        git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        heads = []
        for n in range(3):
            subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", f"c{n}"], check=True)
            heads.append(subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip())
        old, mid, new = heads
        check(rn.contains(repo, new, old) is True and rn.contains(repo, old, new) is False
              and rn.contains(repo, new, "e" * 40) is None, "ancestry in the checkout: yes, no, and cannot say")
        told = []
        line = rn.run(new=mid, repo=repo, user="", tenants=lambda: ([SimpleNamespace(project=p, database=p)
                                                                     for p in ("sapi", "otto")], []),
                      registered=lambda p: True, current_release=lambda p: {"sapi": new, "otto": old}[p],
                      tell_board=lambda db, n, c, text: told.append(db) or "told",
                      subjects_for=lambda a, b: [], commits_for=lambda a, b: [], reports_on=lambda db: [])
        check(told == ["otto"] and f"sapi (runs {new[:12]}, which already contains it)" in line,
              f"an older checkout installed: the tenant past it is not told, the one behind it is: {told} {line}")
    argvs = []
    def runner(argv, **_kwargs):
        argvs.append(argv)
        return SimpleNamespace(returncode=0, stdout="", stderr="")
    saved = rn.os.geteuid
    try:
        rn.os.geteuid = lambda: 0
        rn.contains(Path("/home/eric/Projects/switchyard"), "a" * 40, "b" * 40, user="eric", runner=runner)
        rn.contains(Path("/home/eric/Projects/switchyard"), "a" * 40, "b" * 40, user="root", runner=runner)
    finally:
        rn.os.geteuid = saved
    check(argvs[0][:4] == ["runuser", "-u", "eric", "--"] and argvs[0][4:7] == ["git", "-C", "/home/eric/Projects/switchyard"]
          and argvs[1][0] == "git", f"as root, the ancestry is read as the checkout's owner, never as root: {argvs}")


def history(repo: Path, n: int = 3) -> list[str]:
    """A real checkout with `n` commits in a line, oldest first."""
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    heads = []
    for k in range(n):
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", f"c{k}"], check=True)
        heads.append(subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip())
    return heads


def test_an_older_checkout_installed_after_a_newer_one_was_announced() -> None:
    """SYRD-943: sapi runs R; A (newer) was announced and is held; then M, R < M < A, is installed. M is not news."""
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp_name:
        repo = Path(tmp_name)
        r, m, a = history(repo)

        def install(new: str, boards: dict[str, list[str]], upgrade_only: bool = False) -> tuple[list[str], str]:
            told: list[str] = []
            line = rn.run(new=new, repo=repo, user="", tenants=lambda: ([SimpleNamespace(project=p, database=p)
                                                                         for p in boards], []),
                          registered=lambda p: True, current_release=lambda p: r,
                          tell_board=lambda db, n, c, text: told.append(db) or "told",
                          subjects_for=lambda x, y: [], commits_for=lambda x, y: [], reports_on=lambda db: [],
                          announced_on=lambda db: boards[db], upgrade_only=upgrade_only,
                          told_before=lambda db, n: False)
            return told, line

        # SYRD-956: ./install's run and root's timer (--pending, every five minutes since SYRD-940) alike.
        for upgrade_only in (False, True):
            told, line = install(m, {"sapi": [a, r], "otto": []}, upgrade_only)
            check(told == ["otto"] and f"sapi (told of {a[:12]}, which already contains it)" in line,
                  f"upgrade_only={upgrade_only}: M installed after A was announced: sapi is not told of M, a board "
                  f"told of nothing is: {told} {line}")
        told, line = install(a, {"sapi": [m]})
        check(told == ["sapi"], f"installs in commit order behave as now: A after M is told: {told} {line}")
        told, line = install(m, {"sapi": [m, a]})
        check(told == [] and f"told of {a[:12]}" in line and f"told of {m[:12]}" not in line,
              f"the release itself among those announced is not the reason; the one containing it is: {line}")
        told, line = install(m, {"sapi": ["e" * 40]})
        check(told == ["sapi"], f"an announced release the checkout cannot place tells as before: {told} {line}")
    argvs = []

    def runner(argv, **_kwargs):
        argvs.append(argv)
        return SimpleNamespace(returncode=0, stdout=f"{'a' * 40}\nnot a commit\n{'b' * 40}\n", stderr="")
    got = rn.announced("sapi_ticket_board", runner=runner)
    check(got == ["a" * 40, "b" * 40] and argvs[0][:4] == ["runuser", "-u", "postgres", "--"]
          and argvs[0][-2:] == ["-c", rn.ANNOUNCED_SQL] and "dbname=sapi_ticket_board" in argvs[0][-3]
          and "ORDER BY noticed_at DESC" in rn.ANNOUNCED_SQL,
          f"the board's announced releases, newest first, read as the database superuser: {got} {argvs}")
    check(rn.announced("x", runner=lambda *a, **k: SimpleNamespace(returncode=2, stdout=f"{'a' * 40}\n", stderr="no"))
          == [], "a board that cannot say names none")

    def broken(*_a, **_k):
        raise OSError("no psql")
    check(rn.announced("x", runner=broken) == [], "nor one psql cannot reach")


def test_an_older_checkout_on_a_real_board() -> None:
    """The same order on a real board and the listener's real pass: A's held notice is delivered; with the history
    unreadable, M is told and the board's order rule drops A, as before (the fallback)."""
    import user_review_serial_release_test as urs
    from tmux_bus_isolation import isolate_tmux_bus

    isolate_tmux_bus()
    import ticket_board_write_api_test as fixture
    from temporary_cluster import temporary_cluster

    with tempfile.TemporaryDirectory(dir="/tmp") as tmp_name, \
            temporary_cluster(prefix="syrd943-", shutdown="immediate") as cluster:
        repo = Path(tmp_name)
        r, m, a = history(repo)
        admin = urs.build_board(fixture, cluster, ROOT, "board")
        board = urs.Board(fixture, cluster, admin, "board", "a")
        saved = cur.running_release
        try:
            board.app.apply_workflow(urs.workflow(ROOT), expected_revision=0, dry_run=False, caller_role="director")
            fixture.seed_postgres_ticket(admin, "PGU-1", title="PGU-1", state="analysis", assignee="director",
                                         commit_exempt=True)
            board.one_pass()
            cur.running_release = lambda: r

            def psql(command, **kwargs):
                start = command.index("psql")
                return subprocess.run([part if not part.startswith("host=") else admin for part in command[start:]],
                                      **kwargs)

            def install(new: str, readable: bool = True) -> str:
                return rn.run(new=new, repo=repo if readable else repo / "missing", user="",
                              tenants=lambda: ([SimpleNamespace(project="pgu", database="board")], []),
                              registered=lambda p: True, current_release=lambda p: r,
                              tell_board=lambda db, n, c, text: rn.tell(db, n, c, text, runner=psql),
                              subjects_for=lambda x, y: [], commits_for=lambda x, y: [], reports_on=lambda db: [],
                              announced_on=lambda db: rn.announced(db, runner=psql))

            # No pass between the installs: A is told and held, as while the Director's pane is away.
            line = install(a)
            check(" told 1 Director " in line, f"A, newer, is told: {line}")
            line = install(m)
            check(f"told of {a[:12]}, which already contains it" in line and " told 0 Directors" in line,
                  f"M, installed after, is read against the board's own record and not told: {line}")
            # SYRD-956: and root's timer, through main(["--pending"])'s own wiring, with root's reads stood in: the
            # installed release M, its manifest's checkout, root's tenant and registry records and the unit's release;
            # the board's own reads and write as the database superuser go to this board.
            timer = timer_run(m, repo, r, psql)
            check(timer["upgrade_only"] is True and f"told of {a[:12]}, which already contains it" in timer["line"]
                  and " told 0 Directors" in timer["line"] and timer["printed"] == "",
                  f"the timer's run after M's install skips M too, and its journal is quiet: {timer}")
            sent = [m_ for t, m_ in board.one_pass() if "is installed on this host" in m_]
            check(len(sent) == 1 and f"Release {a} is installed" in sent[0] and f"which runs {r}." in sent[0],
                  f"the pass delivers A once, naming what runs: {sent}")
            # The fallback: a release the history cannot place is told, and the order rule decides as before.
            held, unplaced = "f" * 40, "d" * 40
            check(" told 1 Director " in install(held), "another release told, and held")
            line = install(unplaced, readable=False)
            check(" told 1 Director " in line, f"a release with no history to place it is told, as before: {line}")
            board.one_pass()
            drops = json.loads(board.sql(
                "SELECT coalesce(json_agg(detail->>'release_premise' ORDER BY id), '[]') FROM "
                "ticket_board.notification_trace WHERE kind = 'release_available' AND event = 'drop' "
                "AND detail->>'release_premise' IS NOT NULL;"))
            check(f"a later release, {unplaced[:12]}, was announced since" in drops,
                  f"and the held one it followed is dropped by today's order rule: {drops}")
        finally:
            cur.running_release = saved
            board.close()


def timer_run(new: str, repo: Path, running: str, psql) -> dict:
    """`release_notice.main(["--pending"])` as root's service runs it (SYRD-940/956), with root's own reads stood in;
    run() itself is the real one, given a runner for the board's own psql. What it was asked, answered and printed."""
    import io
    from contextlib import redirect_stdout

    from scripts import database_auth_transition as transition
    from scripts.ticket_board import board_identity

    seen: dict = {}
    real_run = rn.run

    def run(**kw):
        seen["upgrade_only"] = kw.get("upgrade_only")
        seen["line"] = real_run(**kw, tell_board=lambda db, n, c, text: rn.tell(db, n, c, text, runner=psql),
                                announced_on=lambda db: rn.announced(db, runner=psql),
                                told_before=lambda db, n: rn.already_told(db, n, runner=psql),
                                subjects_for=lambda x, y: [], commits_for=lambda x, y: [], reports_on=lambda db: [])
        return seen["line"]

    with tempfile.TemporaryDirectory(dir="/tmp") as registry_name:
        registry = Path(registry_name)
        (registry / "pgu.json").write_text("{}")
        saved = {(rn, "run"): rn.run, (rn, "installed_release"): rn.installed_release,
                 (rn, "manifest_source"): rn.manifest_source, (rn.os, "geteuid"): rn.os.geteuid,
                 (transition, "REGISTRY"): transition.REGISTRY, (transition, "root_tenants"): transition.root_tenants,
                 (board_identity, "effective_unit"): board_identity.effective_unit,
                 (board_identity, "VM_STATUS_DIR"): board_identity.VM_STATUS_DIR}
        try:
            rn.run = run
            rn.os.geteuid = lambda: 0
            rn.installed_release = lambda shared_root: new
            rn.manifest_source = lambda shared_root, commit: (repo, "")
            transition.REGISTRY = registry
            transition.root_tenants = lambda **kw: ([SimpleNamespace(project="pgu", database="board")], [])
            board_identity.effective_unit = lambda project: SimpleNamespace(release_commit=running)
            board_identity.VM_STATUS_DIR = registry / "no-vms"
            out = io.StringIO()
            with redirect_stdout(out):
                seen["rc"] = rn.main(["--pending"])
            seen["printed"] = out.getvalue().strip()
        finally:
            for (owner, name), value in saved.items():
                setattr(owner, name, value)
    return seen


def test_sapis_day_on_a_real_board() -> None:
    import user_review_serial_release_test as urs
    from tmux_bus_isolation import isolate_tmux_bus

    isolate_tmux_bus()
    import ticket_board_write_api_test as fixture
    from temporary_cluster import temporary_cluster

    with temporary_cluster(prefix="syrd918-", shutdown="immediate") as cluster:
        admin = urs.build_board(fixture, cluster, ROOT, "board")
        board = urs.Board(fixture, cluster, admin, "board", "a")
        saved = cur.running_release
        try:
            board.app.apply_workflow(urs.workflow(ROOT), expected_revision=0, dry_run=False, caller_role="director")
            fixture.seed_postgres_ticket(admin, "PGU-1", title="PGU-1", state="analysis", assignee="director",
                                         commit_exempt=True)
            board.one_pass()

            def tell(new: str, current: str) -> str:
                def runner(command, **kwargs):
                    start = command.index("psql")
                    return subprocess.run([part if not part.startswith("host=") else admin
                                           for part in command[start:]], **kwargs)
                return rn.tell("board", new, current, rn.message("pgu", current, new, [f"to {new[:8]}"]), runner=runner)

            # The Director's pane is away (sapi drained): each install queues a notice, and no listener pass delivers.
            for release in (D5C, D11, F17, B96):
                check(tell(release, F05) == "told", f"queued while away: {release[:8]}")
            queued = board.sql("SELECT count(*) FROM ticket_board.ticket_notification_queue "
                               "WHERE dedupe_key LIKE 'release_available:%';")
            check(queued == "4", f"four release notices held: {queued}")
            # The project upgrades to the last one; then the pane is back and the hold released.
            cur.running_release = lambda: B96
            sent = board.one_pass()
            releases = [m for _t, m in sent if "is installed on this host" in m]
            check(releases == [], f"none of the four is delivered: {releases}")
            left = board.sql("SELECT count(*) FROM ticket_board.ticket_notification_queue "
                             "WHERE dedupe_key LIKE 'release_available:%';")
            check(left == "0", f"and none stays queued to come out later: {left}")
            drops = json.loads(board.sql(
                "SELECT coalesce(json_agg(detail->>'release_premise' ORDER BY id), '[]') FROM "
                "ticket_board.notification_trace WHERE kind = 'release_available' AND event = 'drop' "
                "AND detail->>'release_premise' IS NOT NULL;"))
            check(sorted(drops) == sorted([f"a later release, {B96[:12]}, was announced since"] * 3
                                          + [f"it runs {B96[:12]} already"]),
                  f"each drop is traced with why: {drops}")
            # A release notice is the Director's alone: one somehow addressed to another role is never typed there.
            check(tell("e" * 40, F05) == "told", "another newer release")
            board.sql("UPDATE ticket_board.ticket_notification_queue SET target_role = 'main', payload = "
                      "jsonb_set(payload, '{target_role}', '\"main\"') WHERE dedupe_key = 'release_available:" + "e" * 40 + "';")
            misrouted = [m for t, m in board.one_pass() if "is installed on this host" in m]
            check(misrouted == [], f"a release notice addressed to main is not delivered: {misrouted}")
            # A newer release is installed and announced: it is delivered, naming the release that runs.
            check(tell(NEWER, F05) == "told", "a newer release, root still reading the old unit (told as of F05)")
            sent = board.one_pass()
            fresh = [m for t, m in sent if t == "pgu-director:0.0" and "is installed on this host" in m]
            check(len(fresh) == 1 and f"which runs {B96}." in fresh[0] and f"which runs {F05}." not in fresh[0],
                  f"delivered once, saying what actually runs: {fresh}")
        finally:
            cur.running_release = saved
            board.close()


def main() -> int:
    for test in (test_the_rules, test_the_listener_knows_its_own_release, test_only_release_notices_are_judged_so,
                 test_the_text_names_what_runs_now, test_root_skips_a_release_the_deployed_one_contains,
                 test_an_older_checkout_installed_after_a_newer_one_was_announced, test_an_older_checkout_on_a_real_board,
                 test_sapis_day_on_a_real_board):
        test()
    print(f"release_notice_currency_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
