"""Root's trusted releases and an attesting board, for suites that run the identity cutover (SYRD-700).

The cutover renders the board's units for the release it deploys, from root's trusted copy of it, and attests the
board once it serves under them. These suites stage their releases under the test install root, from fixture
repositories that do not carry the renderer, and have no running board for `board_identity.effective_unit` to
read. The release-age refusal itself is catalogued_deploy_release_test's. Their releases are stand-ins with no board
to run, so the release smoke a pinned preview runs answers as a passing one (release_smoke_test is its own suite).

`root_deploy_host` and `root_step` are the same for a suite that runs `switchyard deploy-release` itself (SYRD-1074):
root's cache, unit directory and attestation are the fixture's, and root's own steps -- the smoke, the database work,
the unit install -- answer as a healthy host's. They are proven by catalogued_deploy_release_test and
deploy_release_board_readiness_test; a suite about something else would otherwise stop at the first it did not model.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
import contextlib
import getpass
import os
from pathlib import Path
import shutil
from types import SimpleNamespace

BOARD_UNIT, CANARY_UNIT = "porter-ticket-board.service", "porter-ticket-board-canary.service"

#: What root renders the installed board and canary from, shaped like provisioned units.
STAGED_SHAPE = {
    "board.service": ("User=boardsvc\nExecStart=/usr/bin/python3 /srv/{project}-ticketboard-live/current/scripts/"
                      "ticket-board.py --unix-socket /run/{project}-ticket-board/ticket-board.sock\n"
                      "RuntimeDirectory={project}-ticket-board\nRuntimeDirectoryMode=0750\n"
                      "Environment=TICKET_BOARD_PROJECT={project}\n"
                      "Environment=TICKET_BOARD_DATABASE_URL=postgresql:///{project}\n"),
    "canary.service": "User=boardsvc\nRuntimeDirectory={project}-ticket-board-canary\n",
}


def staged_unit(unit: str, project: str) -> str:
    """A generated unit as the artifacts phase leaves it."""
    return f"[Service]\n# generated {unit}\n" + STAGED_SHAPE.get(unit.rsplit("-", 1)[-1], "").format(project=project)


@contextlib.contextmanager
def exact_release_host():
    from team_launcher_test_helpers import TEST_SWITCHYARD_SHARED_INSTALL_ROOT

    from scripts import release_smoke, tenant_release_deploy
    from scripts.ticket_board import board_identity, privileged_operations

    saved = (privileged_operations.SHARED_RELEASES, privileged_operations.TRUSTED_OWNER_UID,
             board_identity.effective_unit, tenant_release_deploy.exact_release_runtime, release_smoke.for_tenant)
    privileged_operations.SHARED_RELEASES = str(TEST_SWITCHYARD_SHARED_INSTALL_ROOT / "releases")
    privileged_operations.TRUSTED_OWNER_UID = os.getuid()
    board_identity.effective_unit = lambda project, **_kwargs: SimpleNamespace(release_commit="")
    tenant_release_deploy.exact_release_runtime = lambda release: True
    release_smoke.for_tenant = lambda *_args, **_kwargs: []
    try:
        yield
    finally:
        (privileged_operations.SHARED_RELEASES, privileged_operations.TRUSTED_OWNER_UID,
         board_identity.effective_unit, tenant_release_deploy.exact_release_runtime, release_smoke.for_tenant) = saved


def carry_exact_release(release: Path) -> None:
    """What root requires of a release it deploys: the unit renderer, and what it migrates and grants from."""
    package = release / "scripts" / "ticket_board"
    (package / "migrations").mkdir(parents=True, exist_ok=True)
    for path, text in ((package / "release_units.py", "# renderer\n"), (package / "rbac.sql", "SELECT 1;\n"),
                       (release / "scripts" / "ticket-board-migrate", "#!/bin/sh\nexit 99\n")):
        if not path.exists():
            path.write_text(text, encoding="utf-8")


def stage_board_units(units: Path, *, board_root: Path, work: Path) -> None:
    """The templates provisioning leaves in root's own directory for `porter`."""
    from scripts.ticket_board.project_provision import build_plan, render_board_unit, render_canary_unit

    plan = build_plan(project="porter", owner_user=getpass.getuser(), owner_home=work / "tenant", board_root=board_root,
                      port=29117, commit_git_dir=work / "cache.git", asset_dir=work / "assets", frame_dir=work / "frames")
    units.mkdir(parents=True, exist_ok=True)
    (units / BOARD_UNIT).write_text(render_board_unit(plan), encoding="utf-8")
    (units / CANARY_UNIT).write_text(render_canary_unit(plan), encoding="utf-8")


@contextlib.contextmanager
def root_deploy_host(*, releases: Path, units: Path, work: Path, commit: str, serving: Callable[[], str],
                     exact_installed: bool = False) -> Iterator[Path]:
    """Root's cache is `releases`, its installed units a directory of the fixture's, and the board attests `serving()`.

    With `exact_installed`, root's render for `commit` is what is installed, so a tenant already on it has nothing to
    converge."""
    from scripts import tenant_release_deploy as deploy
    from scripts.ticket_board import board_identity, privileged_operations as operations

    unit_dir = work / "root-installed-units"
    unit_dir.mkdir()
    (unit_dir / BOARD_UNIT).write_text("old board unit\n", encoding="utf-8")
    (unit_dir / CANARY_UNIT).write_text("old canary unit\n", encoding="utf-8")

    def attest(*_args: object, **_kwargs: object) -> SimpleNamespace:
        if serving() != commit:
            raise board_identity.BoardIdentityError(f"board reports {serving()}, not root release {commit}")
        return SimpleNamespace(release_commit=commit)

    stand_ins = ((operations, "SHARED_RELEASES", str(releases)), (operations, "TRUSTED_OWNER_UID", os.getuid()),
                 (deploy, "SYSTEM_UNIT_DIR", unit_dir), (deploy, "TRUSTED_UNIT_OWNER_UID", os.getuid()),
                 (deploy, "BOARD_READY_SECONDS", 0.0), (deploy, "LISTENER_WATCH_SECONDS", 0.0),
                 (board_identity, "effective_unit", attest),
                 (board_identity, "board_opener", lambda _config, _opener=None: None))
    saved = [(module, name, getattr(module, name)) for module, name, _value in stand_ins]
    try:
        for module, name, value in stand_ins:
            setattr(module, name, value)
        if exact_installed:
            rendered = deploy._candidate_units(SimpleNamespace(provisioned_system_unit=units / BOARD_UNIT), "porter",
                                               releases / commit, 26991)
            for path, payload in rendered.items():
                (unit_dir / path.name).write_bytes(payload)
        yield unit_dir
    finally:
        for module, name, value in saved:
            setattr(module, name, value)


def root_step(argv: Sequence[object]) -> SimpleNamespace | None:
    """A healthy host's result for one of root's own steps, or None: the command is the suite's to answer.

    Never one that changes or reads what the tenant is running. A restarted board and the listener's status are the
    suite's: answered here, a suite could not tell a suspended tenant from one that was left running."""
    words = [str(part) for part in argv]
    text = " ".join(words)
    done = lambda out="": SimpleNamespace(returncode=0, stdout=out, stderr="")  # noqa: E731
    if words[:1] == ["runuser"]:
        # The smoke, and root's reads and database work as the cluster's account. This tenant declares no workflow.
        return done("release smoke: READY\n" if "release_smoke.py" in text else "")
    if words[:1] == ["install"] and "-d" not in words:
        shutil.copyfile(words[-2], words[-1])
        return done()
    if words[:2] == ["systemctl", "daemon-reload"]:
        return done()
    return None


def listener_status(active: bool) -> str:
    """What `systemctl --user show` says of a tenant's listener, for the deploy's watch of the one it started."""
    return ("ActiveState=active\nSubState=running\nNRestarts=0\nMainPID=7\n" if active
            else "ActiveState=inactive\nSubState=dead\nNRestarts=0\nMainPID=0\n")
