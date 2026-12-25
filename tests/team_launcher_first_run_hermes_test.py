#!/usr/bin/env python3
"""Split team-launcher regression tests."""

from __future__ import annotations

from team_launcher_test_helpers import *
from team_launcher_test_helpers import _record_codex_trust

def test_hermes_config_check_requires_resolved_api_key() -> None:
    unauthenticated = subprocess.CompletedProcess(
        ["hermes", "config", "check"],
        0,
        stdout="📋 Configuration Status\n\n  Optional:\n    ○ OPENROUTER_API_KEY → vision_analyze, mixture_of_agents\n",
        stderr="",
    )
    pooled_false_positive = subprocess.CompletedProcess(
        ["hermes", "auth", "list"],
        0,
        stdout="openrouter (1 credentials):\n  #1  pgu634-probe         api_key manual <-\n",
        stderr="",
    )
    env_resolved = subprocess.CompletedProcess(
        ["hermes", "config", "check"],
        0,
        stdout="📋 Configuration Status\n\n  Optional:\n    ✓ OPENROUTER_API_KEY\n",
        stderr="",
    )

    assert not team_launcher._cli_auth_probe_passed("hermes", unauthenticated)
    assert not team_launcher._cli_auth_probe_passed("hermes", pooled_false_positive)
    assert team_launcher._cli_auth_probe_passed("hermes", env_resolved)

def test_first_run_auth_phase_reports_hermes_without_resolved_api_key_as_unauthenticated() -> None:
    with tempfile.TemporaryDirectory(prefix="pgu-first-run-auth-hermes-empty.") as tmp:
        tmp_path = Path(tmp)
        owner_home = tmp_path / "home" / "otto-agent"
        owner_home.mkdir(parents=True)
        config = load_project_config(
            "otto",
            _write_first_run_auth_config(
                tmp_path,
                roles=[
                    ("bulk", "hermes"),
                ],
            ),
        )
        runner = FirstRunAuthRunner(authenticated_after_login=False)
        messages: list[str] = []

        report = team_launcher.run_first_run_auth_phase(
            config,
            owner_user="otto-agent",
            owner_home=owner_home,
            runner=runner,
            print_func=messages.append,
        )

    assert report.unauthenticated_roles == {"hermes": ["bulk"]}
    assert report.missing_cli_roles == {}
    assert runner.calls == [
        ["sudo", "-u", "otto-agent", "hermes", "config", "check"],
        ["sudo", "-u", "otto-agent", "sh", "-c", "command -v hermes"],
        ["sudo", "-u", "otto-agent", "hermes", "config", "check"],
        ["sudo", "-u", "otto-agent", "sh", "-c", "command -v hermes"],
        ["sudo", "-u", "otto-agent", "hermes", "model"],
        ["sudo", "-u", "otto-agent", "hermes", "config", "check"],
        ["sudo", "-u", "otto-agent", "sh", "-c", "command -v hermes"],
    ]
    assert messages == [
        "switchyard: first-run setup manifest for owner user otto-agent: "
        "1 login step(s), 0 provider setup step(s), 0 folder trust step(s), 0 codex hook approval(s), 0 missing CLI(s)",
        "switchyard: login hermes: roles bulk; interactive account setup running hermes model as otto-agent",
        "switchyard: hermes will now run in this terminal as otto-agent to sign in. "
        "Complete what it asks. When it shows a sign-in page, Switchyard prints the link on one "
        "line below it: click it to open the page in your own browser, then paste back here any "
        "code the page shows. No browser opens by itself. The terminal comes back on its own once "
        "the account is set up.",
    ]

def test_first_run_trust_handles_detached_roles_and_persists_for_later_launches() -> None:
    with tempfile.TemporaryDirectory(prefix="pgu-first-run-trust-repeat.") as tmp:
        tmp_path = Path(tmp)
        owner_home = tmp_path / "home" / "otto-agent"
        owner_home.mkdir(parents=True)
        config_path = _write_first_run_auth_config(tmp_path, roles=[("research", "claude")])
        raw = json.loads(config_path.read_text(encoding="utf-8"))
        raw["roles"][0]["detached"] = True
        raw["roles"][0].pop("slot", None)
        config_path.write_text(json.dumps(raw) + "\n", encoding="utf-8")
        config = load_project_config("otto", config_path)

        calls: list[list[str]] = []
        call_kwargs: list[dict[str, object]] = []

        def runner(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            call_kwargs.append(dict(kwargs))
            command = args[3:] if args[:2] == ["sudo", "-u"] else args
            if command and command[0] == "env":
                index = 1
                while index < len(command):
                    if command[index] == "-u":
                        index += 2
                    elif "=" in command[index]:
                        index += 1
                    else:
                        break
                command = command[index:]
            calls.append([*args[:3], *command] if args[:2] == ["sudo", "-u"] else list(command))
            if command == ["claude", "auth", "status", "--json"]:
                return subprocess.CompletedProcess(args, 0, stdout=json.dumps({"loggedIn": True}) + "\n")
            if command == ["claude"]:
                cwd = str(kwargs["cwd"])
                claude_config = owner_home / ".claude.json"
                try:
                    payload = json.loads(claude_config.read_text(encoding="utf-8"))
                except OSError:
                    payload = {}
                projects = payload.setdefault("projects", {})
                projects[cwd] = {"hasTrustDialogAccepted": True}
                claude_config.write_text(json.dumps(payload) + "\n", encoding="utf-8")
                return subprocess.CompletedProcess(args, 0)
            return subprocess.CompletedProcess(args, 1, stderr="unexpected command\n")

        # The account's own first run is complete; no directory is trusted yet.
        # This case is about collecting that trust and keeping it (SYRD-191).
        _mark_first_run_setup_complete(owner_home, config, clis={"claude"}, trust=False)
        first_messages: list[str] = []
        first_report = team_launcher.run_first_run_auth_phase(
            config,
            owner_user="otto-agent",
            owner_home=owner_home,
            runner=runner,
            print_func=first_messages.append,
        )
        calls_after_first = list(calls)
        second_messages: list[str] = []
        second_report = team_launcher.run_first_run_auth_phase(
            config,
            owner_user="otto-agent",
            owner_home=owner_home,
            runner=runner,
            print_func=second_messages.append,
        )

    assert first_report == team_launcher.FirstRunAuthReport({}, [])
    assert second_report == team_launcher.FirstRunAuthReport({}, [])
    assert calls_after_first == [
        ["sudo", "-u", "otto-agent", "claude", "auth", "status", "--json"],
        ["sudo", "-u", "otto-agent", "claude"],
    ]
    assert calls == [
        *calls_after_first,
        ["sudo", "-u", "otto-agent", "claude", "auth", "status", "--json"],
    ]
    assert call_kwargs[1].get("cwd") == str(tmp_path / "worktrees" / "research")
    assert first_messages[-1] == (
        f"switchyard: claude will now run in {tmp_path / 'worktrees' / 'research'} as this "
        "project's owner so it can be trusted once for research. Answer the trust prompt; the "
        "terminal comes back on its own once the answer is recorded."
    )
    assert first_messages[:-1] == [
        "switchyard: first-run setup manifest for owner user otto-agent: "
        "0 login step(s), 0 provider setup step(s), 1 folder trust step(s), 0 codex hook approval(s), 0 missing CLI(s)",
        f"switchyard: folder trust claude: role research at {tmp_path / 'worktrees' / 'research'}; "
        "recurs per project/workdir even when the owner user is reused; "
        "interactive repository trust today, not account login",
    ]
    assert second_messages == []

def test_first_run_setup_manifest_prints_every_step_before_first_interactive_command() -> None:
    with tempfile.TemporaryDirectory(prefix="pgu-first-run-manifest-order.") as tmp:
        tmp_path = Path(tmp)
        owner_home = tmp_path / "home" / "otto-agent"
        owner_home.mkdir(parents=True)
        _write_codex_first_run_hooks(owner_home)
        config_path = _write_first_run_auth_config(
            tmp_path,
            roles=[
                ("director", "claude"),
                ("research", "claude"),
                ("ops", "codex"),
                ("inspector", "agy"),
            ],
        )
        _mark_first_run_roles_detached(config_path, "research")
        config = load_project_config("otto", config_path)
        events: list[tuple[str, list[str] | str]] = []

        class EventRunner(FirstRunAuthRunner):
            def __call__(self, args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
                events.append(("run", args))
                return super().__call__(args, **kwargs)

        runner = EventRunner()

        def print_func(message: str) -> None:
            events.append(("print", message))

        report = team_launcher.run_first_run_auth_phase(
            config,
            owner_user="otto-agent",
            owner_home=owner_home,
            runner=runner,
            print_func=print_func,
        )

    assert report.unauthenticated_roles == {}
    # Every configured role's worktree, visible or detached, and one action for
    # each: this is the manifest an operator reads to know what they are about
    # to be asked, so it has to name all of it (SYRD-191).
    assert report.untrusted_roles == [
        ("claude", "director", str(tmp_path / "worktrees" / "director")),
        ("claude", "research", str(tmp_path / "worktrees" / "research")),
        # Codex asks "Trust this folder?" too (measured on 0.156.1, SYRD-279).
        ("codex", "ops", str(tmp_path / "worktrees" / "ops")),
        ("agy", "inspector", str(tmp_path / "worktrees" / "inspector")),
    ]
    printed = [value for kind, value in events if kind == "print"]
    # The manifest is printed in full first; each foreground step then says what
    # it is about to do with the terminal, immediately before taking it.
    instructions = [line for line in printed if "will now run in" in line]
    # The provider's first run and four worktrees' trust, plus one for each
    # sign-in that actually ran.
    steps = [line for line in instructions if "to sign in. " not in line]
    assert len(steps) == 5, steps
    # This fake records nothing, so every login still runs after its re-read:
    # Claude, Codex and agy, each announced (SYRD-221 UAT, test9).
    sign_ins = [line for line in instructions if "to sign in. " in line]
    assert [line.split("switchyard: ", 1)[1].split(" ", 1)[0] for line in sign_ins] == [
        "claude", "codex", "agy",
    ], sign_ins
    # The User answers the provider's own prompts and nothing else.
    assert all("comes back on its own" in line for line in instructions), instructions
    assert not any("/exit" in line for line in instructions), instructions
    printed = [line for line in printed if "will now run in" not in line]
    assert printed == [
        "switchyard: first-run setup manifest for owner user otto-agent: "
        "3 login step(s), 1 provider setup step(s), 4 folder trust step(s), "
        "2 codex hook approval(s), 0 missing CLI(s)",
        "switchyard: login claude: roles director, research; "
        "interactive account setup running claude auth login as otto-agent",
        "switchyard: login codex: roles ops; interactive account setup running codex login as otto-agent",
        "switchyard: login agy: roles inspector; interactive account setup running agy as otto-agent",
        "switchyard: provider setup claude: roles director, research; this account has not "
        "completed Claude's own first run (theme, security notes, folder trust); it runs after the "
        "sign-in, so it does not ask to sign in again -- measured on Claude Code 2.1.318 (SYRD-782) "
        "-- and it is what every pane opens until it is done; interactive first run of claude as "
        "otto-agent, once for every role that uses it",
        f"switchyard: folder trust claude: role director at {tmp_path / 'worktrees' / 'director'}; "
        "recurs per project/workdir even when the owner user is reused; "
        "interactive repository trust today, not account login",
        f"switchyard: folder trust claude: role research at {tmp_path / 'worktrees' / 'research'}; "
        "recurs per project/workdir even when the owner user is reused; "
        "interactive repository trust today, not account login",
        f"switchyard: folder trust codex: role ops at {tmp_path / 'worktrees' / 'ops'}; "
        "recurs per project/workdir even when the owner user is reused; "
        "interactive repository trust today, not account login",
        f"switchyard: folder trust agy: role inspector at {tmp_path / 'worktrees' / 'inspector'}; "
        "recurs per project/workdir even when the owner user is reused; "
        "interactive repository trust today, not account login",
        "switchyard: manual security approval: "
        "codex hook trust needs 2 approvals for owner user otto-agent; run /hooks once as that owner, in `codex` started in a terminal or in a Codex pane restarted since the hooks "
        "changed; a pane that was already running keeps the approval to itself. "
        "This trust is shared by affected Codex roles: ops. "
        "Approvals: session_start (new project, never trusted); stop (new project, never trusted)",
    ]
    first_interactive_index = next(
        index
        for index, (_kind, value) in enumerate(events)
        if isinstance(value, list) and value[-3:] == ["claude", "auth", "login"]
    )
    # The MANIFEST is printed in full before anything interactive starts, which
    # is what lets an operator see every step they are about to be asked for.
    # The per-step instructions come later by design: each one is said
    # immediately before that step takes the terminal (SYRD-191).
    last_manifest_print_index = max(
        index
        for index, (kind, value) in enumerate(events)
        if kind == "print" and "will now run in" not in str(value)
    )
    assert last_manifest_print_index < first_interactive_index
    # And each step that takes the terminal for an interactive flow -- the
    # provider's own first run, each sign-in, and each worktree's trust -- is
    # announced immediately before it, not after. Sign-ins used to be exempt,
    # on the grounds that a login returns on its own. test9 showed the cost:
    # `codex login` started silently under a finished Claude's trust question,
    # and the User answered that question into it (SYRD-221 UAT).
    for index, (kind, value) in enumerate(events):
        if kind == "print" and "will now run in this terminal as" in str(value) and "to sign in. " in str(value):
            cli = str(value).split("switchyard: ", 1)[1].split(" ", 1)[0]
            ran = next(v for k, v in events[index + 1:] if k == "run")
            # The command itself, wherever the environment wrapping ends.
            assert cli in ran, (value, ran)
            command = ran[len(ran) - 1 - ran[::-1].index(cli):]
            assert "status" not in command and command[1:2] != ["models"], (value, command)
    first_instruction_index = min(
        index
        for index, (kind, value) in enumerate(events)
        if kind == "print" and "will now run in" in str(value)
    )
    first_terminal_taking_index = next(
        index
        for index, (_kind, value) in enumerate(events)
        if isinstance(value, list) and value[-1:] == ["claude"]
    )
    assert first_instruction_index < first_terminal_taking_index

def test_first_run_trust_matches_configured_symlink_path_without_reprompting() -> None:
    with tempfile.TemporaryDirectory(prefix="pgu-first-run-trust-path.") as tmp:
        tmp_path = Path(tmp)
        owner_home = tmp_path / "home" / "otto-agent"
        owner_home.mkdir(parents=True)
        target = tmp_path / "real-worktree"
        target.mkdir()
        link = tmp_path / "linked-worktree"
        link.symlink_to(target, target_is_directory=True)
        config_path = _write_first_run_auth_config(tmp_path, roles=[("director", "claude")])
        raw = json.loads(config_path.read_text(encoding="utf-8"))
        raw["roles"][0]["detached"] = True
        raw["roles"][0].pop("slot", None)
        raw["roles"][0]["workdir"] = str(link)
        config_path.write_text(json.dumps(raw) + "\n", encoding="utf-8")
        config = load_project_config("otto", config_path)
        owner_home.joinpath(".claude.json").write_text(
            # Claude's own first run is recorded beside the trust map, and this
            # case is about the trust map matching a symlinked workdir without
            # asking again (SYRD-191).
            json.dumps(
                {
                    "hasCompletedOnboarding": True,
                    "theme": "dark",
                    "projects": {str(link): {"hasTrustDialogAccepted": True}},
                }
            )
            + "\n",
            encoding="utf-8",
        )
        runner = FirstRunAuthRunner()
        runner.login_seen.add("claude")
        messages: list[str] = []

        report = team_launcher.run_first_run_auth_phase(
            config,
            owner_user="otto-agent",
            owner_home=owner_home,
            runner=runner,
            print_func=messages.append,
        )

    assert report == team_launcher.FirstRunAuthReport({}, [])
    assert messages == []
    assert runner.calls == [["sudo", "-u", "otto-agent", "claude", "auth", "status", "--json"]]

def test_first_run_auth_phase_declined_login_reports_affected_roles_without_aborting() -> None:
    with tempfile.TemporaryDirectory(prefix="pgu-first-run-auth.") as tmp:
        tmp_path = Path(tmp)
        owner_home = tmp_path / "home" / "otto-agent"
        owner_home.mkdir(parents=True)
        config = load_project_config(
            "otto",
            _write_first_run_auth_config(tmp_path, roles=[("ops", "codex"), ("main", "codex")]),
        )
        messages: list[str] = []
        runner = FirstRunAuthRunner(authenticated_after_login=False)

        # Its worktrees' folder trust is already answered: this case is about the
        # declined login, and Codex has its own trust step (SYRD-279).
        _record_codex_trust(owner_home, config)
        report = team_launcher.run_first_run_auth_phase(
            config,
            owner_user="otto-agent",
            owner_home=owner_home,
            runner=runner,
            print_func=messages.append,
        )

    assert report.unauthenticated_roles == {"codex": ["ops", "main"]}
    assert report.missing_cli_roles == {}
    assert report.untrusted_roles == []
    output: list[str] = []
    team_launcher.report_first_run_auth_warnings(report, print_func=output.append)
    assert output == ["warning: switchyard: codex is still unauthenticated; affected roles: ops, main"]

def main() -> int:
    run_team_launcher_tests(globals(), first=())
    print("team_launcher_first_run_hermes_test: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
