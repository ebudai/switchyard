"""Fixture trees stood in as root's own, for suites that run a root flow as namespace or pretended root (SYRD-630).

As root, the git chokepoint runs git itself only in a tree root alone controls, proven by descriptor from `/`. A
suite's source checkout, deploy checkout or fixture release cannot be one -- under a user namespace `/` is not
root's, and a suite that only sets euid 0 runs as its own account -- though each stands in for an installed release
that is. `roots_own` says so for the trees it names and nothing else: a link in one is still refused, and every
other target is proven as on a host. The proof itself is `owner_git_root_account_test`'s.
"""

from __future__ import annotations

import contextlib
import os
from pathlib import Path


@contextlib.contextmanager
def roots_own(*trees: Path | str | None):
    from scripts import owner_git

    real = owner_git._walk_git_target
    named = [str(tree).rstrip("/") for tree in trees if tree]

    def walk(text: str) -> tuple[str, bool]:
        problem, controlled = real(text)
        if any(text == tree or text.startswith(tree + "/") for tree in named):
            return problem, not problem
        return problem, controlled

    owner_git._walk_git_target = walk
    try:
        yield
    finally:
        owner_git._walk_git_target = real


@contextlib.contextmanager
def root_alone(*trees: Path | str | None):
    """Root writes by path only into a directory nobody but root can change (SYRD-759); a suite's temporary tree,
    owned by the account running it, stands in for one root made, for the trees named and nothing else (SYRD-808)."""
    from scripts import owner_writes

    real = owner_writes.root_alone_directory
    named = [str(tree).rstrip("/") for tree in trees if tree]

    def judged(path: Path) -> str:
        text = str(path)
        if any(text == tree or text.startswith(tree + "/") for tree in named):
            return ""
        return real(path)

    owner_writes.root_alone_directory = judged
    try:
        yield
    finally:
        owner_writes.root_alone_directory = real


@contextlib.contextmanager
def pretend_root_staging(tmp_root: Path):
    """Stand in for root staging under a non-root suite that exercises `new --execute` (SYRD-607/674/759).

    The real root-staging and ownership proofs live in `root_runs_its_own_copy_test`,
    `new_output_dir_root_alone_test`, and `upstream_report_default_test`. Suites that
    run as non-root with `euid_getter=lambda: 0` to test prompts, artifacts, desktop
    policy, or credential seeding cannot `chown(0, 0)` or write `/etc/switchyard`.
    """
    from scripts import desktop_layout_writer, desktop_presentation, new_project_command, owner_writes, root_packet, team_launcher as launcher, upstream_report_sinks

    etc_provision = tmp_root / "etc-provision"
    etc_provision.mkdir(parents=True, exist_ok=True)
    saved_os = new_project_command.os
    saved_dp_os = desktop_presentation.os
    saved_write_layout = desktop_layout_writer.write_desktop_layout
    saved_stage = root_packet.stage_root_packet
    saved_receiver = upstream_report_sinks.declare_host_receiver
    saved_env = os.environ.get(launcher.PRIVILEGED_PROVISION_ROOT_ENV)
    saved_staged = launcher.staged_role_tooling_problems
    saved_owner_home_for_auth = launcher._owner_home_for_auth
    saved_tenant_root_holding = owner_writes.tenant_root_holding
    saved_untrusted_root = launcher.untrusted_root_executable_reasons
    repo_root = Path(__file__).resolve().parents[1]
    pane_window_path = (repo_root / "scripts" / "switchyard-pane-window").resolve()

    def _untrusted_root_reasons(program: Path, **kwargs: object) -> list[str]:
        if Path(program).resolve(strict=False) == pane_window_path:
            return []
        return saved_untrusted_root(program, **kwargs)

    launcher.untrusted_root_executable_reasons = _untrusted_root_reasons

    class _FakeRootOS:
        def __getattr__(self, name: str):
            if name == "geteuid":
                return lambda: 0
            return getattr(saved_os, name)

    new_project_command.os = _FakeRootOS()  # type: ignore[assignment]
    desktop_presentation.os = _FakeRootOS()  # type: ignore[assignment]

    def _sandbox_write_layout(path: Path, payload: object, *args: object, **kwargs: object) -> str:
        if str(path).startswith(("/tmp/", str(tmp_root))):
            path.parent.mkdir(parents=True, exist_ok=True)
            import json as _json
            text = payload if isinstance(payload, str) else _json.dumps(payload, indent=2) + "\n"
            path.write_text(text, encoding="utf-8")
            return ""
        return saved_write_layout(path, payload, *args, **kwargs)

    desktop_layout_writer.write_desktop_layout = _sandbox_write_layout
    saved_dp_write_layout = getattr(desktop_presentation, "write_desktop_layout", None)
    if saved_dp_write_layout is not None:
        desktop_presentation.write_desktop_layout = _sandbox_write_layout
    saved_launcher_write_layout = getattr(launcher, "write_desktop_layout", None)
    if saved_launcher_write_layout is not None:
        launcher.write_desktop_layout = _sandbox_write_layout
    os.environ[launcher.PRIVILEGED_PROVISION_ROOT_ENV] = str(etc_provision)

    def _stage(plan, *, enable_owner_linger: bool):
        target = etc_provision / plan.project
        target.mkdir(parents=True, exist_ok=True)
        rendered = launcher.render_privileged_artifacts(
            plan, enable_owner_linger=enable_owner_linger, staging_root=target
        )
        for name, body in rendered.items():
            path = target / name
            path.write_bytes(body)
            path.chmod(0o755 if name.endswith(".sh") else 0o600)
        return rendered, target

    root_packet.stage_root_packet = _stage
    upstream_report_sinks.declare_host_receiver = lambda *_a, **_k: ""
    launcher.staged_role_tooling_problems = lambda *_a, **_k: []

    def _sandbox_owner_home(owner_user: str, *, fallback: Path | None = None, **_kw: object) -> Path:
        try:
            real_home = saved_owner_home_for_auth(owner_user, fallback=fallback, **_kw)
        except Exception:
            real_home = None
        if real_home is not None and str(real_home).startswith(("/tmp/", str(tmp_root))):
            home = real_home
        else:
            home = fallback if fallback is not None else Path(etc_provision) / "homes" / owner_user
        home.mkdir(parents=True, exist_ok=True)
        claude_json = home / ".claude.json"
        if not claude_json.exists():
            claude_json.write_text('{"hasCompletedOnboarding": true, "theme": "dark"}\n', encoding="utf-8")
        return home

    launcher._owner_home_for_auth = _sandbox_owner_home
    import tempfile
    temp_root = Path(tempfile.gettempdir())
    stand_in_prefixes = (str(tmp_root).rstrip("/"), str(temp_root).rstrip("/"))

    def _tenant_root_holding(path: Path, owner_user: str) -> str:
        text = str(path)
        if any(text == p or text.startswith(p + "/") for p in stand_in_prefixes):
            return ""
        return saved_tenant_root_holding(path, owner_user)

    owner_writes.tenant_root_holding = _tenant_root_holding
    shared_current = launcher.switchyard_shared_install_root() / "current"
    made_current = not shared_current.exists() and not shared_current.is_symlink()
    if made_current:
        shared_current.parent.mkdir(parents=True, exist_ok=True)
        shared_current.symlink_to(Path(__file__).resolve().parents[1])
    try:
        with root_alone(tmp_root, temp_root), roots_own(tmp_root, temp_root):
            yield etc_provision
    finally:
        if made_current and shared_current.is_symlink():
            shared_current.unlink()
        new_project_command.os = saved_os
        desktop_presentation.os = saved_dp_os
        desktop_layout_writer.write_desktop_layout = saved_write_layout
        if saved_dp_write_layout is not None:
            desktop_presentation.write_desktop_layout = saved_dp_write_layout
        if saved_launcher_write_layout is not None:
            launcher.write_desktop_layout = saved_launcher_write_layout
        owner_writes.tenant_root_holding = saved_tenant_root_holding
        launcher.untrusted_root_executable_reasons = saved_untrusted_root
        root_packet.stage_root_packet = saved_stage
        upstream_report_sinks.declare_host_receiver = saved_receiver
        launcher.staged_role_tooling_problems = saved_staged
        launcher._owner_home_for_auth = saved_owner_home_for_auth
        if saved_env is None:
            os.environ.pop(launcher.PRIVILEGED_PROVISION_ROOT_ENV, None)
        else:
            os.environ[launcher.PRIVILEGED_PROVISION_ROOT_ENV] = saved_env
