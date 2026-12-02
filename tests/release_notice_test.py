#!/usr/bin/env python3
"""SYRD-799: ./install tells each tenant's Director, once, through its own board, that a new release is ready.

The User relayed each release to every tenant's Director by hand (SYRD-791/796: sapi and otto). Now ./install ends
with scripts/release_notice.py, as root: each registered tenant whose board runs another release is told, through
`ticket_board.note_release_available` -- the one write root makes, for the database superuser alone -- and nothing is
upgraded. Here:
* the decision, with every outside fact stood in for: two tenants behind and one current give exactly two notices,
  with the three exact commands and the commits between; an unreachable board is listed and stops nothing; a tenant
  root's registry does not register is not looked at; a rerun tells nobody;
* the psql call, against a real cluster: the values reach the function as psql variables, so a notice holding quotes
  and a semicolon is stored as written;
* the board's side, on a production-built board (SYRD-772's rig, real server and listener): told once and 'already'
  after, one Director notice delivered once, and the write refused to every board role.
* SYRD-868: a tenant's notice names its own reports that the release resolves -- done upstream on a commit between its
  release and the new one -- above the subjects, so sixty subjects capped to twenty never drop it; a tenant with none
  gets no such line. Root reads them from each board's report_provenance as the database superuser (real cluster),
  and the commits between from git, merges included.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
for extra in (str(ROOT), str(ROOT / "tests")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

from scripts import release_notice as rn  # noqa: E402

CHECKS = 0
NEW, OLD_A, OLD_B = "a" * 40, "b" * 40, "c" * 40


def check(condition: object, detail: str) -> None:
    global CHECKS
    CHECKS += 1
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")


# -- the decision ---------------------------------------------------------------------------------------------------
def test_who_is_told() -> None:
    tenants = [SimpleNamespace(project=p, database=f"{p}_ticket_board") for p in ("otto", "pie", "sapi", "syrd", "test11")]
    runs = {"otto": OLD_A, "sapi": OLD_B, "syrd": NEW}
    recorded: set[tuple[str, str]] = set()
    calls: list = []

    def current(project: str) -> str:
        if project == "pie":
            raise OSError("pie's board socket /run/pie-ticket-board/ticket-board.sock does not answer")
        return runs[project]

    def board(database: str, new: str, cur: str, text: str) -> str:
        calls.append((database, new, cur, text))
        if (database, new) in recorded:  # the board's own record: once per release
            return "already"
        recorded.add((database, new))
        return "told"

    def once() -> str:
        return rn.run(new=NEW, repo=ROOT, user="eric", tenants=lambda: (tenants, ["mefp: root's provision record "
                                                                                   "cannot name its owner and database"]),
                      registered=lambda project: project != "test11", current_release=current, tell_board=board,
                      subjects_for=lambda cur, new: [f"SYRD-{n}: change {n}" for n in range(3)])

    try:
        line = once()
    except Exception as exc:  # a crash is not an answer: the run must say what it found, whatever a board does
        line = f"raised {type(exc).__name__}: {exc}"
    check(not line.startswith("raised"), f"one unreachable board stops nothing: {line}")
    told = {database: text for database, _new, _cur, text in calls}
    check(sorted(told) == ["otto_ticket_board", "sapi_ticket_board"],
          f"two tenants behind: exactly two notices, the current one and the unregistered one untold: {sorted(told)}")
    sapi = told["sapi_ticket_board"]
    for action in ("preview-upgrade", "upgrade-tenant-release", "deploy-release"):
        check(f"switchyard privileged-action sapi {action} commit={NEW}" in sapi, f"sapi's notice carries {action}: {sapi}")
    check(f"switchyard release-status sapi" in sapi and NEW in sapi and OLD_B in sapi and "SYRD-0: change 0" in sapi
          and "Nothing has been upgraded" in sapi and "sapi" in sapi and "otto" not in sapi,
          f"and both commits, the commits between, the check, and that nothing was upgraded -- its own tenant's: {sapi}")
    check(line.startswith(f"switchyard: told 2 Directors release {NEW[:12]} is ready: otto, sapi")
          and "skipped syrd" in line and "not told:" in line and "pie (pie's board socket" in line and "mefp:" in line
          and "test11" not in line,
          f"one line says who was told, who skipped, and who was not, and why: {line}")
    calls.clear()
    again = once()
    check(again.startswith("switchyard: told 0 Directors") and "otto (already told)" in again
          and "sapi (already told)" in again, f"a rerun tells nobody: {again}")


def test_the_notice_is_bounded() -> None:
    text = rn.message("sapi", OLD_A, NEW, [f"SYRD-{n}: " + "x" * 300 for n in range(60)])
    check(len(text) <= rn.MAX_MESSAGE_CHARS and "... and 40 more" in text and f"commit={NEW}" in text,
          f"sixty long commits: capped, and the commands are still there: {len(text)}")
    text = rn.message("sapi", OLD_A, NEW, [])
    check("not in the installing checkout" in text, "commits it cannot read are said to be unknown")


def test_the_notice_names_the_reports_it_resolves() -> None:
    tenants = [SimpleNamespace(project=p, database=f"{p}_ticket_board") for p in ("mefp", "sapi", "syrd")]
    runs = {"mefp": OLD_A, "sapi": OLD_B, "syrd": NEW}
    fixed, merged, later, theirs = "1" * 40, "2" * 40, "3" * 40, "4" * 40
    boards = {"syrd_ticket_board": [("SYRD-866", "sapi", fixed), ("SYRD-9", "sapi", merged[:12]),
                                    ("SYRD-900", "sapi", later), ("SYRD-901", "mefp", theirs)],
              "sapi_ticket_board": [], "mefp_ticket_board": []}
    told: dict[str, str] = {}

    def board(database: str, new: str, cur: str, text: str) -> str:
        told[database] = text
        return "told"

    rn.run(new=NEW, repo=ROOT, user="eric", tenants=lambda: (tenants, []), registered=lambda project: True,
           current_release=lambda project: runs[project], tell_board=board,
           subjects_for=lambda cur, new: [f"SYRD-{n}: " + "x" * 300 for n in range(60)],
           commits_for=lambda cur, new: ["5" * 40, fixed, merged], reports_on=lambda database: boards[database])
    sapi, mefp = told["sapi_ticket_board"], told["mefp_ticket_board"]
    line = "This release resolves your reports SYRD-9, SYRD-866 on syrd's board."
    check(line in sapi and "SYRD-900" not in sapi and "SYRD-901" not in sapi and "... and 40 more" in sapi
          and sapi.index(line) < sapi.index("What changed"),
          f"sapi's notice names its reports closed between its release and the new one, short commits too, above the "
          f"capped subjects; not one closed later, nor another tenant's: {sapi}")
    check("resolves your report" not in mefp, f"mefp, whose report is not in this release, gets no such line: {mefp}")


def test_root_reads_the_commits_between() -> None:
    parent, merge = "79280dab3b326d41ae1048464516b4fe2b8c35ea", "a1ac46226afb230a65107b8c95680ae82046d5ac"
    check(rn.commits(ROOT, parent, merge) == [merge] and rn.commits(ROOT, merge, "f" * 40) == [],
          "the commits between two releases, by full hash; none when that history is not there")
    first, joined = "e4dcc38e2ca5b6ecc6373bc4b096a12befc79525", "53f7f44d2869b0ff6f9ec8d5bc5f5fa31596b276"
    check(joined in rn.commits(ROOT, first, joined), "a merge too: a report may close on its integration merge")


def test_a_board_older_than_release_notices_says_so() -> None:
    error = ":<stdin>:1: ERROR:  function ticket_board.note_release_available(unknown, unknown, unknown) does not exist"
    try:
        rn.tell("sapi_ticket_board", NEW, OLD_A, "x",
                runner=lambda *_a, **_k: subprocess.CompletedProcess([], 3, "", error))
        said = "told"
    except RuntimeError as exc:
        said = str(exc)
    check("predates release notices" in said and "yourself" in said,
          f"a board whose release predates release notices: the reason says what to do, not psql's words: {said}")


def test_not_root_tells_nobody_and_fails_nothing() -> None:
    import os

    if os.geteuid() == 0:
        return
    done = subprocess.run([sys.executable, "-I", str(ROOT / "scripts" / "release_notice.py"), "--source-repo", str(ROOT)],
                          capture_output=True, text=True, timeout=60)
    check(done.returncode == 0 and "only root can tell them" in done.stdout,
          f"run by another account it says so and succeeds, so ./install never fails on it: {done.stdout}{done.stderr}")


# -- the board's side, and the psql call ---------------------------------------------------------------------------
def test_the_board_records_it_once_and_only_root_may() -> None:
    import user_review_serial_release_test as urs
    from tmux_bus_isolation import isolate_tmux_bus

    isolate_tmux_bus()
    import ticket_board_write_api_test as fixture
    from temporary_cluster import temporary_cluster

    with temporary_cluster(prefix="syrd799-", shutdown="immediate") as cluster:
        admin = urs.build_board(fixture, cluster, ROOT, "board")
        board = urs.Board(fixture, cluster, admin, "board", "a")
        try:
            board.app.apply_workflow(urs.workflow(ROOT), expected_revision=0, dry_run=False, caller_role="director")
            fixture.seed_postgres_ticket(admin, "PGU-1", title="PGU-1", state="analysis", assignee="director",
                                         commit_exempt=True)
            board.one_pass()

            def as_superuser(text: str) -> str:
                """rn.tell's own command, its runuser prefix and socket swapped for this cluster's superuser."""
                def runner(command, **kwargs):
                    start = command.index("psql")
                    swapped = [part if not part.startswith("host=") else admin for part in command[start:]]
                    return subprocess.run(swapped, **kwargs)
                return rn.tell("board", NEW, OLD_A, text, runner=runner)

            def told_runner(command, **kwargs):
                start = command.index("psql")
                return subprocess.run([part if not part.startswith("host=") else admin
                                       for part in command[start:]], **kwargs)

            check(rn.already_told("board", NEW, runner=told_runner) is False, "SYRD-940: not told yet, as root reads it")
            hostile = "Release ready; it's `x'); DROP TABLE ticket_board.tickets; --` and \"quoted\" $1 :'notice'"
            check(as_superuser(hostile) == "told", "root tells the board: told")
            check(rn.already_told("board", NEW, runner=told_runner) is True
                  and rn.already_told("board", "d" * 40, runner=told_runner) is False,
                  "SYRD-940: then told, for that release alone")
            stored = board.sql("SELECT message FROM ticket_board.ticket_notification_queue WHERE dedupe_key = "
                               f"'release_available:{NEW}';")
            check(stored == hostile and board.sql("SELECT count(*) FROM ticket_board.tickets;") == "1",
                  f"the notice is stored exactly as written, quotes and all; nothing ran: {stored!r}")
            kept = board.sql(f"SELECT message FROM ticket_board.release_notices WHERE commit = '{NEW}';")
            check(kept == hostile, f"SYRD-870: and its record keeps the message, for the listener to read: {kept!r}")
            sent = board.one_pass()
            to_director = [m for t, m in sent if t == "pgu-director:0.0" and m == hostile]
            check(len(to_director) == 1 and board.one_pass() == [], f"one Director notice, delivered once: {sent}")
            try:
                again = as_superuser("again")
            except Exception as exc:  # e.g. the record's own key refusing a second row: not the answer asked for
                again = f"raised {type(exc).__name__}: {str(exc)[-120:]}"
            check(again == "already" and board.sql(
                      f"SELECT count(*) FROM ticket_board.ticket_notification_queue WHERE dedupe_key = 'release_available:{NEW}';") == "0",
                  f"the same release again: 'already', and nothing is queued: {again}")
            refused = {}
            for role in ("ticket_board_service", "ticket_board_listener", "director", "main"):
                try:
                    board.sql(f"SET ROLE {role}; SELECT ticket_board.note_release_available('{'d' * 40}', '{OLD_A}', 'x');")
                    refused[role] = "allowed"
                except Exception as exc:
                    refused[role] = "denied" if "permission denied" in str(exc) else str(exc)[:120]
            check(set(refused.values()) == {"denied"}, f"no board role may make root's write: {refused}")
            check(board.sql("SELECT count(*) FROM ticket_board.release_notices;") == "1",
                  "and none of them recorded anything")

            # SYRD-868: root reads the reports this board closed done on a commit, with who filed them.
            for ticket, state, commit in (("PGU-2", "done", "1" * 40), ("PGU-3", "cancelled", "2" * 40),
                                          ("PGU-4", "done", ""), ("PGU-5", "done", "3" * 40)):
                fixture.seed_postgres_ticket(admin, ticket, title=ticket, state="analysis", assignee="director",
                                             commit_exempt=True)
                board.sql("SET session_replication_role = replica; UPDATE ticket_board.tickets SET "
                          f"state = '{state}', commit_hash = '{commit}' WHERE id = '{ticket}';")
                if ticket != "PGU-5":  # not a report: filed on this board itself
                    board.sql("INSERT INTO ticket_board.report_provenance (ticket_id, origin_project, recorded_from) "
                              f"VALUES ('{ticket}', 'sapi', 'filing');")

            def superuser(command, **kwargs):
                start = command.index("psql")
                return subprocess.run([part if not part.startswith("host=") else admin
                                       for part in command[start:]], **kwargs)

            check(rn.closed_reports("board", runner=superuser) == [("PGU-2", "sapi", "1" * 40)],
                  "root reads exactly the reports closed done on a commit, and who filed each")
        finally:
            board.close()

        # A quiet board, when Directors upgrade: its only Director ticket is Done, so the notice's anchor comes from the
        # trace of the last hand-over to the Director. It is still delivered: a notice recorded and never delivered
        # would be skipped as "already told" by every later install (Audit of 54b6cb7e).
        quiet_admin = urs.build_board(fixture, cluster, ROOT, "quiet", roles=False)
        quiet = urs.Board(fixture, cluster, quiet_admin, "quiet", "q")
        try:
            quiet.app.apply_workflow(urs.workflow(ROOT), expected_revision=0, dry_run=False, caller_role="director")
            fixture.seed_postgres_ticket(quiet_admin, "PGU-1", title="PGU-1", state="analysis", assignee="director",
                                         commit_exempt=True)
            quiet.act("PGU-1", "route", "director", state="in_progress", assignee="main")
            quiet.one_pass()
            quiet.sql("SET session_replication_role = replica; UPDATE ticket_board.tickets SET state = 'done', "
                      "assignee = 'unassigned' WHERE id = 'PGU-1';")
            quiet.sql("INSERT INTO ticket_board.notification_trace (ticket_id, target_role, kind, event) "
                      "SELECT 'PGU-1', 'director', 'transition', 'send' WHERE NOT EXISTS (SELECT FROM "
                      "ticket_board.notification_trace WHERE ticket_id = 'PGU-1' AND target_role = 'director' "
                      "AND kind = 'transition' AND event = 'send');")
            anchor = quiet.sql("SELECT ticket_board.provider_hold_anchor('director') || '|' || (SELECT state FROM "
                               "ticket_board.tickets WHERE id = 'PGU-1');")
            check(anchor == "PGU-1|done", f"the board's only Director ticket is done, and is the anchor: {anchor}")

            def quiet_tell(text: str) -> str:
                def runner(command, **kwargs):
                    start = command.index("psql")
                    return subprocess.run([part if not part.startswith("host=") else quiet_admin
                                           for part in command[start:]], **kwargs)
                return rn.tell("quiet", NEW, OLD_A, text, runner=runner)

            check(quiet_tell("Release ready for a quiet board.") == "told", "told")
            delivered = [m for t, m in quiet.one_pass() if t == "pgu-director:0.0" and m == "Release ready for a quiet board."]
            check(len(delivered) == 1 and quiet.one_pass() == [],
                  f"delivered to the Director once, though its anchor ticket is done: {delivered}")
        finally:
            quiet.close()



# -- SYRD-940: boards that start after the install ------------------------------------------------------------------
def test_a_board_started_later_is_told_of_a_real_upgrade_once() -> None:
    tenants = [SimpleNamespace(project=p, database=f"{p}_ticket_board")
               for p in ("up", "same", "past", "apart", "unknown", "told")]
    runs = {"up": OLD_A, "same": NEW, "past": OLD_B, "apart": "d" * 40, "unknown": "e" * 40, "told": OLD_A}
    # ancestry, (newer, older) -> contains: NEW contains OLD_A; OLD_B contains NEW; "d"*40 and NEW are apart.
    history = {(NEW, OLD_A): True, (OLD_A, NEW): False, (OLD_B, NEW): True, (NEW, OLD_B): False,
               (NEW, "d" * 40): False, ("d" * 40, NEW): False}
    told_already = {("told_ticket_board", NEW)}
    calls: list = []

    def board(database, new, cur, text):
        calls.append((database, new, cur, text))
        told_already.add((database, new))
        return "told"

    def once():
        return rn.run(new=NEW, repo=ROOT, user="eric", tenants=lambda: (tenants, []), registered=lambda _p: True,
                      current_release=lambda project: runs[project], tell_board=board,
                      subjects_for=lambda cur, new: ["SYRD-940: told after the install"], commits_for=lambda c, n: [],
                      reports_on=lambda database: [], contained_for=lambda newer, older: history.get((newer, older)),
                      upgrade_only=True, told_before=lambda database, new: (database, new) in told_already)

    first = once()
    check([c[0] for c in calls] == ["up_ticket_board"],
          f"only the tenant the installed release is a real upgrade for is told: {[c[0] for c in calls]}; {first}")
    text = calls[0][3]
    check(f"Release {NEW} is installed on this host and ready for up, which runs {OLD_A}." in text
          and f"switchyard privileged-action up deploy-release commit={NEW}" in text
          and "switchyard release-status up" in text and "SYRD-940: told after the install" in text,
          f"the same notice ./install sends: {text}")
    check("same" not in first.split("told 1")[0] and "past (runs" in first and "already contains it" in first
          and "apart (runs" in first and "does not contain" in first
          and "not told: unknown (cannot prove" in first and "told (already told)" in first,
          f"equal, older, diverged, unprovable and already told: none told, each said: {first}")
    calls.clear()
    second = once()
    check(calls == [] and "up (already told)" in second, f"the timer again, or a restart loop: nothing more: {second}")
    install = rn.run(new=NEW, repo=ROOT, user="eric", tenants=lambda: (tenants[3:4], []), registered=lambda _p: True,
                     current_release=lambda project: runs[project], tell_board=board,
                     subjects_for=lambda cur, new: [], commits_for=lambda c, n: [], reports_on=lambda d: [],
                     contained_for=lambda newer, older: history.get((newer, older)))
    check([c[0] for c in calls] == ["apart_ticket_board"],
          f"./install's own run keeps its rule (a diverged release is told there, as before): {install}")


def test_the_installed_release_is_read_only_as_root_keeps_it() -> None:
    import os
    import tempfile

    me = os.getuid()
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        root = Path(tmp) / "opt"
        release = root / "releases" / NEW
        release.mkdir(parents=True)
        for d in (root, root / "releases", release):
            os.chmod(d, 0o755)
        (release / rn.MANIFEST).write_text(json.dumps({"commit": NEW, "source_repo": str(ROOT)}))
        os.chmod(release / rn.MANIFEST, 0o644)
        (root / "current").symlink_to(release)

        def read(**kw):
            try:
                return rn.installed_release(root, owner_uid=kw.get("owner", me))
            except (OSError, ValueError) as exc:
                return f"refused: {exc}"

        check(read() == NEW, f"root's link to its own release: {read()}")
        check(read(owner=me + 1).startswith("refused") and "only root may change" in read(owner=me + 1),
              "a tree another account owns is refused")
        cases = {}
        os.chmod(release, 0o777)
        cases["a release others may write"] = read()
        os.chmod(release, 0o755)
        os.chmod(root, 0o777)
        cases["a shared root others may write"] = read()
        os.chmod(root, 0o755)
        (release / rn.MANIFEST).write_text(json.dumps({"commit": OLD_A}))
        cases["a manifest naming another commit"] = read()
        (release / rn.MANIFEST).write_text(json.dumps({"commit": NEW, "source_repo": str(ROOT)}))
        (root / "current").unlink()
        elsewhere = Path(tmp) / "elsewhere" / NEW
        elsewhere.mkdir(parents=True)
        (root / "current").symlink_to(elsewhere)
        cases["a link out of the releases"] = read()
        (root / "current").unlink()
        (root / "current").symlink_to(root / "releases" / "main")
        cases["a link to no exact release"] = read()
        (root / "current").unlink()
        (root / "current").mkdir()
        cases["a directory, not a link"] = read()
        check(all(v.startswith("refused") for v in cases.values()), f"each refused: {cases}")
        (root / "current").rmdir()
        # SYRD-952: a relative link is read as root wrote it -- inside releases/ only.
        (root / "current").symlink_to(Path("..") / "elsewhere" / NEW)
        relative_out = read()
        (root / "current").unlink()
        (root / "current").symlink_to(Path("releases") / NEW)
        relative_in = read()
        check(relative_out.startswith("refused") and "not one of" in relative_out and relative_in == NEW,
              f"a relative current that leaves releases/ is refused, a relative releases/<commit> taken: "
              f"{relative_out} / {relative_in}")
        # ... and nothing its group may write either: the shared root, releases/, the release, the manifest.
        group = {}
        for name, path, mode in (("the shared root", root, 0o775), ("releases/", root / "releases", 0o775),
                                 ("the release", release, 0o775), ("the manifest", release / rn.MANIFEST, 0o664)):
            os.chmod(path, mode)
            group[name] = read()
            os.chmod(path, 0o644 if path.name == rn.MANIFEST else 0o755)
        check(all(v.startswith("refused") and "only root may change" in v for v in group.values()) and read() == NEW,
              f"a group-writable tree is refused, each part of it: {group}")
        # The manifest names the checkout whose history root trusts: its own owner and mode decide, even inside a
        # release only root may change.
        os.chmod(release / rn.MANIFEST, 0o646)
        others_write = read()
        os.chmod(release / rn.MANIFEST, 0o644)
        real_lstat = rn.os.lstat
        manifest_path = str(release / rn.MANIFEST)

        def lstat(path, *a, **k):
            info = real_lstat(path, *a, **k)
            if str(path) == manifest_path:
                fields = list(info)
                fields[4] = me + 1  # st_uid: another account's file
                return os.stat_result(fields)
            return info
        rn.os.lstat = lstat
        try:
            foreign = read()
        finally:
            rn.os.lstat = real_lstat
        check(others_write.startswith("refused") and foreign.startswith("refused") and rn.MANIFEST in foreign
              and read() == NEW,
              f"a manifest others may write, or another account owns, is refused: {others_write} / {foreign}")
        (root / "current").unlink()
        (root / "current").symlink_to(release)
        repo, user = rn.manifest_source(root, NEW)
        import pwd
        check(repo == ROOT and user == pwd.getpwuid(os.stat(ROOT).st_uid).pw_name,
              f"the history is the checkout that release came from, read as its owner: {repo} {user}")
        (release / rn.MANIFEST).write_text(json.dumps({"commit": NEW}))
        try:
            rn.manifest_source(root, NEW)
            said = "no refusal"
        except ValueError as exc:
            said = str(exc)
        check("names no checkout" in said, f"a manifest naming no checkout: {said}")


def test_install_lays_down_roots_timer_once() -> None:
    import tempfile

    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        units, ran = Path(tmp), []

        def runner(argv, **_kw):
            ran.append(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")

        check(rn.ensure_timer(unit_dir=units, runner=runner) == "", "laid down")
        check((units / rn.SERVICE_UNIT).read_text() == rn.SERVICE_TEXT and (units / rn.TIMER_UNIT).read_text()
              == rn.TIMER_TEXT and ran == [["systemctl", "daemon-reload"], ["systemctl", "enable", "--now", rn.TIMER_UNIT]],
              f"both units written, systemd told, the timer started: {ran}")
        ran.clear()
        check(rn.ensure_timer(unit_dir=units, runner=runner) == "" and ran == [["systemctl", "enable", "--now", rn.TIMER_UNIT]],
              f"unchanged: nothing rewritten and no reload: {ran}")
        failing = lambda argv, **_k: subprocess.CompletedProcess(argv, 1, "", "no systemd")  # noqa: E731
        check("failed: no systemd" in rn.ensure_timer(unit_dir=units, runner=failing), "a failure is said, not raised")
    check("ExecStart=/usr/bin/python3 -I -B /opt/switchyard/current/scripts/release_notice.py --pending" in rn.SERVICE_TEXT
          and "Type=oneshot" in rn.SERVICE_TEXT and "OnBootSec=2min" in rn.TIMER_TEXT
          and "OnUnitActiveSec=5min" in rn.TIMER_TEXT and "WantedBy=timers.target" in rn.TIMER_TEXT,
          "root runs the installed release's own copy, after boot and every five minutes")
    done = subprocess.run([sys.executable, "-I", str(ROOT / "scripts" / "release_notice.py")], capture_output=True,
                          text=True, timeout=60)
    check(done.returncode == 2 and "--source-repo is required (or --pending)" in done.stderr,
          f"one of the two ways is named: {done.stderr}")



def test_the_timers_run_and_installs_run_are_wired_apart() -> None:
    """main's two ways (SYRD-940), with root's own reads stood in: --pending takes the release's own checkout and only
    real upgrades, and lays nothing down; ./install's keeps its checkout and rule, and lays the timer down."""
    import io
    from contextlib import redirect_stdout

    seen: dict = {}
    saved = {name: getattr(rn, name) for name in ("run", "ensure_timer", "installed_release", "manifest_source")}
    saved_euid = rn.os.geteuid
    try:
        rn.os.geteuid = lambda: 0
        rn.installed_release = lambda shared_root: NEW
        rn.manifest_source = lambda shared_root, commit: (Path("/home/eric/switchyard"), "eric")
        rn.run = lambda **kw: seen.setdefault("runs", []).append(kw) or "switchyard: told 1 Director release x is ready: up"
        rn.ensure_timer = lambda **kw: seen.setdefault("timers", []).append(kw) or ""
        with redirect_stdout(io.StringIO()):
            rn.main(["--pending"])
            rn.main(["--source-repo", str(ROOT), "--source-user", "operator"])
    finally:
        for name, value in saved.items():
            setattr(rn, name, value)
        rn.os.geteuid = saved_euid
    pending, install = seen.get("runs", [{}, {}])[:2]
    check(pending.get("upgrade_only") is True and pending.get("repo") == Path("/home/eric/switchyard")
          and pending.get("user") == "eric" and pending.get("new") == NEW,
          f"--pending: only real upgrades, judged in the checkout the release's manifest names: {pending}")
    check(install.get("upgrade_only") is False and install.get("repo") == ROOT and install.get("user") == "operator",
          f"./install's run: its own checkout, its own rule: {install}")
    check(len(seen.get("timers", [])) == 1, f"only ./install's run lays the timer down: {seen.get('timers')}")


def test_the_timers_journal_says_who_was_not_told() -> None:
    """SYRD-952: the timer's run prints to its journal only what matters -- whom it told, and each tenant it could not
    tell, with why; a run that told nobody and could tell everyone it looked at says nothing."""
    import io
    from contextlib import redirect_stdout

    lines = {
        "told one": "switchyard: told 1 Director release x is ready: sapi",
        "not told": "switchyard: told 0 Directors release x is ready; not told: sapi (no ticket to carry a Director notice)",
        "nothing to do": "switchyard: told 0 Directors release x is ready; skipped sapi (already told) (already on it, "
                         "past it, or told)",
    }
    printed = {}
    saved = {name: getattr(rn, name) for name in ("run", "installed_release", "manifest_source")}
    saved_euid = rn.os.geteuid
    try:
        rn.os.geteuid = lambda: 0
        rn.installed_release = lambda shared_root: NEW
        rn.manifest_source = lambda shared_root, commit: (Path("/home/eric/switchyard"), "eric")
        for name, line in lines.items():
            rn.run = lambda line=line, **kw: line
            out = io.StringIO()
            with redirect_stdout(out):
                rn.main(["--pending"])
            printed[name] = out.getvalue().strip()
    finally:
        for name, value in saved.items():
            setattr(rn, name, value)
        rn.os.geteuid = saved_euid
    check(printed["told one"] == lines["told one"] and printed["not told"] == lines["not told"]
          and printed["nothing to do"] == "",
          f"the journal: who was told, who could not be and why; nothing when there was nothing to say: {printed}")


def test_a_rollback_past_the_timer_is_quiet() -> None:
    """SYRD-952: root's service runs current's release_notice.py --pending; a release older than SYRD-940 made current
    has no --pending. The service's ExecCondition skips the run then (systemd: exit 1-254 skips, never fails), and runs
    it for a release that has it. Proved with the release before SYRD-940's own script, and this one's."""
    import os
    import shlex
    import subprocess
    import tempfile

    condition = next((line.split("=", 1)[1] for line in rn.SERVICE_TEXT.splitlines()
                      if line.startswith("ExecCondition=")), "")
    start = next((line.split("=", 1)[1] for line in rn.SERVICE_TEXT.splitlines() if line.startswith("ExecStart=")), "")
    script = "/opt/switchyard/current/scripts/release_notice.py"
    check(condition.endswith(script) and start.endswith(f"{script} --pending"),
          f"the condition asks the very script the service runs: {condition} / {start}")
    old = subprocess.run(["git", "-C", str(ROOT), "show", "694b9b04^:scripts/release_notice.py"], capture_output=True,
                         text=True, check=True).stdout
    results = {}
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        for name, text in (("older than SYRD-940", old), ("this release", (ROOT / "scripts" / "release_notice.py").read_text()),
                           ("no script at all", None)):
            path = Path(tmp) / name.replace(" ", "-") / "release_notice.py"
            path.parent.mkdir()
            if text is not None:
                path.write_text(text)
            argv = shlex.split(condition.replace(script, str(path)))
            results[name] = subprocess.run(argv, capture_output=True).returncode
    check("--pending" not in old and 1 <= results["older than SYRD-940"] <= 254 and results["this release"] == 0
          and 1 <= results["no script at all"] <= 254,
          f"an older current skips the run quietly, this release runs it, a missing script skips too: {results}")


def main() -> int:
    for test in (test_who_is_told, test_the_notice_is_bounded, test_the_notice_names_the_reports_it_resolves,
                 test_root_reads_the_commits_between, test_a_board_older_than_release_notices_says_so,
                 test_not_root_tells_nobody_and_fails_nothing, test_a_board_started_later_is_told_of_a_real_upgrade_once,
                 test_the_installed_release_is_read_only_as_root_keeps_it, test_install_lays_down_roots_timer_once, test_the_timers_run_and_installs_run_are_wired_apart,
                 test_the_board_records_it_once_and_only_root_may, test_the_timers_journal_says_who_was_not_told,
                 test_a_rollback_past_the_timer_is_quiet):
        test()
    print(f"release_notice_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
