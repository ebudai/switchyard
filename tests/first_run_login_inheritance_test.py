#!/usr/bin/env python3
"""SYRD-191: one provider login, and every role that uses it comes up ready.

During SYRD-146 UAT the User authenticated twice as the tenant owner -- once for
Claude, once for Codex -- and was then shown five panes, every one of them
asking to sign in or run first-run onboarding.

Read off the live tenant afterwards, the owner's login was exactly where it
should be:

    /home/testing-agent/.claude/.credentials.json  0600  2026-09-16 16:23:27
    /home/testing-agent/.codex/auth.json           0600  2026-09-16 16:23:40

and the five panes the User was looking at had been running since

    pid 2715930 (designer, claude)  started 2026-09-15 20:12:34

-- a day earlier, from a start when neither file existed. Every pane ran its
CLI once, at that moment, and a process cannot read a credential written after
it started. The launch treated those sessions as "already running" and
presented them, so two successful logins looked like five failed ones.

A role whose provider was authenticated during THIS run is therefore not
already running for the purposes of this launch: its session is ended and
started again, which is the ordinary path for a role that was not running, and
the new process reads the credentials that now exist. Which roles those are
comes from the declared role/provider data -- the same table the login step
itself is built from -- never from a list of role names.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(ROOT / "tests"))

from owned_home import contained  # noqa: E402
from tmux_target_fakes import plain_tmux_target  # noqa: E402
from team_launcher_test_helpers import (  # noqa: E402
    FirstRunAuthRunner,
    _mark_first_run_setup_complete,
    _record_codex_trust,
    _write_first_run_auth_config,
    load_project_config,
    team_launcher,
)

CHECKS = 0

#: The tenant the User ran: three Claude roles, two Codex roles, one account.
UAT_ROLES = [
    ("designer", "claude"),
    ("director", "claude"),
    ("audit", "claude"),
    ("main", "codex"),
    ("ops", "codex"),
]


def check(condition: bool, detail: str) -> None:
    global CHECKS
    assert condition, detail
    CHECKS += 1


def uat_config(tmp_path: Path):
    """The UAT tenant's shape, with its state kept inside the fixture.

    `session_dir` is pointed at the temporary tree because the roles' provider
    state records live under it, and a test must not write into a real home.
    """
    config_path = _write_first_run_auth_config(tmp_path, roles=UAT_ROLES)
    raw = json.loads(config_path.read_text(encoding="utf-8"))
    raw["session_dir"] = str(tmp_path / "state" / "pane-sessions")
    config_path.write_text(json.dumps(raw, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return load_project_config("otto", config_path)


@contained
def test_one_login_per_provider_covers_every_role_that_uses_it() -> None:
    """Acceptance 5, from declared role/provider data rather than role names."""
    with tempfile.TemporaryDirectory(prefix="syrd191-manifest.") as tmp:
        tmp_path = Path(tmp)
        config = uat_config(tmp_path)
        owner_home = tmp_path / "home" / "otto-agent"
        owner_home.mkdir(parents=True)
        runner = FirstRunAuthRunner()
        report = team_launcher.run_first_run_auth_phase(
            config,
            owner_user="otto-agent",
            owner_home=owner_home,
            runner=runner,
            print_func=lambda _line: None,
        )

    check(
        report.authenticated_now == {
            "claude": ["designer", "director", "audit"],
            "codex": ["main", "ops"],
        },
        f"one login each, covering the roles configured for it: {report.authenticated_now}",
    )
    check(
        report.roles_awaiting_restart == ("designer", "director", "audit", "main", "ops"),
        f"and every one of them is a role that cannot have it yet: {report.roles_awaiting_restart}",
    )
    check(report.unauthenticated_roles == {}, f"nothing was left unauthenticated: {report}")
    check(
        not any("credential" in str(call).casefold() or "token" in str(call).casefold()
                for call in runner.calls),
        "no credential or token is named in anything this runs",
    )


@contained
def test_a_provider_that_was_already_authenticated_restarts_nobody() -> None:
    """The narrowness: this only speaks about logins THIS run performed."""
    with tempfile.TemporaryDirectory(prefix="syrd191-already.") as tmp:
        tmp_path = Path(tmp)
        config = uat_config(tmp_path)
        owner_home = tmp_path / "home" / "otto-agent"
        owner_home.mkdir(parents=True)
        runner = FirstRunAuthRunner()
        # Both providers already answer "logged in", so the manifest asks for
        # no login at all -- which is every ordinary start after the first.
        runner.login_seen.update({"claude", "codex"})
        report = team_launcher.run_first_run_auth_phase(
            config,
            owner_user="otto-agent",
            owner_home=owner_home,
            runner=runner,
            print_func=lambda _line: None,
        )

    check(report.authenticated_now == {}, f"no login was performed: {report.authenticated_now}")
    check(report.roles_awaiting_restart == (), "so no running role is disturbed")


@contained
def test_a_token_refresh_is_not_a_login() -> None:
    """A provider rewriting its own credential file must restart nothing.

    Codex refreshes `auth.json` on its own schedule. Deciding from the file's
    mtime -- "the runtime started before the credentials changed" -- would
    restart every live pane a few hours into a working day. The signal is the
    login step this run actually ran, which a refresh never produces.
    """
    with tempfile.TemporaryDirectory(prefix="syrd191-refresh.") as tmp:
        tmp_path = Path(tmp)
        config = uat_config(tmp_path)
        owner_home = tmp_path / "home" / "otto-agent"
        (owner_home / ".codex").mkdir(parents=True)
        credential = owner_home / ".codex" / "auth.json"
        credential.write_text(json.dumps({"auth_mode": "chatgpt"}) + "\n", encoding="utf-8")
        runner = FirstRunAuthRunner()
        runner.login_seen.update({"claude", "codex"})
        report = team_launcher.run_first_run_auth_phase(
            config,
            owner_user="otto-agent",
            owner_home=owner_home,
            runner=runner,
            print_func=lambda _line: None,
        )
        # The file changes under us, the way a refresh changes it.
        credential.write_text(json.dumps({"auth_mode": "chatgpt", "refreshed": True}) + "\n", encoding="utf-8")

    check(report.roles_awaiting_restart == (), "a refreshed credential restarts nobody")


@contained
def test_the_provider_first_run_is_asked_once_for_every_role_that_uses_it() -> None:
    """Acceptance: shared onboarding is collected once, not once per role.

    Claude's theme and welcome flow belong to the owner's account. Three roles
    use Claude on the UAT tenant, and the live `.claude.json` carried a valid
    `oauthAccount` with neither `hasCompletedOnboarding` nor a `theme` -- so
    every one of those panes opened it.
    """
    with tempfile.TemporaryDirectory(prefix="syrd191-setup.") as tmp:
        tmp_path = Path(tmp)
        config = uat_config(tmp_path)
        owner_home = tmp_path / "home" / "otto-agent"
        owner_home.mkdir(parents=True)
        runner = FirstRunAuthRunner()
        runner.login_seen.update({"claude", "codex"})
        manifest = team_launcher.build_first_run_setup_manifest(
            config, owner_user="otto-agent", owner_home=owner_home, runner=runner
        )

    setup = manifest.provider_setup_steps
    check(len(setup) == 1, f"one step, not one per role: {setup}")
    check(setup[0].cli == "claude", f"and only for the provider that needs it: {setup[0].cli}")
    check(
        setup[0].roles == ("designer", "director", "audit"),
        f"named for every role that uses it: {setup[0].roles}",
    )
    check(
        all(step.cli != "codex" for step in setup),
        "a provider with no account-wide first run is not asked for one",
    )


@contained
def test_an_account_that_has_already_done_it_is_asked_for_nothing() -> None:
    """Acceptance: already-complete state is skipped, and stays skipped."""
    with tempfile.TemporaryDirectory(prefix="syrd191-idempotent.") as tmp:
        tmp_path = Path(tmp)
        config = uat_config(tmp_path)
        owner_home = tmp_path / "home" / "otto-agent"
        owner_home.mkdir(parents=True)
        _mark_first_run_setup_complete(owner_home, config)
        runner = FirstRunAuthRunner()
        runner.login_seen.update({"claude", "codex"})
        first = team_launcher.build_first_run_setup_manifest(
            config, owner_user="otto-agent", owner_home=owner_home, runner=runner
        )
        report = team_launcher.run_first_run_auth_phase(
            config,
            owner_user="otto-agent",
            owner_home=owner_home,
            runner=runner,
            print_func=lambda _line: None,
        )
        second = team_launcher.build_first_run_setup_manifest(
            config, owner_user="otto-agent", owner_home=owner_home, runner=runner
        )

    check(first.provider_setup_steps == [] and first.folder_trust_steps == [],
          f"nothing is offered: {first.provider_setup_steps} {first.folder_trust_steps}")
    check(not first.has_steps, "and the manifest is silent")
    check(report.incomplete_provider_setup == [] and report.untrusted_roles == [],
          f"the phase reports nothing outstanding: {report}")
    check(second.provider_setup_steps == [] and second.folder_trust_steps == [],
          "and running it again asks for nothing either")


@contained
def test_a_first_run_that_did_not_complete_is_reported_not_assumed() -> None:
    """Switchyard asks the CLI to run its setup and then looks again.

    It never writes that state itself and never answers a security prompt on
    the owner's behalf, so "the step ran" is not "the step worked": if the
    account still has not completed it, every pane using that provider will
    open it, and that is said here rather than discovered there.
    """
    with tempfile.TemporaryDirectory(prefix="syrd191-unfinished.") as tmp:
        tmp_path = Path(tmp)
        config = uat_config(tmp_path)
        owner_home = tmp_path / "home" / "otto-agent"
        owner_home.mkdir(parents=True)
        runner = FirstRunAuthRunner()
        runner.login_seen.update({"claude", "codex"})
        report = team_launcher.run_first_run_auth_phase(
            config,
            owner_user="otto-agent",
            owner_home=owner_home,
            runner=runner,
            print_func=lambda _line: None,
        )
        warnings: list[str] = []
        team_launcher.report_first_run_auth_warnings(report, print_func=warnings.append)

    check(
        report.incomplete_provider_setup == [("claude", ["designer", "director", "audit"])],
        f"the provider and its roles are named: {report.incomplete_provider_setup}",
    )
    check(report.has_warnings, "and the report counts as one worth printing")
    check(
        any("first run is still not complete" in line and "designer, director, audit" in line
            for line in warnings),
        f"the warning says which panes will open it: {warnings}",
    )
    check(
        not (owner_home / ".claude.json").exists(),
        "and nothing was written into the account's state to make it look done",
    )


@contained
def test_roles_that_share_a_worktree_share_one_trust_action() -> None:
    """Acceptance: one trust action per distinct required worktree."""
    with tempfile.TemporaryDirectory(prefix="syrd191-shared-tree.") as tmp:
        tmp_path = Path(tmp)
        config_path = _write_first_run_auth_config(
            tmp_path, roles=[("designer", "claude"), ("director", "claude"), ("audit", "claude")]
        )
        raw = json.loads(config_path.read_text(encoding="utf-8"))
        # The one workdir roles may legitimately share is the project
        # repository itself, which is what the loader allows and what a tenant
        # with several roles reading one checkout really looks like.
        shared = raw["repository"]
        for role in raw["roles"]:
            if role["role"] in {"designer", "director"}:
                role["workdir"] = shared
        config_path.write_text(json.dumps(raw) + "\n", encoding="utf-8")
        config = load_project_config("otto", config_path)
        owner_home = tmp_path / "home" / "otto-agent"
        owner_home.mkdir(parents=True)
        runner = FirstRunAuthRunner()
        runner.login_seen.add("claude")
        manifest = team_launcher.build_first_run_setup_manifest(
            config, owner_user="otto-agent", owner_home=owner_home, runner=runner
        )

    trust = manifest.folder_trust_steps
    check(len(trust) == 2, f"two distinct worktrees, two actions: {[str(s.workdir) for s in trust]}")
    check(
        trust[0].roles == ("designer", "director"),
        f"and the shared one names both roles it covers: {trust[0].roles}",
    )
    check(trust[1].roles == ("audit",), f"the separate tree keeps its own: {trust[1].roles}")
    printed = team_launcher._format_first_run_setup_manifest(manifest)
    check(
        any("roles designer, director" in line and "folder trust" in line for line in printed),
        f"the manifest advertises it as one step for two roles: {printed}",
    )


@contained
def test_the_setup_step_says_what_it_will_ask() -> None:
    """Measured on this host, not assumed: what completing Claude's first run asks.

    SYRD-191 measured the welcome flow asking for an OAuth sign-in even with a
    valid credential. Claude Code 2.1.318 no longer does: with a valid
    `.claude/.credentials.json` its welcome flow asks a theme, the security
    notes and folder trust, and no sign-in (SYRD-782, measured with a real
    credential and with a fake one). The sign-in step now runs first, so the
    manifest says the first run will not ask to sign in again -- before the step
    takes the terminal.
    """
    with tempfile.TemporaryDirectory(prefix="syrd191-honest.") as tmp:
        tmp_path = Path(tmp)
        config = uat_config(tmp_path)
        owner_home = tmp_path / "home" / "otto-agent"
        owner_home.mkdir(parents=True)
        runner = FirstRunAuthRunner()
        # Its Codex roles' folder trust is already answered: this case is about
        # Claude's flow, and Codex has its own trust step (SYRD-279).
        _record_codex_trust(owner_home, config)
        runner.login_seen.update({"claude", "codex"})
        messages: list[str] = []
        team_launcher.run_first_run_auth_phase(
            config,
            owner_user="otto-agent",
            owner_home=owner_home,
            runner=runner,
            print_func=messages.append,
        )

    advertised = [line for line in messages if "provider setup claude" in line]
    check(advertised, f"the step is advertised: {messages}")
    check(
        "it runs after the sign-in, so it does not ask to sign in again" in advertised[0],
        f"and says no sign-in is part of it: {advertised[0]}",
    )
    instruction = [line for line in messages if "will now run in this terminal" in line]
    check(instruction, f"the operator is told before it takes the terminal: {messages}")
    check(
        "comes back on its own" in instruction[0] and "do not have to exit" in instruction[0],
        f"and told the terminal returns by itself: {instruction[0]}",
    )
    check(
        "once for the account, not once per role" in instruction[0],
        f"and what it buys: {instruction[0]}",
    )
    trust_instructions = [line for line in messages if "so it can be trusted once for" in line]
    check(len(trust_instructions) == 3, f"each trust step says the same: {trust_instructions}")
    check(
        all("comes back on its own" in line for line in trust_instructions),
        "including that the terminal returns by itself",
    )
    # The User answers the provider's own prompts and nothing else: no step
    # asks them to type anything to hand the terminal back.
    check(
        not any("/exit" in line for line in messages),
        f"nothing asks the User to exit anything: {[m for m in messages if '/exit' in m]}",
    )


class MeasuredClaudeRunner(FirstRunAuthRunner):
    """A Claude that behaves the way the real one was measured to behave.

    `claude auth status --json` answers from the credential file. An
    interactive `claude` answers from `.claude.json`: with no onboarding marker
    it runs the welcome flow, and with the marker it goes straight to the
    per-directory trust prompt (SYRD-191). The welcome flow asks for a sign-in
    only when the account holds no credential: SYRD-191 measured it asking
    anyway, and Claude Code 2.1.318 no longer does (SYRD-782).
    """

    def __init__(self, owner_home: Path, *, completes_setup: bool) -> None:
        super().__init__()
        self.owner_home = owner_home
        self.completes_setup = completes_setup
        self.login_seen.update({"claude", "codex"})
        self.signed_in_again = 0
        self.trusted: list[str] = []

    def __call__(self, args, **kwargs):
        command = [str(part) for part in args]
        if command[-1:] == ["claude"]:
            marked = json.loads((self.owner_home / ".claude.json").read_text()) \
                if (self.owner_home / ".claude.json").is_file() else {}
            if not marked.get("hasCompletedOnboarding"):
                # The welcome flow. It signs in only an account without a
                # credential, and only then records anything.
                if not (self.owner_home / ".claude" / ".credentials.json").is_file():
                    self.signed_in_again += 1
                if self.completes_setup:
                    marked["hasCompletedOnboarding"] = True
                    marked["theme"] = "dark"
                    (self.owner_home / ".claude.json").write_text(json.dumps(marked), encoding="utf-8")
            else:
                # Past the welcome flow, an interactive run in an untrusted
                # directory asks the trust question and records the answer.
                cwd = str(kwargs.get("cwd") or "")
                self.trusted.append(cwd)
                marked.setdefault("projects", {})[cwd] = {"hasTrustDialogAccepted": True}
                (self.owner_home / ".claude.json").write_text(json.dumps(marked), encoding="utf-8")
        return super().__call__(args, **kwargs)


@contained
def test_the_measured_vendor_flow_is_reported_rather_than_promised_away() -> None:
    """The live failure, in the shape it has now.

    SYRD-191's welcome flow asked for a sign-in despite a preserved credential;
    on Claude Code 2.1.318 it does not (SYRD-782). This asserts the product says
    so, that no sign-in is asked, and that once the account has been through it
    once, nothing asks again.
    """
    with tempfile.TemporaryDirectory(prefix="syrd191-measured.") as tmp:
        tmp_path = Path(tmp)
        config = uat_config(tmp_path)
        owner_home = tmp_path / "home" / "otto-agent"
        owner_home.mkdir(parents=True)
        # The tenant's exact shape: a valid credential, an account record with
        # no onboarding marker, nothing trusted.
        (owner_home / ".claude").mkdir()
        (owner_home / ".claude" / ".credentials.json").write_text("{}\n", encoding="utf-8")
        (owner_home / ".claude.json").write_text(
            json.dumps({"oauthAccount": {"emailAddress": "someone@example.test"}, "projects": {}}),
            encoding="utf-8",
        )
        runner = MeasuredClaudeRunner(owner_home, completes_setup=True)
        # Its Codex roles' folder trust is already answered: this case is about
        # Claude's flow, and Codex has its own trust step (SYRD-279).
        _record_codex_trust(owner_home, config)
        messages: list[str] = []
        first = team_launcher.run_first_run_auth_phase(
            config, owner_user="otto-agent", owner_home=owner_home,
            runner=runner, print_func=messages.append,
        )
        second_messages: list[str] = []
        second = team_launcher.run_first_run_auth_phase(
            config, owner_user="otto-agent", owner_home=owner_home,
            runner=runner, print_func=second_messages.append,
        )

    check(
        first.authenticated_now == {},
        f"no login step is offered -- the credential is valid: {first.authenticated_now}",
    )
    check(runner.signed_in_again == 0, f"and the welcome flow asks for no sign-in: {runner.signed_in_again}")
    check(
        any("it runs after the sign-in, so it does not ask to sign in again" in line for line in messages),
        f"which the manifest said in advance: {messages}",
    )
    check(first.incomplete_provider_setup == [], "the account finished it, so nothing is outstanding")
    check(
        [line for line in second_messages if line.startswith("switchyard: provider setup ")] == [],
        f"and the second run asks for no setup at all: {second_messages}",
    )
    check(
        [line for line in second_messages if line.startswith("switchyard: folder trust ")] == [],
        f"nor for any trust: {second_messages}",
    )
    check(not second_messages or "0 login step(s), 0 provider setup step(s), 0 folder trust step(s)"
          in second_messages[0], f"the manifest is empty: {second_messages[:1]}")
    check(runner.signed_in_again == 0, "no sign-in on the second run either")
    check(
        sorted(runner.trusted) == sorted(str(Path(role.workdir)) for role in config.roles
                                         if role.cli[:1] == ["claude"]),
        f"the trust prompts ran in each Claude worktree: {runner.trusted}",
    )
    check(second.untrusted_roles == [], f"and nothing is left untrusted: {second.untrusted_roles}")


class SessionRunner:
    """A tmux that records what was asked of it, through whatever runs it.

    The launcher sends a role's tmux through the owner boundary when the
    project account is not this process, so the command arrives wrapped in `sh
    -c ... sudo -u <owner> ...`. This looks for the operation rather than for a
    literal argv, so the assertions below are about what was asked, not about
    which wrapper asked it.
    """

    def __init__(self, *, unkillable: set[str] | None = None) -> None:
        self.calls: list[list[str]] = []
        self.killed: list[str] = []
        self.unkillable = set(unkillable or ())

    def __call__(self, args, **_kwargs):
        command = [str(part) for part in args]
        self.calls.append(command)
        if "kill-session" in command:
            session = command[-1]
            if plain_tmux_target(session) in self.unkillable:
                return subprocess.CompletedProcess(command, 1, stdout="", stderr="no such session\n")
            self.killed.append(session)
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")


@contained
def test_trust_is_read_where_the_cli_really_records_it() -> None:
    """Measured against Claude 2.1.270 on the live tenant.

    Its five role worktrees are linked worktrees of one repository, none of
    them named in `projects`, and every one opens at a ready prompt -- because
    the trust is recorded once, for the repository they belong to:

        /home/testing-agent/.local/state/switchyard/projects/testing/control.git
            hasTrustDialogAccepted = True

    Reading only the worktree path called that untrusted, scheduled a step the
    CLI never prompts for, and left the watcher waiting for a key nobody was
    going to write.
    """
    with tempfile.TemporaryDirectory(prefix="syrd191-trust.") as tmp:
        tmp_path = Path(tmp)
        owner_home = tmp_path / "home"
        owner_home.mkdir()
        repository = tmp_path / "state" / "control.git"
        (repository / "worktrees" / "designer").mkdir(parents=True)
        worktree = tmp_path / "worktrees" / "designer"
        worktree.mkdir(parents=True)
        # Exactly what git leaves in a linked worktree.
        (worktree / ".git").write_text(
            f"gitdir: {repository / 'worktrees' / 'designer'}\n", encoding="utf-8"
        )
        untrusted = tmp_path / "worktrees" / "elsewhere"
        untrusted.mkdir()

        (owner_home / ".claude.json").write_text(
            json.dumps({"projects": {str(repository): {"hasTrustDialogAccepted": True}}}),
            encoding="utf-8",
        )
        check(
            team_launcher._workdir_is_trusted("claude", owner_home=owner_home, workdir=worktree),
            "a linked worktree inherits the repository's trust",
        )
        check(
            not team_launcher._workdir_is_trusted(
                "claude", owner_home=owner_home, workdir=untrusted
            ),
            "and a directory belonging to nothing trusted does not",
        )
        check(
            team_launcher._git_common_dir_for(worktree) == repository,
            f"the repository is read from the worktree's own .git file: "
            f"{team_launcher._git_common_dir_for(worktree)}",
        )
        # The worktree's own path still counts when that is what was recorded.
        (owner_home / ".claude.json").write_text(
            json.dumps({"projects": {str(untrusted): {"hasTrustDialogAccepted": True}}}),
            encoding="utf-8",
        )
        check(
            team_launcher._workdir_is_trusted("claude", owner_home=owner_home, workdir=untrusted),
            "a directory trusted by its own path is still trusted",
        )


@contained
def test_a_step_that_can_never_complete_ends_loudly_rather_than_hanging() -> None:
    """The second half of the live failure: the watcher waited for nothing.

    With the reader corrected the step would not have been scheduled at all,
    but a disagreement between this code and a CLI must never look like a hang.
    """
    said: list[str] = []
    ended = {"terminated": False}

    #: Claude's recorded ordinary prompt. Since SYRD-544 the bound applies only
    #: to a screen positively known to be that prompt -- anything that may be
    #: asking the person waits for them -- so the CLI that never records sits
    #: there, redrawing it, and is never quiet long enough to be closed early.
    prompt = (Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "claude-first-run"
              / "ordinary-prompt.txt").read_text(encoding="utf-8")

    class NeverFinishes:
        """A CLI that sits at its ordinary prompt, redrawing it, and never exits.

        Never quiet matters: the step can also end on a screen that has gone
        quiet with nothing left to ask, and this double is here to prove the
        OTHER ending -- a disagreement between this code and a CLI must never
        look like a hang (SYRD-221).
        """

        def poll(self):
            return None

        def read(self):
            return prompt

        def relay_from(self, source_fd):
            return None

        def write(self, text):
            return None

        def terminate(self):
            ended["terminated"] = True

        def wait(self, timeout=None):
            return 0

        def close(self):
            return None

        def kill(self):
            ended["terminated"] = True

    clock = {"now": 0.0}

    completed = team_launcher._run_owner_cli_until(
        owner_user="otto-agent",
        owner_home=Path("/home/otto-agent"),
        cwd=Path("/home/otto-agent"),
        command=["claude"],
        is_complete=lambda: False,
        watching="claude to record trust for /home/otto-agent/worktrees/designer",
        session_factory=lambda *args, **kwargs: NeverFinishes(),
        sleep=lambda seconds: clock.__setitem__("now", clock["now"] + 30),
        monotonic=lambda: clock["now"],
        timeout_seconds=60,
        print_func=said.append,
        # The prompt it redraws is not this suite's output.
        output_write=lambda _text: None,
    )

    check(completed is False, "it reports the step as outstanding")
    check(ended["terminated"], "and ends the CLI rather than leaving it holding the terminal")
    check(any("gave up waiting" in line for line in said), f"loudly: {said}")
    check(
        any("record trust for /home/otto-agent/worktrees/designer" in line for line in said),
        f"naming what it was waiting for: {said}",
    )
    check(
        any("reading the wrong state" in line for line in said),
        f"and naming the likely cause, which is a defect here: {said}",
    )
    check(
        team_launcher.FOREGROUND_COMPLETION_TIMEOUT_SECONDS <= 900,
        "the default bound is minutes, not half an hour",
    )


@contained
def test_the_terminal_keeps_its_presentation_across_the_owner_boundary() -> None:
    """sudo resets the environment; a CLI with no TERM draws in monochrome.

    The User saw exactly that in the foreground setup. The variables that say
    what the terminal is are forwarded explicitly, and nothing else is.
    """
    forwarded = team_launcher._terminal_presentation_env(
        {"TERM": "xterm-256color", "COLORTERM": "truecolor", "ANTHROPIC_API_KEY": "secret"}
    )
    check(forwarded == ["TERM=xterm-256color", "COLORTERM=truecolor"], f"forwarded: {forwarded}")
    check(
        not any("API_KEY" in entry for entry in forwarded),
        "and nothing that is not about presentation travels with it",
    )
    empty = team_launcher._terminal_presentation_env({"TERM": "", "COLORTERM": "  "})
    check(empty == [], f"an unset variable is not forwarded as empty: {empty}")

    args = team_launcher._owner_command_env_args(
        "otto-agent", Path("/home/otto-agent"), ["claude"]
    )
    check("env" in args, f"the command still crosses the boundary through env: {args}")
    check(
        args.index("env") < args.index("claude"),
        "with the variables set before the program runs",
    )


def running(config, *, roles: tuple[str, ...] | None = None):
    return [role for role in config.roles if roles is None or role.role in roles]


def reconcile(config, owner_home: Path, runner: "SessionRunner", said: list[str]):
    return team_launcher._drop_roles_with_stale_provider_runtime(
        config, list(config.roles), owner_home=owner_home, runner=runner, print_func=said.append
    )


@contained
def test_a_runtime_started_against_older_state_is_restarted_not_presented() -> None:
    """The live sequence, decided the way it has to be decided.

    The failing UAT performed no login -- the credential was already valid --
    so nothing keyed to a login could have noticed. What was true is that five
    runtimes had been started against provider state older than the account's.
    """
    with tempfile.TemporaryDirectory(prefix="syrd191-restart.") as tmp:
        tmp_path = Path(tmp)
        config = uat_config(tmp_path)
        owner_home = tmp_path / "home" / "otto-agent"
        owner_home.mkdir(parents=True)
        (owner_home / ".claude").mkdir()
        (owner_home / ".claude" / ".credentials.json").write_text("{}\n", encoding="utf-8")
        runner = SessionRunner()
        said: list[str] = []
        kept, unreconciled = reconcile(config, owner_home, runner, said)

    check(kept == [], f"not one of them is presented as it is: {[r.role for r in kept]}")
    check(unreconciled == set(), f"and each was actually ended: {unreconciled}")
    check(
        sorted(runner.killed) == sorted(f"=otto-{role}:" for role, _cli in UAT_ROLES),
        f"every stale session ends so the launch starts it again: {runner.killed}",
    )
    check(
        any("restarting" in line and "older provider state" in line for line in said),
        f"and the reason is said out loud: {said}",
    )


@contained
def test_a_runtime_started_against_the_current_state_is_left_alone() -> None:
    """Exactly once: a role that has already been reconciled is not touched."""
    with tempfile.TemporaryDirectory(prefix="syrd191-once.") as tmp:
        tmp_path = Path(tmp)
        config = uat_config(tmp_path)
        owner_home = tmp_path / "home" / "otto-agent"
        owner_home.mkdir(parents=True)
        (owner_home / ".claude").mkdir()
        (owner_home / ".claude" / ".credentials.json").write_text("{}\n", encoding="utf-8")
        for role in config.roles:
            team_launcher.record_provider_state_generation(
                config,
                role,
                team_launcher.provider_state_generation(
                    role.cli[0], owner_home=owner_home
                ),
            )
        runner = SessionRunner()
        said: list[str] = []
        kept, unreconciled = reconcile(config, owner_home, runner, said)

    check(len(kept) == len(config.roles), "every role is presented as it is")
    check(runner.killed == [] and said == [], f"nothing is ended or said: {runner.killed} {said}")
    check(unreconciled == set(), "and nothing is left outstanding")


@contained
def test_a_token_refresh_changes_no_generation_and_restarts_nobody() -> None:
    """The trap an mtime trigger falls into, avoided by construction.

    Codex rewrites `auth.json` whenever it refreshes a token. Nothing about
    that changes whether the account holds a credential, has completed its own
    first run, or trusts a directory -- so it changes no decision, no
    generation, and no running pane.
    """
    with tempfile.TemporaryDirectory(prefix="syrd191-refresh.") as tmp:
        tmp_path = Path(tmp)
        config = uat_config(tmp_path)
        owner_home = tmp_path / "home" / "otto-agent"
        (owner_home / ".codex").mkdir(parents=True)
        credential = owner_home / ".codex" / "auth.json"
        credential.write_text(json.dumps({"auth_mode": "chatgpt"}) + "\n", encoding="utf-8")
        before = team_launcher.provider_state_generation("codex", owner_home=owner_home)
        for role in config.roles:
            team_launcher.record_provider_state_generation(config, role, team_launcher.provider_state_generation(role.cli[0], owner_home=owner_home))
        credential.write_text(
            json.dumps({"auth_mode": "chatgpt", "tokens": {"access_token": "new"}, "last_refresh": "later"}) + "\n",
            encoding="utf-8",
        )
        after = team_launcher.provider_state_generation("codex", owner_home=owner_home)
        runner = SessionRunner()
        said: list[str] = []
        kept, _unreconciled = reconcile(config, owner_home, runner, said)

    check(before == after, "a refreshed credential is the same generation")
    check(runner.killed == [], f"so nothing is restarted: {runner.killed}")
    check(len(kept) == len(config.roles), "and every pane keeps working")


@contained
def test_completing_setup_or_trust_changes_the_generation() -> None:
    """Any state change that a runtime cannot have seen makes it stale."""
    with tempfile.TemporaryDirectory(prefix="syrd191-generation.") as tmp:
        tmp_path = Path(tmp)
        config = uat_config(tmp_path)
        owner_home = tmp_path / "home" / "otto-agent"
        (owner_home / ".claude").mkdir(parents=True)
        (owner_home / ".claude" / ".credentials.json").write_text("{}\n", encoding="utf-8")
        (owner_home / ".claude.json").write_text(json.dumps({"projects": {}}), encoding="utf-8")
        credentials_only = team_launcher.provider_state_generation("claude", owner_home=owner_home)
        (owner_home / ".claude.json").write_text(
            json.dumps({"hasCompletedOnboarding": True, "projects": {}}), encoding="utf-8"
        )
        after_setup = team_launcher.provider_state_generation("claude", owner_home=owner_home)
        (owner_home / ".claude.json").write_text(
            json.dumps(
                {
                    "hasCompletedOnboarding": True,
                    "projects": {str(tmp_path / "worktrees" / "designer"): {"hasTrustDialogAccepted": True}},
                }
            ),
            encoding="utf-8",
        )
        after_trust = team_launcher.provider_state_generation("claude", owner_home=owner_home)

    check(credentials_only != after_setup, "completing the account's first run changes it")
    check(after_setup != after_trust, "and so does trusting a worktree")


@contained
def test_a_session_that_cannot_be_ended_keeps_its_old_record() -> None:
    """Partial failure is loud, and the next launch tries again."""
    with tempfile.TemporaryDirectory(prefix="syrd191-stuck.") as tmp:
        tmp_path = Path(tmp)
        config = uat_config(tmp_path)
        owner_home = tmp_path / "home" / "otto-agent"
        owner_home.mkdir(parents=True)
        runner = SessionRunner(unkillable={"otto-audit"})
        said: list[str] = []
        kept, unreconciled = reconcile(config, owner_home, runner, said)

    check([role.role for role in kept] == ["audit"], f"the one that survived is kept: {kept}")
    check(unreconciled == {"audit"}, f"and is named as unreconciled: {unreconciled}")
    check(
        any("could not be ended" in line and "audit" in line for line in said),
        f"with what it will keep showing: {said}",
    )
    check(
        team_launcher.recorded_provider_state_generation(config, kept[0]) == "",
        "its record is left alone, so the next launch reconciles it again",
    )


@contained
def test_a_tenant_with_a_desktop_policy_still_gets_bounded_steps() -> None:
    """The live path must watch and bound, on every tenant that has a pane.

    The phase rebinds its runner when the project declares desktop access, so
    deciding "was a runner injected?" by looking at that name afterwards said
    yes for every such tenant -- and every tenant with a visible role is one.
    Whether a runner was injected is now answered by the argument itself.
    """
    with tempfile.TemporaryDirectory(prefix="syrd191-desktop.") as tmp:
        tmp_path = Path(tmp)
        config, _config_path, owner_home = launchable_tenant(tmp_path)
        check(config.desktop_access is not None, "the fixture declares desktop access")
        # Its Codex roles' folder trust is already answered: this case is about
        # Claude's flow, and Codex has its own trust step (SYRD-279).
        _record_codex_trust(owner_home, config)
        (owner_home / ".claude").mkdir(parents=True, exist_ok=True)
        (owner_home / ".claude" / ".credentials.json").write_text("{}\n", encoding="utf-8")
        started: list[list[str]] = []

        class BoundedProcess:
            def __init__(self, args, **kwargs):
                started.append([str(part) for part in args])
                self.args = args
                self._polls = 0

            def poll(self):
                self._polls += 1
                return None if self._polls < 3 else 0

            def terminate(self):
                return None

            def wait(self, timeout=None):
                return 0

            def kill(self):
                return None

        def probe(args, **kwargs):
            command = [str(part) for part in args]
            if command[-3:] == ["auth", "status", "--json"]:
                return subprocess.CompletedProcess(command, 0, stdout=json.dumps({"loggedIn": True}))
            if command[-2:] == ["login", "status"]:
                return subprocess.CompletedProcess(command, 0, stdout="Logged in\n")
            if command[-2:-1] == ["-c"] and command[-1].startswith("command -v "):
                tool = command[-1].split()[-1]
                return subprocess.CompletedProcess(command, 0, stdout=f"/usr/bin/{tool}\n")
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

        with patch.object(team_launcher.subprocess, "run", probe), patch.object(
            team_launcher.subprocess, "Popen", BoundedProcess
        ):
            team_launcher.run_first_run_auth_phase(
                config,
                owner_user=team_launcher.current_user_name(),
                owner_home=owner_home,
                print_func=lambda _line: None,
            )

    check(started, "the foreground step was started as a process this run can watch")
    check(
        all(command[-1] == "claude" for command in started),
        f"and it is the provider's own first run: {started}",
    )


def launchable_tenant(tmp_path: Path):
    """A project `launch_project` will actually run through.

    Small on purpose, and shaped like the live tenant where it matters: a
    headless desktop policy, a session directory inside the fixture, and two
    roles on different providers.
    """
    home = tmp_path / "home"
    home.mkdir()
    layout = tmp_path / "layout.json"
    layout.write_text(
        json.dumps(
            {
                "Orientation": "Horizontal",
                "Widgets": [
                    {"Command": "", "SessionRestoreId": index, "WorkingDirectory": ""}
                    for index in range(2)
                ],
            }
        ),
        encoding="utf-8",
    )
    repository = tmp_path / "repo"
    repository.mkdir()
    roles = []
    for index, (role, cli) in enumerate((("designer", "claude"), ("main", "codex"))):
        workdir = home / "testing-worktrees" / role
        workdir.mkdir(parents=True)
        roles.append(
            {
                "role": role,
                "slot": index,
                "target": f"testing-{role}:0.0",
                "tmux_session": f"testing-{role}",
                "workdir": str(workdir),
                "cli": [cli],
                "yolo": True,
            }
        )
    config_path = tmp_path / "testing.json"
    config_path.write_text(
        json.dumps(
            {
                "project": "testing",
                "ticket_prefix": "TESTING",
                "layout": str(layout),
                "repository": str(repository),
                "worktree_base": str(home / "testing-worktrees"),
                "run_as_user": team_launcher.current_user_name(),
                "session_dir": str(home / ".local" / "state" / "testing-ticket-board" / "pane-sessions"),
                "board_url": "http://127.0.0.1:25310",
                "board_socket": "/run/testing-ticket-board/ticket-board.sock",
                "desktop_access": {"mode": "headless"},
                "role_state_isolation": False,
                "roles": roles,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return team_launcher.load_project_config("testing", config_path), config_path, home


def no_fallbacks(url: str, opener: object) -> dict:
    """The board of a fixture whose panes are fakes: it answers and records no fallback, so each role is its entry's.
    A board that does not answer restarts no live pane over provider state (SYRD-1215)."""
    return {}


@contained
@patch("scripts.role_restart._get", new=no_fallbacks)
def test_an_ordinary_launch_reconciles_running_roles_end_to_end() -> None:
    """Driven through `launch_project`, because that is where it broke.

    The helpers above were right and the call site was not: the reconciliation
    returns what to keep AND what it could not end, and the launch was reading
    the pair as a list of roles. It stopped five live runtimes and then raised
    `AttributeError: 'list' object has no attribute 'role'` before starting
    anything -- on the User's machine, because nothing here drove the path that
    calls it (SYRD-191).
    """
    with tempfile.TemporaryDirectory(prefix="syrd191-launch.") as tmp:
        tmp_path = Path(tmp)
        config, config_path, home = launchable_tenant(tmp_path)
        calls: list[list[str]] = []

        live = {role.target: role.cli[0] for role in config.roles}

        def runner(args, **kwargs):
            command = [str(part) for part in args]
            calls.append(command)
            # A tmux that reports every role's pane as running its own CLI, so
            # the launch takes the "already running" path this is about.
            if "display-message" in command:
                target = command[command.index("-t") + 1] if "-t" in command else ""
                return subprocess.CompletedProcess(
                    command, 0, stdout=f"{live.get(plain_tmux_target(target), 'fish')}\n", stderr=""
                )
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

        said: list[str] = []
        result = team_launcher.launch_project(
            config,
            config_path=config_path,
            mode="start",
            script_path=ROOT / "scripts" / "team-launcher",
            runner=runner,
            owner_home=home,
            print_func=said.append,
            konsole_process_launcher=lambda *args, **kwargs: None,
        )

        check(result == 0, f"the launch completes: {result} {said}")
        check(
            any(
                "kill-session" in " ".join(command) and f"={role.tmux_session}:" in command
                for command in calls
                for role in config.roles
            ),
            f"the role runtimes with no recorded generation are ended: {calls[-6:]}",
        )
        check(
            any("restarting" in line and "older provider state" in line for line in said),
            f"and the reason is reported: {said}",
        )
        recorded = {
            role.role: team_launcher.recorded_provider_state_generation(config, role)
            for role in config.roles
        }
        check(
            all(recorded.values()),
            f"every role that came up records what it was started against: {recorded}",
        )
        # And a second ordinary launch leaves them alone: exactly once.
        calls.clear()
        again: list[str] = []
        result = team_launcher.launch_project(
            config,
            config_path=config_path,
            mode="start",
            script_path=ROOT / "scripts" / "team-launcher",
            runner=runner,
            owner_home=home,
            print_func=again.append,
            konsole_process_launcher=lambda *args, **kwargs: None,
        )
        check(result == 0, f"the second launch completes too: {result}")
        check(
            not any(
                "kill-session" in " ".join(command) and f"={role.tmux_session}:" in command
                for command in calls
                for role in config.roles
            ),
            "and ends no role session, because nothing is stale any more",
        )
        check(
            not any("restarting" in line for line in again),
            f"nor says it restarted anything: {again}",
        )


def main() -> int:
    for name, value in sorted(globals().items()):
        if name.startswith("test_") and callable(value):
            value()
    print(f"first_run_login_inheritance_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
