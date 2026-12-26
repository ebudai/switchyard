#!/usr/bin/env python3
"""Opt-in agy credential seeding for newly created owner users."""

from __future__ import annotations

import os
import pwd
import re
import stat as stat_module
from contextlib import contextmanager

from unittest.mock import patch

from team_launcher_test_helpers import *

# A real passwd-backed account that owns the fixture token it writes. Production
# validation requires both, so the fixture must satisfy them rather than rely on the
# check failing open for an unknown name.
SEED_SOURCE_USER = team_launcher.current_user_name()
ABSENT_SOURCE_USER = "syrd-no-such-source"
# The provisioned owner throughout this module. Real on this host, and deliberately not
# the test runner, so owner-uid checks are exercised rather than trivially satisfied.
OWNER_USER = "otto-agent"
SEED_TOKEN_TEXT = '{"auth_method":"consumer","token":{"refresh_token":"test-refresh-secret"}}\n'
TOKEN_NAME = "antigravity-oauth-token"


class _SeedingRunner(FakeRunner):
    def __init__(
        self,
        *,
        owner_user: str,
        project_dir: Path,
        sandbox_root: Path,
        owner_exists: bool = False,
        failing_install_fragment: str = "",
        failing_chown_kind: str = "",
    ) -> None:
        super().__init__()
        self.owner_user = owner_user
        self.project_dir = project_dir
        self.sandbox_root = sandbox_root
        self.owner_exists = owner_exists
        self.failing_install_fragment = failing_install_fragment
        self.failing_chown_kind = failing_chown_kind

    def __call__(self, args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        self.calls.append(args)
        if args[:4] == ["sudo", "-u", self.owner_user, "git"]:
            git_args = args[3:]
            if len(git_args) >= 3 and git_args[:2] == ["git", "-C"] and Path(git_args[2]) == self.project_dir:
                return self._run_project_git(git_args, **kwargs)
            return subprocess.CompletedProcess(args, 0)
        if args[:4] == ["sudo", "-u", self.owner_user, "mkdir"]:
            return subprocess.CompletedProcess(args, 0)
        if len(args) >= 3 and args[:2] == ["git", "-C"] and Path(args[2]) == self.project_dir:
            return self._run_project_git(args, **kwargs)
        if args[:2] == ["id", "-u"]:
            return subprocess.CompletedProcess(args, 0 if self.owner_exists else 1)
        if args[:2] == ["loginctl", "show-user"]:
            return subprocess.CompletedProcess(args, 0, stdout="yes\n")
        if args[:1] == ["useradd"]:
            # useradd -m creates the home; switchyard no longer creates it as a side
            # effect of a full-path install(1), so the fake has to be faithful here.
            # 0755 explicitly: the harness cannot make it owner-owned, and the real
            # requirement is that the owner can traverse it, which world-execute gives.
            home = self.sandbox_root / "home" / self.owner_user
            home.mkdir(parents=True, exist_ok=True)
            os.chmod(home, 0o755)
            return subprocess.CompletedProcess(args, 0)
        if args[:1] == ["chown"]:
            # Ownership is assigned through /proc/<pid>/fd/N and these tests share that
            # process, so the descriptor can be inspected to fail exactly the directory
            # chown or exactly the token chown.
            if self.failing_chown_kind and self._chown_kind(args[-1]) == self.failing_chown_kind:
                return subprocess.CompletedProcess(args, 1)
            return subprocess.CompletedProcess(args, 0)
        if args[:1] == ["install"]:
            return self._run_install(args)
        return super().__call__(args, **kwargs)

    @staticmethod
    def _chown_kind(target: str) -> str:
        try:
            return "dir" if stat_module.S_ISDIR(os.stat(target).st_mode) else "file"
        except OSError:
            return ""

    def _in_sandbox(self, path: Path) -> bool:
        return path == self.sandbox_root or self.sandbox_root in path.parents

    def _run_install(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        if self.failing_install_fragment and self.failing_install_fragment in " ".join(args):
            return subprocess.CompletedProcess(args, 1)
        # Only mirror on-disk effects inside the temp tree; the launcher also installs
        # absolute state dirs under the real /home, which this test must not touch.
        target = Path(args[-1])
        if "-d" in args and self._in_sandbox(target):
            target.mkdir(parents=True, exist_ok=True)
        return subprocess.CompletedProcess(args, 0)

    def _run_project_git(self, args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        run_kwargs = dict(kwargs)
        run_kwargs.setdefault("text", True)
        run_kwargs.setdefault("stdout", subprocess.PIPE)
        run_kwargs.setdefault("stderr", subprocess.PIPE)
        return subprocess.run(args, **run_kwargs)


def _source_token_path(home_base: Path, *, user: str = SEED_SOURCE_USER) -> Path:
    return home_base / user / ".gemini" / "antigravity-cli" / TOKEN_NAME


def _seeded_token_path(home_base: Path) -> Path:
    return home_base / "otto-agent" / ".gemini" / "antigravity-cli" / TOKEN_NAME


def _seed_source_token(
    home_base: Path, *, user: str = SEED_SOURCE_USER, text: str = SEED_TOKEN_TEXT
) -> Path:
    token = _source_token_path(home_base, user=user)
    token.parent.mkdir(parents=True, exist_ok=True)
    token.write_text(text, encoding="utf-8")
    return token


def _host_setting_path(tmp_path: Path) -> Path:
    return tmp_path / "etc" / "agy-credential.json"


@contextmanager
def _invoking_human(user: str):
    """Pin who switchyard considers the invoking human, so the proposal is deterministic."""
    previous = os.environ.get(team_launcher.GUI_USER_ENV)
    os.environ[team_launcher.GUI_USER_ENV] = user
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop(team_launcher.GUI_USER_ENV, None)
        else:
            os.environ[team_launcher.GUI_USER_ENV] = previous


def _scripted_input(answers: dict[str, str] | None) -> Callable[[str], str]:
    """Answer prompts by matching their text, since prompt order is not this test's concern."""
    keyed = dict(answers or {})

    def _input(prompt: str) -> str:
        for fragment, reply in keyed.items():
            if fragment in prompt:
                return reply
        return ""

    return _input


def _provision(
    tmp_path: Path,
    *,
    agy_credential_source: str | None,
    owner_exists: bool = False,
    failing_install_fragment: str = "",
    failing_chown_kind: str = "",
    allow_existing_owner_user: bool = True,
    no_agy_credential: bool = False,
    yes: bool = True,
    project_path: Path | None = None,
    owner_home_mode: int = 0o755,
    answers: dict[str, str] | None = None,
) -> tuple[object, _SeedingRunner, str, Path, Path]:
    """Run a provision; returns (result_or_exit, runner, stdout, home_base, project_dir).

    The host-setting path is always redirected under tmp_path so no test can read or
    write this machine's real /etc/switchyard/agy-credential.json.
    """
    home_base = tmp_path / "home"
    if owner_exists:
        # A real existing owner has a home; the harness cannot own it as OWNER_USER, so
        # it is made world-traversable, which is what reachability actually requires.
        owner_home = home_base / OWNER_USER
        owner_home.mkdir(parents=True, exist_ok=True)
        os.chmod(owner_home, owner_home_mode)
    source_repo = tmp_path / "source-repo"
    source_repo.mkdir(exist_ok=True)
    _write_source_onboarding_docs(source_repo)
    project_dir = home_base / "otto-agent" / "Projects" / "porter_system"
    runner = _SeedingRunner(
        owner_user="otto-agent",
        project_dir=project_dir,
        sandbox_root=tmp_path,
        owner_exists=owner_exists,
        failing_install_fragment=failing_install_fragment,
        failing_chown_kind=failing_chown_kind,
    )
    stdout = StringIO()
    outcome: object
    try:
        with redirect_stdout(stdout), patch.object(team_launcher, "launch_project", return_value=0):
            outcome = switchyard_new_command(
                desktop_policy=Path("headless"),
                project_path=project_path,
                slug="porter",
                agent_name="otto-agent",
                project_name="Porter System",
                source_repo=source_repo,
                commit_git_dir="/srv/git/review-cache.git",
                role_clis=LEGACY_SWITCHYARD_ROLE_CLIS,
                yes=yes,
                allow_existing_owner_user=allow_existing_owner_user,
                agy_credential_source=agy_credential_source,
                no_agy_credential=no_agy_credential,
                agy_credential_settings_path=_host_setting_path(tmp_path),
                home_base=home_base,
                euid_getter=lambda: 0,
                runner=runner,
                pane_state_dir=tmp_path / "pane-state",
                input_func=_scripted_input(answers),
                port_in_use=lambda _port: False,
                socket_exists=lambda _path: False,
                session_record_timeout=0,
                registry_dir=tmp_path / "registry",
                layout_environ={"XDG_CURRENT_DESKTOP": "KDE"},
                konsole_process_launcher=RecordingProcessLauncher(),
            )
    except SystemExit as exc:
        outcome = exc
    return outcome, runner, stdout.getvalue(), home_base, project_dir


def _fd_chown_calls(runner: _SeedingRunner) -> list[list[str]]:
    """Ownership is assigned through open descriptors, so paths are /proc/<pid>/fd/N.

    Both the created directories and the token are assigned this way, and all of them
    happen only inside seeding, so any such call means seeding ran.
    """
    return [call for call in runner.calls if call[:1] == ["chown"] and "/fd/" in call[-1]]


def _mutated(runner: _SeedingRunner) -> list[list[str]]:
    """Provisioning calls that change the machine, in the order they were attempted."""
    return [
        call
        for call in runner.calls
        if call[:1] in (["useradd"], ["install"], ["chown"], ["loginctl"])
    ]


def test_fresh_provision_seeds_agy_token_into_created_owner_home() -> None:
    with tempfile.TemporaryDirectory(prefix="pgu-agy-seed.") as tmp:
        tmp_path = Path(tmp)
        _seed_source_token(tmp_path / "home")
        outcome, runner, output, home_base, project_dir = _provision(
            tmp_path, agy_credential_source=SEED_SOURCE_USER
        )
        seeded = _seeded_token_path(home_base)
        seeded_text = seeded.read_text(encoding="utf-8") if seeded.exists() else ""
        seeded_mode = stat_module.S_IMODE(seeded.stat().st_mode) if seeded.exists() else None
        artifact = json.loads(
            (project_dir / ".switchyard" / "porter.project.json").read_text(encoding="utf-8")
        )
        chown_calls = _fd_chown_calls(runner)

    assert outcome == 0
    assert seeded_text == SEED_TOKEN_TEXT
    assert seeded_mode == 0o600
    assert chown_calls, "nothing was assigned to the owner"
    for call in chown_calls:
        assert call[:2] == ["chown", f"{OWNER_USER}:{OWNER_USER}"]
        assert re.fullmatch(r"/proc/\d+/fd/\d+", call[2]), call[2]
    # No privileged command is handed the whole owner-controlled path.
    assert not any(
        c[:1] == ["install"] and "antigravity-cli" in " ".join(c) for c in runner.calls
    )
    assert artifact["project"]["capability_grants"]["agy_credential_source"] == SEED_SOURCE_USER
    assert f"seeded agy credential for otto-agent from {SEED_SOURCE_USER}" in output
    # The shared-account blast radius is stated where the operator will see it.
    assert "every role pane of this project shares that one account" in output
    # The token's contents never reach stdout.
    assert "test-refresh-secret" not in output


def test_provision_with_no_token_anywhere_finishes_without_seeding() -> None:
    with tempfile.TemporaryDirectory(prefix="pgu-agy-seed.") as tmp:
        tmp_path = Path(tmp)
        outcome, runner, output, home_base, project_dir = _provision(tmp_path, agy_credential_source=None)
        seeded_exists = _seeded_token_path(home_base).exists()
        artifact = json.loads(
            (project_dir / ".switchyard" / "porter.project.json").read_text(encoding="utf-8")
        )

    assert outcome == 0
    assert not seeded_exists
    assert not _fd_chown_calls(runner)
    assert artifact["project"]["capability_grants"]["agy_credential_source"] == ""
    assert artifact["project"]["capability_grants"]["agy_credential_source_origin"] == "unset"
    assert "seeded agy credential" not in output
    assert "sudo switchyard agy-credential seed porter" in output


def test_missing_source_is_rejected_before_any_provisioning_mutation() -> None:
    """A bad source must not leave a half-provisioned project that cannot be retried.

    Seeding refuses to touch an existing owner user, so if provisioning created the owner
    before noticing the bad source, the retry could never reach the requested end state.
    """
    with tempfile.TemporaryDirectory(prefix="pgu-agy-seed.") as tmp:
        tmp_path = Path(tmp)
        # Deliberately do not create the source token.
        outcome, runner, _output, home_base, project_dir = _provision(
            tmp_path, agy_credential_source=SEED_SOURCE_USER
        )
        seeded_exists = _seeded_token_path(home_base).exists()
        project_dir_exists = project_dir.exists()
        mutations = _mutated(runner)

    assert isinstance(outcome, SystemExit)
    message = str(outcome)
    assert f"agy credential seeding was requested from {SEED_SOURCE_USER!r}" in message
    assert "keyring" in message
    assert "--no-agy-credential" in message
    assert not seeded_exists
    assert not project_dir_exists
    assert mutations == [], f"provisioning mutated the machine before validating: {mutations}"


def test_symlinked_source_token_is_refused() -> None:
    """The source home is unprivileged, so a link out of it must not be followed."""
    with tempfile.TemporaryDirectory(prefix="pgu-agy-seed.") as tmp:
        tmp_path = Path(tmp)
        home_base = tmp_path / "home"
        secret = tmp_path / "root-only-secret"
        secret.write_text("root-readable-secret\n", encoding="utf-8")
        token = _source_token_path(home_base)
        token.parent.mkdir(parents=True, exist_ok=True)
        token.symlink_to(secret)
        outcome, runner, _output, home_base, _project_dir = _provision(
            tmp_path, agy_credential_source=SEED_SOURCE_USER
        )
        seeded_exists = _seeded_token_path(home_base).exists()
        mutations = _mutated(runner)

    assert isinstance(outcome, SystemExit)
    assert "is a symlink" in str(outcome)
    assert "will not follow a link out of it" in str(outcome)
    assert not seeded_exists
    assert mutations == []


def test_non_regular_source_token_is_refused() -> None:
    with tempfile.TemporaryDirectory(prefix="pgu-agy-seed.") as tmp:
        tmp_path = Path(tmp)
        token = _source_token_path(tmp_path / "home")
        token.mkdir(parents=True, exist_ok=True)
        outcome, runner, _output, _home_base, _project_dir = _provision(
            tmp_path, agy_credential_source=SEED_SOURCE_USER
        )

    assert isinstance(outcome, SystemExit)
    assert "is not a regular file" in str(outcome)
    assert _mutated(runner) == []


def test_source_token_not_owned_by_source_user_is_refused() -> None:
    """Uses 'root' as the source: a real passwd entry whose uid the test file cannot match."""
    with tempfile.TemporaryDirectory(prefix="pgu-agy-seed.") as tmp:
        tmp_path = Path(tmp)
        _seed_source_token(tmp_path / "home", user="root")
        outcome, runner, _output, _home_base, _project_dir = _provision(
            tmp_path, agy_credential_source="root"
        )

    assert isinstance(outcome, SystemExit)
    message = str(outcome)
    assert "is owned by uid" in message
    assert "refusing to copy a token that user does not own" in message
    assert _mutated(runner) == []


def test_source_user_absent_from_passwd_is_refused() -> None:
    """Fails closed: with no uid to compare against there is no owner boundary at all.

    A deleted or mistyped account whose stale home survives must not be accepted on the
    strength of the token filename.
    """
    try:
        pwd.getpwnam(ABSENT_SOURCE_USER)
        raise AssertionError(f"{ABSENT_SOURCE_USER} unexpectedly exists; pick another name")
    except KeyError:
        pass

    with tempfile.TemporaryDirectory(prefix="pgu-agy-seed.") as tmp:
        tmp_path = Path(tmp)
        # A perfectly well-formed regular token, owned by whoever runs the tests.
        _seed_source_token(tmp_path / "home", user=ABSENT_SOURCE_USER)
        outcome, runner, _output, home_base, _project_dir = _provision(
            tmp_path, agy_credential_source=ABSENT_SOURCE_USER
        )
        seeded_exists = _seeded_token_path(home_base).exists()

    assert isinstance(outcome, SystemExit)
    message = str(outcome)
    assert f"agy_credential_source {ABSENT_SOURCE_USER!r} is not a user on this machine" in message
    assert "only from an existing account that owns it" in message
    assert not seeded_exists
    assert _mutated(runner) == []


def test_failed_ownership_assignment_rolls_back_the_partial_token() -> None:
    """A token of unverified ownership must not survive: it would read as already
    present on the retry and suppress the seed that fixes it."""
    with tempfile.TemporaryDirectory(prefix="pgu-agy-seed.") as tmp:
        tmp_path = Path(tmp)
        _seed_source_token(tmp_path / "home")
        outcome, _runner, _output, home_base, _project_dir = _provision(
            tmp_path,
            agy_credential_source=SEED_SOURCE_USER,
            failing_chown_kind="file",
        )
        leftover = _seeded_token_path(home_base).exists()

    assert isinstance(outcome, SystemExit)
    assert "failed to assign" in str(outcome)
    assert not leftover


def test_failed_seed_leaves_the_credential_absent_for_the_retry() -> None:
    """After a failed seed the state a retry starts from must be 'absent', not 'installed'.

    Paired with test_existing_owner_with_absent_credential_is_seeded below, this is the
    retry invariant: the failure rolls back to absent, and absent-plus-existing-owner
    seeds. The two are asserted separately because a single end-to-end retry is not
    reproducible here -- _existing_project_path_is_usable is a real uid check against the
    project directory the first attempt left behind, and the fixture's owner user is not
    a real account, so the second run is refused before it reaches the seeding decision.
    """
    with tempfile.TemporaryDirectory(prefix="pgu-agy-seed.") as tmp:
        tmp_path = Path(tmp)
        _seed_source_token(tmp_path / "home")
        outcome, _runner, _output, home_base, _project_dir = _provision(
            tmp_path,
            agy_credential_source=SEED_SOURCE_USER,
            failing_chown_kind="file",
        )
        state = team_launcher._agy_credential_state("otto-agent", home_base)

    assert isinstance(outcome, SystemExit)
    assert state == team_launcher.AGY_CREDENTIAL_ABSENT


def test_existing_owner_with_absent_credential_is_seeded() -> None:
    """The state a retry resumes from: owner already exists, credential not installed."""
    with tempfile.TemporaryDirectory(prefix="pgu-agy-seed.") as tmp:
        tmp_path = Path(tmp)
        _seed_source_token(tmp_path / "home")
        outcome, runner, output, home_base, project_dir = _provision(
            tmp_path, agy_credential_source=SEED_SOURCE_USER, owner_exists=True
        )
        seeded = _seeded_token_path(home_base)
        seeded_text = seeded.read_text(encoding="utf-8") if seeded.exists() else ""
        artifact = json.loads(
            (project_dir / ".switchyard" / "porter.project.json").read_text(encoding="utf-8")
        )
        chown_calls = _fd_chown_calls(runner)

    assert outcome == 0
    assert seeded_text == SEED_TOKEN_TEXT
    assert chown_calls, "an existing owner without a credential must be seeded, not skipped"
    assert artifact["project"]["capability_grants"]["agy_credential_source"] == SEED_SOURCE_USER
    assert f"seeded agy credential for otto-agent from {SEED_SOURCE_USER}" in output


def test_existing_owner_without_reuse_consent_never_reaches_seeding() -> None:
    """Consent to reuse an existing owner is enforced upstream, before the seeding step."""
    with tempfile.TemporaryDirectory(prefix="pgu-agy-seed.") as tmp:
        tmp_path = Path(tmp)
        _seed_source_token(tmp_path / "home")
        outcome, runner, _output, home_base, _project_dir = _provision(
            tmp_path,
            agy_credential_source=SEED_SOURCE_USER,
            owner_exists=True,
            allow_existing_owner_user=False,
        )
        seeded_exists = _seeded_token_path(home_base).exists()

    assert isinstance(outcome, SystemExit)
    assert "cancelled" in str(outcome)
    assert not seeded_exists
    assert _mutated(runner) == []


def _write_target(home_base: Path, *, text: str = "existing\n", mode: int = 0o600) -> Path:
    target = _seeded_token_path(home_base)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    target.chmod(mode)
    return target


def test_target_owned_by_another_user_is_refused_not_reported_installed() -> None:
    """A 0600 token the pane owner cannot read must never count as installed.

    Otherwise provisioning completes and records a credential source while agy login
    still cannot succeed, which is this ticket's own bug. The owner user here is real and
    its uid differs from the test runner's, so the mismatch is genuine rather than staged.
    """
    assert pwd.getpwnam(OWNER_USER).pw_uid != os.getuid(), "fixture needs a real uid mismatch"

    with tempfile.TemporaryDirectory(prefix="pgu-agy-seed.") as tmp:
        tmp_path = Path(tmp)
        home_base = tmp_path / "home"
        _seed_source_token(home_base)
        _write_target(home_base, text="owned-by-someone-else\n", mode=0o600)

        outcome, runner, _output, home_base, _project_dir = _provision(
            tmp_path, agy_credential_source=SEED_SOURCE_USER, owner_exists=True
        )
        preserved = _seeded_token_path(home_base).read_text(encoding="utf-8")

    assert isinstance(outcome, SystemExit)
    message = str(outcome)
    assert f"is not a 0600 regular file owned by {OWNER_USER}" in message
    assert "agy could not read it" in message
    assert not _fd_chown_calls(runner)
    # Refused, not silently repaired or overwritten.
    assert preserved == "owned-by-someone-else\n"


def _external_dir(tmp_path: Path) -> Path:
    escape = tmp_path / "outside-the-home"
    escape.mkdir()
    os.chmod(escape, 0o755)
    return escape


def _assert_untouched(escape: Path, before: os.stat_result) -> None:
    after = escape.stat()
    assert sorted(x.name for x in escape.iterdir()) == [], "something was written outside the home"
    assert stat_module.S_IMODE(after.st_mode) == stat_module.S_IMODE(before.st_mode), (
        f"external directory mode changed {oct(before.st_mode)} -> {oct(after.st_mode)}"
    )
    assert (after.st_uid, after.st_gid) == (before.st_uid, before.st_gid)


def test_planted_intermediate_directory_symlink_leaves_target_untouched() -> None:
    """install(1) would follow this and chmod/chown the target; the anchored walk must not.

    Driven through a whole provision, since .gemini is the first owner-controlled
    component and needs no owner-owned parent to reach.
    """
    with tempfile.TemporaryDirectory(prefix="pgu-agy-seed.") as tmp:
        tmp_path = Path(tmp)
        escape = _external_dir(tmp_path)
        before = escape.stat()
        home_base = tmp_path / "home"
        _seed_source_token(home_base)
        planted = home_base / OWNER_USER / ".gemini"
        planted.parent.mkdir(parents=True, exist_ok=True)
        planted.symlink_to(escape, target_is_directory=True)

        outcome, runner, _output, _home_base, _project_dir = _provision(
            tmp_path, agy_credential_source=SEED_SOURCE_USER, owner_exists=True
        )
        _assert_untouched(escape, before)
        still_symlink = planted.is_symlink()

    assert isinstance(outcome, SystemExit)
    assert "replaced path component" in str(outcome)
    assert still_symlink, "fixture did not actually plant the symlink"
    assert not _fd_chown_calls(runner)


def test_planted_final_directory_symlink_leaves_target_untouched() -> None:
    """Reaching the final component needs an owner-traversable parent.

    Only the test runner's own uid can own a directory this harness creates, so the
    helper is driven directly with the runner as the owner rather than staging ownership
    the harness cannot actually produce.
    """
    runner_user = team_launcher.current_user_name()
    with tempfile.TemporaryDirectory(prefix="pgu-agy-dir.") as tmp:
        tmp_path = Path(tmp)
        escape = _external_dir(tmp_path)
        before = escape.stat()
        home_base = tmp_path / "home"
        gemini = home_base / runner_user / ".gemini"
        gemini.mkdir(parents=True, mode=0o700)
        os.chmod(gemini, 0o700)
        planted = gemini / "antigravity-cli"
        planted.symlink_to(escape, target_is_directory=True)

        try:
            team_launcher._open_owner_credential_dir(
                runner_user, home_base, runner=_DirRunner()
            )
            raise AssertionError("expected refusal for a planted final-component symlink")
        except SystemExit as exc:
            message = str(exc)
        _assert_untouched(escape, before)
        still_symlink = planted.is_symlink()

    assert "replaced path component" in message
    assert still_symlink, "fixture did not actually plant the symlink"


def test_no_privileged_command_is_given_the_whole_credential_path() -> None:
    """The primitive audit reproduced: install -d on a symlinked path mutates its target."""
    with tempfile.TemporaryDirectory(prefix="pgu-agy-seed.") as tmp:
        tmp_path = Path(tmp)
        _seed_source_token(tmp_path / "home")
        outcome, runner, _output, _home_base, _project_dir = _provision(
            tmp_path, agy_credential_source=SEED_SOURCE_USER
        )
        offending = [
            call
            for call in runner.calls
            if call[:1] == ["install"] and ".gemini" in " ".join(call)
        ]

    assert outcome == 0
    assert offending == [], f"a privileged command was handed the owner-controlled path: {offending}"


def test_world_readable_existing_target_is_refused() -> None:
    with tempfile.TemporaryDirectory(prefix="pgu-agy-seed.") as tmp:
        tmp_path = Path(tmp)
        home_base = tmp_path / "home"
        _seed_source_token(home_base)
        _write_target(home_base, mode=0o644)

        outcome, runner, _output, _home_base, _project_dir = _provision(
            tmp_path, agy_credential_source=SEED_SOURCE_USER, owner_exists=True
        )

    assert isinstance(outcome, SystemExit)
    assert "is not a 0600 regular file owned by" in str(outcome)
    assert not _fd_chown_calls(runner)


def test_credential_state_requires_a_private_file_owned_by_the_owner() -> None:
    """Unit coverage for the installed/absent/unusable classification.

    The 'installed' verdict is asserted here rather than through a full provision: it
    needs a target owned by the project owner, and the harness can only create files
    owned by the test runner, so the owner has to be the runner itself -- which cannot
    also be the credential source, since seeding from the owner is refused.
    """
    state = team_launcher._agy_credential_state
    runner_user = team_launcher.current_user_name()

    with tempfile.TemporaryDirectory(prefix="pgu-agy-state.") as tmp:
        home_base = Path(tmp) / "home"
        target = home_base / runner_user / ".gemini" / "antigravity-cli" / TOKEN_NAME

        assert state(runner_user, home_base) == team_launcher.AGY_CREDENTIAL_ABSENT

        target.parent.mkdir(parents=True)
        target.write_text("token\n", encoding="utf-8")
        target.chmod(0o600)
        assert state(runner_user, home_base) == team_launcher.AGY_CREDENTIAL_INSTALLED

        # Same file, a different real owner: audit's reproduction.
        assert state(OWNER_USER, home_base.parent / "home") == team_launcher.AGY_CREDENTIAL_ABSENT
        other_base = Path(tmp) / "other"
        other_target = other_base / OWNER_USER / ".gemini" / "antigravity-cli" / TOKEN_NAME
        other_target.parent.mkdir(parents=True)
        other_target.write_text("token\n", encoding="utf-8")
        other_target.chmod(0o600)
        assert state(OWNER_USER, other_base) == team_launcher.AGY_CREDENTIAL_UNUSABLE

        target.chmod(0o644)
        assert state(runner_user, home_base) == team_launcher.AGY_CREDENTIAL_UNUSABLE
        target.chmod(0o600)

        # An owner with no passwd entry gives nothing to compare against, so it fails closed.
        absent_base = Path(tmp) / "absent"
        absent_target = absent_base / ABSENT_SOURCE_USER / ".gemini" / "antigravity-cli" / TOKEN_NAME
        absent_target.parent.mkdir(parents=True)
        absent_target.write_text("token\n", encoding="utf-8")
        absent_target.chmod(0o600)
        assert state(ABSENT_SOURCE_USER, absent_base) == team_launcher.AGY_CREDENTIAL_UNUSABLE


def test_failed_directory_ownership_aborts_before_copying() -> None:
    with tempfile.TemporaryDirectory(prefix="pgu-agy-seed.") as tmp:
        tmp_path = Path(tmp)
        _seed_source_token(tmp_path / "home")
        outcome, _runner, _output, home_base, _project_dir = _provision(
            tmp_path,
            agy_credential_source=SEED_SOURCE_USER,
            failing_chown_kind="dir",
        )
        seeded_exists = _seeded_token_path(home_base).exists()
        leftover = (home_base / OWNER_USER / ".gemini").exists()

    assert isinstance(outcome, SystemExit)
    assert "failed to assign" in str(outcome)
    assert not seeded_exists
    # A directory whose ownership was never established must not survive: the retry
    # would find it existing and, without rollback, seed a token beneath it.
    assert not leftover


def test_source_user_must_be_a_plain_user_name() -> None:
    with tempfile.TemporaryDirectory(prefix="pgu-agy-seed.") as tmp:
        tmp_path = Path(tmp)
        outcome, runner, _output, _home_base, _project_dir = _provision(
            tmp_path, agy_credential_source="../../etc"
        )

    assert isinstance(outcome, SystemExit)
    assert "must be a plain Unix user name" in str(outcome)
    assert _mutated(runner) == []


def test_artifact_rejects_traversal_in_agy_credential_source() -> None:
    try:
        team_launcher._artifact_capability_grants(
            {"agy_credential_source": "../../etc"}, path=Path("artifact.json")
        )
        raise AssertionError("expected traversal rejection")
    except SystemExit as exc:
        message = str(exc)

    assert "capability_grants.agy_credential_source" in message
    assert "must be a plain Unix user name" in message


def test_artifact_rejects_non_string_agy_credential_source() -> None:
    try:
        team_launcher._artifact_capability_grants({"agy_credential_source": 7}, path=Path("artifact.json"))
        raise AssertionError("expected type rejection")
    except SystemExit as exc:
        message = str(exc)

    assert "capability_grants.agy_credential_source" in message
    assert "must be a JSON string" in message


def test_artifact_defaults_agy_credential_source_to_disabled() -> None:
    grants = team_launcher._artifact_capability_grants(None, path=Path("artifact.json"))
    assert grants["agy_credential_source"] == ""


def _artifact_grants(project_dir: Path) -> dict:
    raw = json.loads((project_dir / ".switchyard" / "porter.project.json").read_text(encoding="utf-8"))
    return raw["project"]["capability_grants"]


def test_recorded_host_source_is_used_without_a_per_project_flag() -> None:
    """The point of the host setting: no ceremony on each provision."""
    with tempfile.TemporaryDirectory(prefix="pgu-agy-seed.") as tmp:
        tmp_path = Path(tmp)
        _seed_source_token(tmp_path / "home")
        team_launcher.write_host_agy_credential_source(
            SEED_SOURCE_USER, settings_path=_host_setting_path(tmp_path)
        )

        outcome, runner, output, home_base, project_dir = _provision(
            tmp_path, agy_credential_source=None
        )
        seeded = _seeded_token_path(home_base)
        seeded_text = seeded.read_text(encoding="utf-8") if seeded.exists() else ""
        grants = _artifact_grants(project_dir)

    assert outcome == 0
    assert seeded_text == SEED_TOKEN_TEXT
    assert _fd_chown_calls(runner)
    assert grants["agy_credential_source"] == SEED_SOURCE_USER
    assert grants["agy_credential_source_origin"] == "host_default"
    assert f"seeded agy credential for {OWNER_USER} from {SEED_SOURCE_USER}" in output


def test_per_project_flag_overrides_the_host_source_and_is_recorded_as_such() -> None:
    with tempfile.TemporaryDirectory(prefix="pgu-agy-seed.") as tmp:
        tmp_path = Path(tmp)
        _seed_source_token(tmp_path / "home")
        team_launcher.write_host_agy_credential_source(
            "root", settings_path=_host_setting_path(tmp_path)
        )

        outcome, _runner, _output, _home_base, project_dir = _provision(
            tmp_path, agy_credential_source=SEED_SOURCE_USER
        )
        grants = _artifact_grants(project_dir)

    assert outcome == 0
    assert grants["agy_credential_source"] == SEED_SOURCE_USER
    assert grants["agy_credential_source_origin"] == "project_override"


def test_opt_out_ignores_the_host_source_and_seeds_nothing() -> None:
    with tempfile.TemporaryDirectory(prefix="pgu-agy-seed.") as tmp:
        tmp_path = Path(tmp)
        _seed_source_token(tmp_path / "home")
        team_launcher.write_host_agy_credential_source(
            SEED_SOURCE_USER, settings_path=_host_setting_path(tmp_path)
        )

        outcome, runner, output, home_base, project_dir = _provision(
            tmp_path, agy_credential_source=None, no_agy_credential=True
        )
        seeded_exists = _seeded_token_path(home_base).exists()
        grants = _artifact_grants(project_dir)

    assert outcome == 0
    assert not seeded_exists
    assert not _fd_chown_calls(runner)
    assert grants["agy_credential_source"] == ""
    assert grants["agy_credential_source_origin"] == "opt_out"
    assert "seeded agy credential" not in output


def test_auto_copies_from_invoking_user_without_asking_in_both_modes() -> None:
    """When no recorded source has a token, switchyard new copies from the invoking user without asking."""
    for yes in (True, False):
        with tempfile.TemporaryDirectory(prefix="pgu-agy-seed.") as tmp:
            tmp_path = Path(tmp)
            _seed_source_token(tmp_path / "home")
            setting = _host_setting_path(tmp_path)
            # Record a host preference whose account has no token file (e.g. desktop keyring only).
            team_launcher.write_host_agy_credential_source("nobody", settings_path=setting)

            with _invoking_human(SEED_SOURCE_USER):
                outcome, _runner, output, home_base, project_dir = _provision(
                    tmp_path, agy_credential_source=None, yes=yes, answers={"Proceed": "y"}
                )
            seeded_exists = _seeded_token_path(home_base).exists()
            grants = _artifact_grants(project_dir) if outcome == 0 else {}

        assert outcome == 0, output[-400:]
        assert seeded_exists
        assert grants.get("agy_credential_source") == SEED_SOURCE_USER
        assert grants.get("agy_credential_source_origin") == "host_default"
        assert f"copying agy sign-in from {SEED_SOURCE_USER}" in output
        assert "Record " not in output


def _write_registered_project(
    registry_dir: Path, cfg_dir: Path, slug: str, run_as_user: str, *, broken: bool = False, role_user: str = "", name: str = ""
) -> Path:
    cfg_dir.mkdir(parents=True, exist_ok=True)
    registry_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = cfg_dir / f"{slug}.json"
    if broken:
        payload: dict[str, object] = {"project": slug, "run_as_user": run_as_user, "roles": [{"role": "main", "slot": []}]}
    else:
        main_role: dict[str, object] = {"role": "main", "cli": "agy", "slot": 2}
        if role_user:
            main_role["run_as_user"] = role_user
        payload = {
            "project": slug,
            "run_as_user": run_as_user,
            "repository": str(cfg_dir / f"{slug}-repo"),
            "roles": [{"role": "director", "cli": "claude", "slot": 1}, main_role],
        }
    cfg_path.write_text(json.dumps(payload), encoding="utf-8")
    reg_path = registry_dir / f"{slug}.json"
    reg_path.write_text(
        json.dumps(
            {
                "schema": team_launcher.SWITCHYARD_REGISTRY_SCHEMA,
                "slug": slug,
                "name": name or slug,
                "config_path": str(cfg_path),
            }
        ),
        encoding="utf-8",
    )
    return cfg_path


def test_real_registry_priority_broken_configs_artifacts_empty_and_seed_later() -> None:
    """Real registry & configs: priority, broken configs, unregistered pgu, empty file, artifacts, seed."""
    with tempfile.TemporaryDirectory(prefix="pgu-agy-real.") as tmp:
        tmp_path = Path(tmp)
        home_base = tmp_path / "home"
        reg_dir = tmp_path / "registry"
        cfg_dir = tmp_path / "configs"
        setting = _host_setting_path(tmp_path)

        # Unregistered config (like shipped pgu.json, with valid roles) must never be used.
        unreg_dir = tmp_path / "unreg"
        unreg_dir.mkdir()
        (unreg_dir / "pgu.json").write_text(json.dumps({
            "project": "pgu", "run_as_user": "agent", "repository": str(unreg_dir / "repo"),
            "roles": [{"role": "director", "cli": "claude", "slot": 1}],
        }), encoding="utf-8")
        _seed_source_token(home_base, user="agent", text="agent-token\n")

        # Registered broken project (TypeError on slot=[]) must be skipped, not crash.
        _write_registered_project(reg_dir, cfg_dir, "broken", "proj-broken", broken=True)
        _write_registered_project(reg_dir, cfg_dir, "oldp", "proj-old", role_user="proj-role")
        _write_registered_project(reg_dir, cfg_dir, "newp", "proj-new")

        older = _seed_source_token(home_base, user="proj-old", text="older-token\n")
        newer = _seed_source_token(home_base, user="proj-new", text="newer-token\n")
        role_tok = _seed_source_token(home_base, user="proj-role", text="role-token\n")
        stranger = _seed_source_token(home_base, user="stranger", text="stranger-token\n")
        empty_inv = _seed_source_token(home_base, user="invoking-empty", text="")
        os.chmod(empty_inv, 0o600)
        _seed_source_token(home_base, user="root", text="root-token\n")
        _seed_source_token(home_base, user=OWNER_USER, text="owner-token\n")
        os.utime(older, (1_700_000_000, 1_700_000_000))
        os.utime(role_tok, (1_750_000_000, 1_750_000_000))
        os.utime(newer, (1_800_000_000, 1_800_000_000))
        os.utime(stranger, (1_900_000_000, 1_900_000_000))
        assert empty_inv.stat().st_size == 0

        uid_map = {
            u: os.getuid()
            for u in ("recorded-ok", "invoking-ok", "invoking-empty", "proj-old", "proj-new", "proj-role", "stranger", "agent", "root", OWNER_USER)
        }
        team_launcher.write_host_agy_credential_source("recorded-empty", settings_path=setting)
        lines: list[str] = []
        with (
            patch.object(team_launcher, "_uid_for_user", side_effect=lambda u: uid_map.get(u)),
            patch.object(team_launcher, "default_gui_user", return_value="invoking-empty"),
        ):
            # 1. Empty invoking file + broken project + unregistered agent -> picks newest registered project and prints line.
            got = team_launcher._resolve_agy_credential_source(
                override=None, opt_out=False, artifact_value="", home_base=home_base, settings_path=setting,
                yes=True, input_func=lambda _p: "", print_func=lines.append, owner_user=OWNER_USER,
                config_dir=unreg_dir, registry_dir=reg_dir, project_slug="aaa",
            )
            got2 = team_launcher._resolve_agy_credential_source(
                override=None, opt_out=False, artifact_value="", home_base=home_base, settings_path=setting,
                yes=True, input_func=lambda _p: "", print_func=lines.append, owner_user=OWNER_USER,
                config_dir=unreg_dir, registry_dir=reg_dir, project_slug="aaa",
            )
            assert got == ("proj-new", "host_default") and got2 == got
            assert any("copying agy sign-in from proj-new" in line for line in lines)

            # 2. Recorded source preferred over invoking user when both have tokens, and prints line.
            _seed_source_token(home_base, user="recorded-ok", text="rec-token\n")
            _seed_source_token(home_base, user="invoking-ok", text="inv-token\n")
            team_launcher.write_host_agy_credential_source("recorded-ok", settings_path=setting)
            rec_lines: list[str] = []
            with patch.object(team_launcher, "default_gui_user", return_value="invoking-ok"):
                assert team_launcher._resolve_agy_credential_source(
                    override=None, opt_out=False, artifact_value="", home_base=home_base, settings_path=setting,
                    yes=True, input_func=lambda _p: "", print_func=rec_lines.append, owner_user=OWNER_USER,
                    registry_dir=reg_dir, project_slug="aaa",
                ) == ("recorded-ok", "host_default")
            assert any("copying agy sign-in from recorded-ok" in line for line in rec_lines)

            # 3. root and owner_user are never picked even if recorded.
            for forbidden in ("root", OWNER_USER):
                team_launcher.write_host_agy_credential_source(forbidden, settings_path=setting)
                assert team_launcher._resolve_agy_credential_source(
                    override=None, opt_out=False, artifact_value="", home_base=home_base, settings_path=setting,
                    yes=True, input_func=lambda _p: "", print_func=lines.append, owner_user=OWNER_USER,
                    registry_dir=reg_dir, project_slug="aaa",
                ) == ("proj-new", "host_default")

            # 4. Artifact origins: opt_out copies nothing; host_default never uses a stranger; project_override stays exact.
            assert team_launcher._resolve_agy_credential_source(
                override=None, opt_out=False, artifact_value="", artifact_origin="opt_out",
                home_base=home_base, settings_path=setting, yes=True, input_func=lambda _p: "",
                print_func=lines.append, owner_user=OWNER_USER, registry_dir=reg_dir, project_slug="aaa",
            ) == ("", "opt_out")
            assert team_launcher._resolve_agy_credential_source(
                override=None, opt_out=False, artifact_value="stranger", artifact_origin="host_default",
                home_base=home_base, settings_path=setting, yes=True, input_func=lambda _p: "",
                print_func=lines.append, owner_user=OWNER_USER, registry_dir=reg_dir, project_slug="aaa",
            ) == ("proj-new", "host_default")
            assert team_launcher._resolve_agy_credential_source(
                override=None, opt_out=False, artifact_value="gone-user", artifact_origin="project_override",
                home_base=home_base, settings_path=setting, yes=True, input_func=lambda _p: "",
                print_func=lines.append, owner_user=OWNER_USER, registry_dir=reg_dir, project_slug="aaa",
            ) == ("gone-user", "project_override")

            # 5. Role-only account (proj-role) is discovered when proj-new has no token; removing all leaves unset.
            newer.unlink()
            assert team_launcher._resolve_agy_credential_source(
                override=None, opt_out=False, artifact_value="", home_base=home_base, settings_path=setting,
                yes=True, input_func=lambda _p: "", print_func=lines.append, owner_user=OWNER_USER,
                registry_dir=reg_dir, project_slug="aaa",
            ) == ("proj-role", "host_default")
            older.unlink()
            role_tok.unlink()
            no_lines: list[str] = []
            assert team_launcher._resolve_agy_credential_source(
                override=None, opt_out=False, artifact_value="", home_base=home_base, settings_path=setting,
                yes=True, input_func=lambda _p: "", print_func=no_lines.append, owner_user=OWNER_USER,
                config_dir=unreg_dir, registry_dir=reg_dir, project_slug="aaa",
            ) == ("", "unset")
            assert any("sudo switchyard agy-credential seed aaa" in line for line in no_lines)

            # 6. `agy-credential seed` refuses unregistered project (pgu), rejects empty target token, and auto-seeds without USER.
            try:
                team_launcher.switchyard_agy_credential_command(
                    "seed", project="pgu", settings_path=setting, home_base=home_base,
                    config_dir=unreg_dir, registry_dir=reg_dir, runner=_DirRunner(), print_func=lines.append,
                )
                raise AssertionError("expected refusal for unregistered project")
            except SystemExit as exc:
                assert "not registered" in str(exc)
            # Ambiguous selector (slug bb vs name bb on slug aa) must be refused.
            amb_reg = tmp_path / "amb-reg"
            _write_registered_project(amb_reg, cfg_dir, "aa", "proj-old", name="bb")
            _write_registered_project(amb_reg, cfg_dir, "bb", "proj-new", name="Bee")
            try:
                team_launcher.switchyard_agy_credential_command(
                    "seed", project="bb", settings_path=setting, home_base=home_base,
                    registry_dir=amb_reg, runner=_DirRunner(), print_func=lines.append,
                )
                raise AssertionError("expected refusal for ambiguous selector")
            except SystemExit as exc:
                assert "ambiguous" in str(exc)
            assert team_launcher._agy_credential_state("invoking-empty", home_base) == team_launcher.AGY_CREDENTIAL_UNUSABLE
            setting.unlink()
            (home_base / "proj-old").mkdir(parents=True, exist_ok=True)
            with patch.object(team_launcher, "default_gui_user", return_value="invoking-ok"):
                rc = team_launcher.switchyard_agy_credential_command(
                    "seed", project="oldp", settings_path=setting, home_base=home_base,
                    registry_dir=reg_dir, runner=_DirRunner(), print_func=lines.append,
                )
            assert rc == 0
            assert _source_token_path(home_base, user="proj-old").read_text(encoding="utf-8") == "inv-token\n"

            # 7. Dispatch routes `agy-credential seed PROJECT [USER]` with exact arguments.
            seen_dispatch: list[tuple[tuple[object, ...], dict[str, object]]] = []
            with patch.object(
                team_launcher,
                "switchyard_agy_credential_command",
                side_effect=lambda *a, **kw: seen_dispatch.append((a, kw)) or 0,
            ):
                team_launcher.switchyard_main(["agy-credential", "seed", "oldp"])
                team_launcher.switchyard_main(["agy-credential", "seed", "oldp", "invoking-ok"])
            assert seen_dispatch == [
                (("seed",), {"source_user": None, "project": "oldp"}),
                (("seed",), {"source_user": "invoking-ok", "project": "oldp"}),
            ]


def test_existing_owner_confirmation_states_the_shared_account() -> None:
    with tempfile.TemporaryDirectory(prefix="pgu-agy-seed.") as tmp:
        tmp_path = Path(tmp)
        _seed_source_token(tmp_path / "home")
        _outcome, _runner, output, _home_base, _project_dir = _provision(
            tmp_path, agy_credential_source=SEED_SOURCE_USER, owner_exists=True
        )

    assert f"the agy credential from {SEED_SOURCE_USER} will be installed into {OWNER_USER}" in output
    assert "every role of this project will be able to act as the Google account" in output


def test_host_setting_show_set_and_clear() -> None:
    with tempfile.TemporaryDirectory(prefix="pgu-agy-host.") as tmp:
        setting = Path(tmp) / "agy-credential.json"
        lines: list[str] = []

        team_launcher.switchyard_agy_credential_command(
            "show", settings_path=setting, print_func=lines.append
        )
        assert "no agy credential source recorded" in lines[-1]

        team_launcher.switchyard_agy_credential_command(
            "set",
            source_user=SEED_SOURCE_USER,
            settings_path=setting,
            home_base=Path(tmp) / "empty-home",
            print_func=lines.append,
        )
        assert team_launcher.read_host_agy_credential_source(setting) == SEED_SOURCE_USER
        assert any("act as the Google account" in line for line in lines)
        assert any("keyring" in line and "warning:" in line for line in lines)

        # When the token file IS present, `set` must not warn.
        ok_home = Path(tmp) / "ok-home"
        _seed_source_token(ok_home, user=SEED_SOURCE_USER)
        ok_lines: list[str] = []
        team_launcher.switchyard_agy_credential_command(
            "set",
            source_user=SEED_SOURCE_USER,
            settings_path=setting,
            home_base=ok_home,
            print_func=ok_lines.append,
        )
        assert not any("warning:" in line for line in ok_lines)

        team_launcher.switchyard_agy_credential_command(
            "show", settings_path=setting, print_func=lines.append
        )
        assert f"agy credential source: {SEED_SOURCE_USER}" in lines[-1]

        team_launcher.switchyard_agy_credential_command(
            "clear", settings_path=setting, print_func=lines.append
        )
        assert not setting.exists()
        assert team_launcher.read_host_agy_credential_source(setting) == ""

        try:
            team_launcher.switchyard_agy_credential_command(
                "set", source_user=ABSENT_SOURCE_USER, settings_path=setting, print_func=lines.append
            )
            raise AssertionError("expected refusal for a non-existent user")
        except SystemExit as exc:
            assert "is not a user on this machine" in str(exc)


class _DirRunner:
    """Minimal runner for exercising _open_owner_credential_dir directly."""

    def __init__(self, *, fail_chown: bool = False) -> None:
        self.fail_chown = fail_chown
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        self.calls.append(args)
        if args[:1] == ["chown"] and self.fail_chown:
            return subprocess.CompletedProcess(args, 1)
        return subprocess.CompletedProcess(args, 0)


def test_failed_directory_ownership_rolls_back_so_the_retry_can_succeed() -> None:
    """Audit's reproduction: fail the first descriptor chown, then run again.

    Without rollback the retry finds .gemini already there, leaves it alone, and seeds a
    token beneath a parent the pane owner cannot enter.
    """
    with tempfile.TemporaryDirectory(prefix="pgu-agy-dir.") as tmp:
        home_base = Path(tmp) / "home"
        (home_base / OWNER_USER).mkdir(parents=True)
        gemini = home_base / OWNER_USER / ".gemini"

        try:
            team_launcher._open_owner_credential_dir(
                OWNER_USER, home_base, runner=_DirRunner(fail_chown=True)
            )
            raise AssertionError("expected the failed ownership assignment to abort")
        except SystemExit as exc:
            first_message = str(exc)
        after_failure = gemini.exists()

        fd = team_launcher._open_owner_credential_dir(
            OWNER_USER, home_base, runner=_DirRunner()
        )
        os.close(fd)
        after_retry = (home_base / OWNER_USER / ".gemini" / "antigravity-cli").is_dir()

    assert "failed to assign" in first_message
    assert not after_failure, "a directory with unestablished ownership survived"
    assert after_retry


def test_existing_component_the_owner_cannot_enter_is_refused() -> None:
    """A leftover or foreign directory is proven reachable, not assumed to be."""
    assert pwd.getpwnam(OWNER_USER).pw_uid != os.getuid(), "fixture needs a real uid mismatch"

    with tempfile.TemporaryDirectory(prefix="pgu-agy-dir.") as tmp:
        home_base = Path(tmp) / "home"
        (home_base / OWNER_USER).mkdir(parents=True)
        # Owned by the test runner, not by the project owner: exactly the state a failed
        # ownership assignment used to leave behind.
        (home_base / OWNER_USER / ".gemini").mkdir(mode=0o700)

        try:
            team_launcher._open_owner_credential_dir(
                OWNER_USER, home_base, runner=_DirRunner()
            )
            raise AssertionError("expected refusal for an unreachable existing component")
        except SystemExit as exc:
            message = str(exc)

    assert "could not enter it" in message
    assert "agy could not read a credential below it" in message


def test_provisioning_refuses_an_unreachable_existing_credential_directory() -> None:
    with tempfile.TemporaryDirectory(prefix="pgu-agy-seed.") as tmp:
        tmp_path = Path(tmp)
        home_base = tmp_path / "home"
        _seed_source_token(home_base)
        (home_base / OWNER_USER / ".gemini").mkdir(parents=True, mode=0o700)

        outcome, runner, _output, home_base, _project_dir = _provision(
            tmp_path, agy_credential_source=SEED_SOURCE_USER, owner_exists=True
        )
        seeded_exists = _seeded_token_path(home_base).exists()

    assert isinstance(outcome, SystemExit)
    assert "could not enter it" in str(outcome)
    assert not seeded_exists


def test_owner_home_the_owner_cannot_enter_is_refused_at_helper_level() -> None:
    """Audit's reproduction: a pre-existing owner home this function never created."""
    assert pwd.getpwnam(OWNER_USER).pw_uid != os.getuid(), "fixture needs a real uid mismatch"

    with tempfile.TemporaryDirectory(prefix="pgu-agy-home.") as tmp:
        home_base = Path(tmp) / "home"
        owner_home = home_base / OWNER_USER
        owner_home.mkdir(parents=True)
        os.chmod(owner_home, 0o700)  # owned by the runner, private to it

        try:
            team_launcher._open_owner_credential_dir(
                OWNER_USER, home_base, runner=_DirRunner()
            )
            raise AssertionError("expected refusal for an unreachable owner home")
        except SystemExit as exc:
            message = str(exc)
        created_anything = (owner_home / ".gemini").exists()

    assert "could not enter it" in message
    assert "fix the home's ownership or permissions" in message
    assert not created_anything, "descendants were created below an unreachable home"


def test_owner_home_owned_by_another_user_but_traversable_is_accepted() -> None:
    """Reachability is the requirement, not ownership: a 0755 home is genuinely fine."""
    with tempfile.TemporaryDirectory(prefix="pgu-agy-home.") as tmp:
        home_base = Path(tmp) / "home"
        owner_home = home_base / OWNER_USER
        owner_home.mkdir(parents=True)
        os.chmod(owner_home, 0o755)

        fd = team_launcher._open_owner_credential_dir(
            OWNER_USER, home_base, runner=_DirRunner()
        )
        os.close(fd)
        made = (owner_home / ".gemini" / "antigravity-cli").is_dir()

    assert made


def test_provisioning_refuses_an_unreachable_owner_home() -> None:
    """End to end, with the project path outside the home so its precheck cannot mask this."""
    with tempfile.TemporaryDirectory(prefix="pgu-agy-seed.") as tmp:
        tmp_path = Path(tmp)
        home_base = tmp_path / "home"
        _seed_source_token(home_base)
        # Left for switchyard to create: pre-creating it fails the project-path
        # ownership precheck before the home is ever examined.
        external_project = tmp_path / "elsewhere" / "porter_system"

        outcome, runner, _output, home_base, _project_dir = _provision(
            tmp_path,
            agy_credential_source=SEED_SOURCE_USER,
            owner_exists=True,
            project_path=external_project,
            owner_home_mode=0o700,
        )
        seeded_exists = _seeded_token_path(home_base).exists()

    assert isinstance(outcome, SystemExit)
    assert "could not enter it" in str(outcome)
    assert not seeded_exists


def main() -> int:
    from root_tree_stand_in import pretend_root_staging
    with tempfile.TemporaryDirectory(prefix="syrd1073-stage.") as _stage_tmp, pretend_root_staging(Path(_stage_tmp)):
        run_team_launcher_tests(globals(), first=())
    print("team_launcher_agy_credential_seeding_test: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
