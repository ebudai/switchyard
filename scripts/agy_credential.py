"""Where a host's agy credential comes from, and seeding it for a project owner.

agy authenticates by browser, so an unattended project owner cannot log in by
itself. `switchyard new` automatically copies an existing agy OAuth token file
from the first known account that has a usable one (recorded host preference,
invoking user, then registered Switchyard project accounts by newest token
first), without asking or stopping when none is found. A project may override
the choice (`--agy-credential-source USER`) or opt out (`--no-agy-credential`).
`switchyard agy-credential` manages the host preference (`show`/`set`/`clear`)
and can seed an existing project later (`seed <project> [USER]`).

This module covers:
- reading and writing that setting;
- resolving which source a `switchyard new` uses;
- validating the source token without following links;
- judging the owner's own token;
- copying the token into the owner's home (`_seed_agy_credential_for_owner`)
  with the owner's ownership and private mode.

Moved out of `scripts/team_launcher.py` unchanged (SYRD-287). It stands on the
no-follow primitives and token layout constants in `scripts/role_credentials.py`,
imported by name; that module never imports this one. `team_launcher` imports
this module at its top and still exports the names callers reach there. This
module never imports `team_launcher` at its top: launcher facilities are read
from `scripts.team_launcher` when a function runs, and so are the two
owner-traversal checks, whose patches the suites apply on the launcher.
"""

from __future__ import annotations

import errno
import json
import os
import stat
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

from scripts.role_credentials import (
    AGY_CREDENTIAL_DIR_NAME,
    AGY_CREDENTIAL_TOKEN_NAME,
    _copy_fd_contents,
    _openat_no_follow,
    _openat_no_follow_keep_parent,
)


# Machine-scoped, so the operator names the account once instead of on every provision.
DEFAULT_AGY_CREDENTIAL_SETTING_PATH = Path("/etc/switchyard/agy-credential.json")


AGY_SOURCE_FROM_HOST = "host_default"


AGY_SOURCE_FROM_OVERRIDE = "project_override"


AGY_SOURCE_FROM_OPT_OUT = "opt_out"


AGY_SOURCE_UNSET = "unset"


def _agy_source_token_path(source_user: str, home_base: Path) -> Path:
    return home_base / source_user / AGY_CREDENTIAL_DIR_NAME / AGY_CREDENTIAL_TOKEN_NAME


def _open_agy_source_token(source_user: str, home_base: Path) -> int:
    """Open the opted-in source token and return a validated read-only fd.

    Opened with O_NOFOLLOW and validated by fstat on the fd rather than by stat on the
    path. Both matter: the source home is writable by an unprivileged account, so a
    path-based check would let that account swap the token for a symlink to any
    root-readable file between the check and a root-run copy. The caller closes the fd.
    """
    from scripts import team_launcher as launcher

    source_token = _agy_source_token_path(source_user, home_base)
    # Resolved before the file is touched, and never optional: without a uid to compare
    # against there is no owner boundary at all, and a deleted or mistyped account whose
    # stale home survives would be accepted on the strength of the filename alone.
    expected_uid = launcher._uid_for_user(source_user)
    if expected_uid is None:
        raise SystemExit(
            f"switchyard: agy_credential_source {source_user!r} is not a user on this machine; "
            "seeding copies a token only from an existing account that owns it"
        )
    try:
        fd = os.open(source_token, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise SystemExit(
                f"switchyard: {source_token} is a symlink; agy credential seeding copies only a "
                "regular file from the source user's own home and will not follow a link out of it"
            ) from exc
        raise SystemExit(
            f"switchyard: agy credential seeding was requested from {source_user!r}, but "
            f"{source_token} could not be read ({exc.strerror}); agy stores its sign-in in the "
            f"desktop keyring when unlocked and only writes that file as a fallback, so "
            f"{source_user} may have no token file — pass a different --agy-credential-source "
            "or --no-agy-credential"
        ) from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise SystemExit(
                f"switchyard: {source_token} is not a regular file; refusing to seed from it"
            )
        if info.st_size == 0:
            raise SystemExit(
                f"switchyard: {source_token} is empty; refusing to seed an empty agy token"
            )
        if info.st_uid != expected_uid:
            raise SystemExit(
                f"switchyard: {source_token} is owned by uid {info.st_uid}, not {source_user} "
                f"(uid {expected_uid}); refusing to copy a token that user does not own"
            )
    except BaseException:
        os.close(fd)
        raise
    return fd


def _validate_agy_credential_source(source_user: str, owner_user: str, home_base: Path) -> None:
    """Reject an unusable credential source before provisioning mutates anything.

    Called ahead of the first mutation so a bad source cannot leave a half-provisioned
    project behind: the owner user would then exist, and seeding deliberately refuses to
    touch an existing owner, so the retry could never reach the requested end state.
    """
    from scripts import team_launcher as launcher

    if not launcher._is_valid_owner_user_name(source_user):
        raise SystemExit(
            f"switchyard: agy_credential_source {source_user!r} is not a plain Unix user name"
        )
    if source_user == owner_user:
        raise SystemExit(
            f"switchyard: agy_credential_source {source_user!r} is the project owner user itself; "
            "seeding needs a different source account"
        )
    os.close(_open_agy_source_token(source_user, home_base))


AGY_CREDENTIAL_INSTALLED = "installed"


AGY_CREDENTIAL_ABSENT = "absent"


AGY_CREDENTIAL_UNUSABLE = "unusable"


def _agy_credential_state(owner_user: str, home_base: Path) -> str:
    """Whether the owner already holds a usable seeded token.

    The seeding decision is made on this, not on whether this run created the owner: a
    seed that failed after owner creation must still be completable by a retry, and a
    retry that skipped seeding would let provisioning finish and record a credential
    source that was never installed.
    """
    from scripts import team_launcher as launcher

    target = home_base / owner_user / AGY_CREDENTIAL_DIR_NAME / AGY_CREDENTIAL_TOKEN_NAME
    try:
        fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return AGY_CREDENTIAL_ABSENT
    except OSError:
        return AGY_CREDENTIAL_UNUSABLE
    try:
        info = os.fstat(fd)
    finally:
        os.close(fd)
    if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size == 0:
        return AGY_CREDENTIAL_UNUSABLE
    # Ownership is the point of the check, not a refinement of it: a 0600 token owned by
    # root or by any other account is unreadable to the pane owner, so treating it as
    # installed would complete provisioning and record a credential agy still cannot use.
    # Unresolvable owner means no uid to compare, which is not a pass.
    owner_uid = launcher._uid_for_user(owner_user)
    if owner_uid is None or info.st_uid != owner_uid:
        return AGY_CREDENTIAL_UNUSABLE
    return AGY_CREDENTIAL_INSTALLED


def _agy_token_mtime_ns(user_name: str, home_base: Path) -> int | None:
    try:
        fd = _open_agy_source_token(user_name, home_base)
    except SystemExit:
        return None
    try:
        return os.fstat(fd).st_mtime_ns
    finally:
        os.close(fd)


def _has_usable_agy_token(user_name: str, home_base: Path) -> bool:
    return _agy_token_mtime_ns(user_name, home_base) is not None


def _switchyard_project_accounts(
    *,
    registry_dir: Path | None = None,
) -> list[str]:
    from scripts import team_launcher as launcher
    from scripts.project_resolution import _registry_claims

    try:
        entries = launcher._registry_project_entries(registry_dir)
        claims = _registry_claims(registry_dir)
    except (Exception, SystemExit):
        return []
    accounts: list[str] = []
    seen: set[str] = set()
    for entry in entries:
        if entry.slug.casefold() in claims:
            continue
        try:
            config = launcher.load_project_config(entry.slug, entry.config_path)
        except (Exception, SystemExit):
            continue
        candidates = [str(getattr(config, "run_as_user", "") or "").strip()]
        for role in getattr(config, "roles", ()) or ():
            candidates.append(str(getattr(role, "run_as_user", "") or "").strip())
        for account in candidates:
            if (
                not account
                or account == "root"
                or account in seen
                or not launcher._is_valid_owner_user_name(account)
            ):
                continue
            seen.add(account)
            accounts.append(account)
    return accounts


def _resolve_agy_credential_source(
    *,
    override: str | None,
    opt_out: bool,
    artifact_value: str,
    home_base: Path,
    settings_path: Path | None,
    yes: bool,
    input_func: Callable[[str], str],
    print_func: Callable[[str], None],
    owner_user: str = "",
    config_dir: Path | None = None,
    registry_dir: Path | None = None,
    artifact_origin: str = "",
    project_slug: str = "",
) -> tuple[str, str]:
    """Decide the credential source and where the decision came from.

    Explicit `--no-agy-credential` (or an artifact with origin `opt_out`) copies
    nothing; `--agy-credential-source USER` (or an artifact with origin
    `project_override`) uses only that account (and stops later if it has no
    usable token). Otherwise the first known account with a usable token file is
    chosen without asking: the artifact's `host_default` (if any), the recorded
    host preference, the invoking user, then the accounts of this host's
    registered Switchyard projects (most recently renewed token first). When
    none has a usable token file, provisioning continues without one.
    """
    from scripts import team_launcher as launcher

    del yes, input_func, config_dir
    if opt_out:
        return "", AGY_SOURCE_FROM_OPT_OUT
    explicit = (override or "").strip()
    if explicit:
        if not launcher._is_valid_owner_user_name(explicit):
            raise SystemExit(
                f"switchyard: --agy-credential-source must be a plain Unix user name, not "
                f"{explicit!r}"
            )
        return explicit, AGY_SOURCE_FROM_OVERRIDE
    if artifact_origin == AGY_SOURCE_FROM_OPT_OUT:
        return "", AGY_SOURCE_FROM_OPT_OUT
    if artifact_value and artifact_origin in ("", AGY_SOURCE_FROM_OVERRIDE):
        return artifact_value, AGY_SOURCE_FROM_OVERRIDE

    seen: set[str] = set()

    def _is_candidate(user_name: str) -> bool:
        return (
            bool(user_name)
            and user_name != "root"
            and user_name != owner_user
            and user_name not in seen
            and launcher._is_valid_owner_user_name(user_name)
        )

    recorded = read_host_agy_credential_source(settings_path)
    if _is_candidate(recorded):
        seen.add(recorded)
        if _has_usable_agy_token(recorded, home_base):
            print_func(f"switchyard: copying agy sign-in from {recorded}")
            return recorded, AGY_SOURCE_FROM_HOST

    invoking = launcher.default_gui_user()
    if _is_candidate(invoking):
        seen.add(invoking)
        if _has_usable_agy_token(invoking, home_base):
            print_func(f"switchyard: copying agy sign-in from {invoking}")
            return invoking, AGY_SOURCE_FROM_HOST

    project_candidates: list[tuple[int, str]] = []
    for account in _switchyard_project_accounts(registry_dir=registry_dir):
        if not _is_candidate(account):
            continue
        seen.add(account)
        mtime_ns = _agy_token_mtime_ns(account, home_base)
        if mtime_ns is not None:
            project_candidates.append((mtime_ns, account))
    if project_candidates:
        project_candidates.sort(key=lambda item: (-item[0], item[1]))
        chosen = project_candidates[0][1]
        print_func(f"switchyard: copying agy sign-in from {chosen}")
        return chosen, AGY_SOURCE_FROM_HOST

    target = project_slug or "<project>"
    print_func(
        "switchyard: no agy sign-in token found; continuing without one "
        f"(add one later with `sudo switchyard agy-credential seed {target}`)"
    )
    return "", AGY_SOURCE_UNSET


def _agy_credential_setting_path(settings_path: Path | None = None) -> Path:
    return settings_path or DEFAULT_AGY_CREDENTIAL_SETTING_PATH


def read_host_agy_credential_source(settings_path: Path | None = None) -> str:
    """The account this host seeds agy credentials from, or empty when unset."""
    from scripts import team_launcher as launcher

    path = _agy_credential_setting_path(settings_path)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ""
    if not isinstance(raw, dict):
        return ""
    source = str(raw.get("source_user") or "").strip()
    if source and not launcher._is_valid_owner_user_name(source):
        raise SystemExit(
            f"switchyard: {path} records source_user {source!r}, which is not a plain Unix "
            "user name; fix or clear it with `switchyard agy-credential clear`"
        )
    return source


def write_host_agy_credential_source(
    source_user: str,
    *,
    settings_path: Path | None = None,
    confirmed_by: str = "",
) -> Path:
    from scripts import team_launcher as launcher

    path = _agy_credential_setting_path(settings_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    launcher._write_json_atomic(
        path,
        {
            "source_user": source_user,
            "confirmed_by": confirmed_by or launcher.current_user_name(),
            "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        },
    )
    return path


def switchyard_agy_credential_command(
    action: str,
    *,
    source_user: str | None = None,
    project: str | None = None,
    settings_path: Path | None = None,
    home_base: Path = Path("/home"),
    config_dir: Path | None = None,
    registry_dir: Path | None = None,
    runner: Callable[..., subprocess.CompletedProcess[Any]] | None = None,
    print_func: Callable[[str], None] = print,
) -> int:
    """show / set / clear the host-wide agy credential source, or seed an existing project."""
    from scripts import team_launcher as launcher

    path = _agy_credential_setting_path(settings_path)
    if action == "show":
        current = read_host_agy_credential_source(settings_path)
        if current:
            print_func(f"switchyard: agy credential source: {current} ({path})")
        else:
            print_func(f"switchyard: no agy credential source recorded ({path})")
        return 0
    if action == "set":
        candidate = (source_user or "").strip()
        if not launcher._is_valid_owner_user_name(candidate):
            raise SystemExit(
                f"switchyard: agy credential source must be a plain Unix user name, not "
                f"{candidate!r}"
            )
        if launcher._uid_for_user(candidate) is None:
            raise SystemExit(f"switchyard: {candidate!r} is not a user on this machine")
        write_host_agy_credential_source(candidate, settings_path=settings_path)
        print_func(f"switchyard: agy credential source set to {candidate} ({path})")
        print_func(
            f"switchyard: new projects will prefer seeding from {candidate}, so each project's role "
            "panes can act as the Google account it signed in to agy with"
        )
        if not _has_usable_agy_token(candidate, home_base):
            token_path = _agy_source_token_path(candidate, home_base)
            print_func(
                f"switchyard: warning: {candidate} has no usable agy token file at {token_path} "
                "(agy stores its sign-in in the desktop keyring when unlocked and only writes that "
                "file as a fallback); `switchyard new` will fall back to another known account "
                "that has one"
            )
        return 0
    if action == "clear":
        try:
            path.unlink()
        except FileNotFoundError:
            print_func(f"switchyard: no agy credential source recorded ({path})")
            return 0
        print_func(f"switchyard: cleared agy credential source ({path})")
        return 0
    if action == "seed":
        from scripts.project_resolution import _registry_claims

        project_ref = (project or "").strip()
        if not project_ref:
            raise SystemExit("switchyard: agy-credential seed requires a project name or slug")
        entry = launcher._resolve_switchyard_project(
            project_ref, config_dir=config_dir, registry_dir=registry_dir
        )
        claims = _registry_claims(registry_dir)
        registered_slugs = {
            e.slug.casefold()
            for e in launcher._registry_project_entries(registry_dir)
            if e.slug.casefold() not in claims
        }
        if entry.slug.casefold() not in registered_slugs:
            raise SystemExit(
                f"switchyard: project {project_ref!r} is not registered on this host; "
                "refusing to seed agy credential"
            )
        config = launcher.load_project_config(entry.slug, entry.config_path)
        owner_user = str(getattr(config, "run_as_user", "") or "").strip()
        if not owner_user:
            raise SystemExit(f"switchyard: project {entry.slug!r} has no owner account")
        credential_state = _agy_credential_state(owner_user, home_base)
        if credential_state == AGY_CREDENTIAL_INSTALLED:
            print_func(
                f"switchyard: agy credential already present for {owner_user}; leaving it in place"
            )
            return 0
        if credential_state == AGY_CREDENTIAL_UNUSABLE:
            target_path = _agy_source_token_path(owner_user, home_base)
            raise SystemExit(
                f"switchyard: {target_path} exists but is empty, or is not a 0600 regular file owned by "
                f"{owner_user}, so agy could not read it; remove it and rerun"
            )
        chosen, _origin = _resolve_agy_credential_source(
            override=source_user,
            opt_out=False,
            artifact_value="",
            home_base=home_base,
            settings_path=settings_path,
            yes=True,
            input_func=lambda _p: "",
            print_func=print_func,
            owner_user=owner_user,
            registry_dir=registry_dir,
            project_slug=entry.slug,
        )
        if not chosen:
            raise SystemExit(
                f"switchyard: no usable agy sign-in token found for {entry.slug}; "
                "sign in to agy without an unlocked keyring or pass a source user"
            )
        effective_runner = runner or (
            lambda args, **kwargs: subprocess.run(args, check=False, **kwargs)
        )
        _seed_agy_credential_for_owner(
            owner_user=owner_user,
            source_user=chosen,
            home_base=home_base,
            runner=effective_runner,
            print_func=print_func,
        )
        return 0
    raise SystemExit(f"switchyard: unknown agy-credential action {action!r}")


def _open_owner_credential_dir(
    owner_user: str,
    home_base: Path,
    *,
    runner: Callable[..., subprocess.CompletedProcess[Any]],
) -> int:
    """Create the owner's private credential directory and return a descriptor for it.

    Two things are being defended against. The owner controls this part of the tree, so
    no privileged command is handed the whole path: install(1) follows a symlink that
    names a directory and would apply mode and ownership to whatever it points at.
    Instead each component is created with mkdirat and opened with openat and O_NOFOLLOW
    relative to the descriptor above it, and everything later uses those descriptors.

    And a component that already exists is proven reachable by the owner rather than
    assumed to be, because a directory switchyard did not just create and chown may be
    left over from a failed attempt or belong to someone else entirely.
    """
    from scripts import team_launcher as launcher

    target_dir = home_base / owner_user / AGY_CREDENTIAL_DIR_NAME
    fd = os.open(home_base, os.O_RDONLY | os.O_DIRECTORY)
    try:
        # The home is usually created by useradd, but a Director-approved pre-existing
        # owner may bring one switchyard never made, so its reachability is proven here
        # rather than assumed. Everything below it is owner-controlled.
        fd = _openat_no_follow(fd, owner_user, target_dir)
        launcher._require_owner_home_traversable(fd, owner_user, home_base / owner_user)
        for component in Path(AGY_CREDENTIAL_DIR_NAME).parts:
            created = False
            try:
                os.mkdir(component, 0o700, dir_fd=fd)
                created = True
            except FileExistsError:
                pass
            except OSError as exc:
                raise SystemExit(
                    f"switchyard: failed to create {target_dir} for {owner_user} "
                    f"({exc.strerror})"
                ) from exc
            parent_fd = fd
            child_fd = _openat_no_follow_keep_parent(parent_fd, component, target_dir)
            try:
                if created:
                    os.fchmod(child_fd, 0o700)
                    own = runner(
                        ["chown", f"{owner_user}:{owner_user}", f"/proc/{os.getpid()}/fd/{child_fd}"]
                    )
                    if own.returncode != 0:
                        raise SystemExit(
                            f"switchyard: failed to assign {target_dir} to {owner_user}"
                        )
                else:
                    launcher._require_owner_traversable(child_fd, owner_user, component, target_dir)
            except BaseException:
                os.close(child_fd)
                if created:
                    # Do not leave a directory whose ownership was never established: the
                    # retry would find it existing and, without this, trust it.
                    try:
                        os.rmdir(component, dir_fd=parent_fd)
                    except OSError:
                        pass
                raise
            os.close(parent_fd)
            fd = child_fd
    except BaseException:
        os.close(fd)
        raise
    return fd


def _seed_agy_credential_for_owner(
    *,
    owner_user: str,
    source_user: str,
    home_base: Path,
    runner: Callable[..., subprocess.CompletedProcess[Any]],
    print_func: Callable[[str], None] = print,
) -> None:
    """Copy one agy OAuth token into a project owner's home if absent.

    The source is re-validated here on the fd actually copied, so this does not
    rely on any earlier precheck still being true.
    """
    _validate_agy_credential_source(source_user, owner_user, home_base)
    target_dir = home_base / owner_user / AGY_CREDENTIAL_DIR_NAME
    target_token = target_dir / AGY_CREDENTIAL_TOKEN_NAME
    dir_fd = _open_owner_credential_dir(owner_user, home_base, runner=runner)
    source_fd = _open_agy_source_token(source_user, home_base)
    created_target = False
    try:
        try:
            target_fd = os.open(
                AGY_CREDENTIAL_TOKEN_NAME,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=dir_fd,
            )
        except FileExistsError as exc:
            raise SystemExit(
                f"switchyard: {target_token} already exists; refusing to overwrite it"
            ) from exc
        except OSError as exc:
            raise SystemExit(
                f"switchyard: failed to seed agy credential into {target_token} ({exc.strerror})"
            ) from exc
        created_target = True
        try:
            os.fchmod(target_fd, 0o600)
            _copy_fd_contents(source_fd, target_fd)
            # Ownership is assigned to the open description, not to the path. Naming the
            # path again here would hand the owner a second chance to substitute a
            # different object between the copy and the chown.
            own_result = runner(
                [
                    "chown",
                    f"{owner_user}:{owner_user}",
                    f"/proc/{os.getpid()}/fd/{target_fd}",
                ]
            )
            if own_result.returncode != 0:
                raise SystemExit(f"switchyard: failed to assign {target_token} to {owner_user}")
        finally:
            os.close(target_fd)
    except BaseException:
        # Remove only the entry proven to have been created, resolved through the same
        # anchored directory rather than by walking the path again.
        if created_target:
            try:
                os.unlink(AGY_CREDENTIAL_TOKEN_NAME, dir_fd=dir_fd)
            except OSError:
                pass
        raise
    finally:
        os.close(source_fd)
        os.close(dir_fd)
    print_func(f"switchyard: seeded agy credential for {owner_user} from {source_user}")
    print_func(
        f"switchyard: {owner_user} can now act as the Google account that {source_user} signed "
        "in to agy with; every role pane of this project shares that one account"
    )
