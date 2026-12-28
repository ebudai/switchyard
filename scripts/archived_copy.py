"""No project command acts on the copy of a project left behind by a move (SYRD-1085).

A project moved into its VM leaves an archived copy on the host, marked in root's registry record
(`tenant_placement`). Its configuration is as it was at the move, but its board address still answers: the VM's
supervisor forwards that port to the live board (SYRD-907). So a command that loaded the archived configuration
compared an old project with the live board, and could have started a second Director against it.

`switchyard_main` asks `refusal` once, before it hands any verb on, and `team-launcher` asks it for the project it
was given. The answer is a refusal for every verb, a new one included, unless it is listed here:

- `IN_THE_VM`: the verbs that already do their work in the VM. A bare `switchyard <slug>` is one too.
- `CROSSES`: `attach` goes into the VM for a project that runs there (SYRD-1094), when the host holds its VM's record.
- `READS`: `status` lists what this machine holds, and `rollout-log` reads root's own journal of it. Neither acts on
  the archived configuration. (`onboarding-readiness` takes no project: it reads every registered one's board.)
- `NOT_OF_A_PROJECT`: `new` and `register` name a project that is not there yet, and refuse one that is.

Moving a project back (`switchyard-project-vm-migrate to-host`) is its own program. It reads the archived copy, and
does not come through here.

A project created in its own VM (SYRD-908) has no copy here to refuse for, and a command that changes what a role
runs said only that there is no such project. Those commands are refused the same way (`ROLE_COMMANDS`, SYRD-1094).

A refusal changes nothing and prints the command that does the work where the project runs. It is printed before
sudo or pkexec is asked for anything (`switchyard_invocation_requires_root`).
"""

from __future__ import annotations

import json
import os
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Sequence

from scripts import tenant_placement

IN_THE_VM = frozenset({
    "start", "stop", "restart", "recover-display", "vm", "vm-upgrade", "vm-restart", "vm-install-release", "vm-resize",
    "paste-image",
})
CROSSES = frozenset({"attach"})
READS = frozenset({"status", "rollout-log"})
NOT_OF_A_PROJECT = frozenset({"new", "register"})

#: Verbs that change what a role runs, and name the project first.
ROLE_COMMANDS = frozenset({"reconcile-role-models", "restart-role", "set-role-runtime"})

#: Verbs that work only from the project's own Director pane: they refuse root, or prove the calling pane.
DIRECTORS_PANE = frozenset({
    "finish-upgrade", "adopt-conversation", "privileged-action", "worker-pool", "ephemeral", "present", "role-prompt",
    "design-stage", "router-role", "detective-role", "documentation-gate", "publisher", "research-stage", "plan-gate",
    "set-role-runtime",
})
#: Verbs that are an operator's decision, and refuse any elevation but pkexec's.
THROUGH_PKEXEC = frozenset({
    "repair-boundary", "rebind-workflow-panes", "rebind-director", "break-glass", "adopt-workflow", "migrate-workflow",
    "set-commercial",
})


@dataclass(frozen=True)
class Registered:
    """One project root has registered on this machine: its names, and where it was moved to ('' for one here)."""

    slug: str
    names: frozenset[str]
    moved_to: str = ""
    at: str = ""


def registered(registry_dir: Path | None = None) -> list[Registered]:
    """Every project in root's registry here. An entry that cannot be read is not one; its command says why itself."""
    from scripts.project_resolution import _project_name_selector_slugs

    try:
        paths = sorted(tenant_placement._registry(registry_dir).glob("*.json"))
    except OSError:
        return []
    found = []
    for path in paths:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(raw, dict) or raw.get("schema") != tenant_placement.REGISTRY_SCHEMA:
            continue
        name = str(raw.get("name") or "").strip()
        names = {path.stem.casefold()}
        if name:
            names |= {name.casefold(), *_project_name_selector_slugs(name)}
        held = tenant_placement.placement(path.stem, registry_dir)
        found.append(Registered(path.stem, frozenset(names), str(held.get("moved_to") or ""), str(held.get("at") or "")))
    return found


def named(argv: Sequence[str], *, environ: Mapping[str, str] | None = None,
          registry_dir: Path | None = None) -> Registered | None:
    """The moved project `argv` is aimed at, or None.

    The first word that names a registered project decides, so a role that happens to share a moved project's name is
    not taken for it. A display name may be several words. `--project X` comes first where it is given, and with no
    project named at all, the pane's own (`TICKET_BOARD_PROJECT`), as those verbs read them.
    """
    projects = registered(registry_dir)
    if not any(project.moved_to for project in projects):
        return None
    words = [str(word) for word in argv[1:]]

    def match(text: str) -> Registered | None:
        wanted = text.strip().casefold()
        return next((project for project in projects if wanted and wanted in project.names), None)

    chosen: list[str] = []
    for index, word in enumerate(words):
        option, _, value = word.partition("=")
        if len(option) > 3 and "--project".startswith(option):
            chosen.append(value if value else " ".join(words[index + 1:index + 2]))
    every = [word for word in words if not word.startswith("-")]
    # Words right after an option may be its value (`--reason syrd sapi`), so they are asked last.
    clear = [word for index, word in enumerate(words) if not word.startswith("-")
             and not (index and words[index - 1].startswith("--") and "=" not in words[index - 1])]
    runs = [" ".join(plain[start:end]) for plain in (clear, every)
            for start in range(len(plain)) for end in range(len(plain), start, -1)]
    for text in (*chosen, *runs):
        project = match(text)
        if project is not None:
            return project if project.moved_to else None
    if argv and argv[0].casefold() in DIRECTORS_PANE:
        project = match(str((os.environ if environ is None else environ).get("TICKET_BOARD_PROJECT") or ""))
        return project if project is not None and project.moved_to else None
    return None


def _vm_recorded(slug: str) -> bool:
    """Whether this host holds a record it believes of the slug's VM, which is what crossing into it needs."""
    from scripts import project_vm_panes

    return bool(project_vm_panes.vm_project(slug))


def only_in_a_vm(selection: str, *, registry_dir: Path | None = None) -> bool:
    """Whether `selection` is a project created in its own VM (SYRD-908): one that holds a VM, and has no copy here."""
    from scripts import project_vm_panes

    wanted = selection.strip().casefold()
    return bool(project_vm_panes.vm_project(selection)) and not any(
        wanted in project.names for project in registered(registry_dir))


def refusal(argv: list[str], *, environ: Mapping[str, str] | None = None, registry_dir: Path | None = None) -> str:
    """Why this command must not run on the archived copy it is aimed at, with the one that does the work; or ''."""
    from scripts import team_launcher as launcher

    options = argv[:argv.index("--")] if "--" in argv else argv
    if not argv or any(word in ("-h", "--help") for word in options):
        return ""
    verb = argv[0].casefold()
    if verb not in launcher.SWITCHYARD_COMMANDS or verb in IN_THE_VM | READS | NOT_OF_A_PROJECT:
        return ""
    project = named(argv, environ=environ, registry_dir=registry_dir)
    if project is None:
        if verb in ROLE_COMMANDS and len(argv) > 1 and only_in_a_vm(argv[1], registry_dir=registry_dir):
            slug = argv[1].strip()
            return "\n".join([f"switchyard: {slug} runs in its own VM, so `switchyard {argv[0]}` does nothing here. "
                              "Nothing was changed.", *there(slug, verb, list(argv))])
        return ""
    if verb in CROSSES and project.moved_to == "vm" and _vm_recorded(project.slug):
        return ""
    lines = [_said(project.slug, project.moved_to, project.at, f"switchyard {argv[0]}")]
    if project.moved_to != "vm":
        lines.append(f"switchyard: run it on the host: `{shlex.join(['switchyard', *argv])}`")
    else:
        lines += there(project.slug, verb, list(argv))
    return "\n".join(lines)


def launcher_refusal(slug: str, *, registry_dir: Path | None = None) -> str:
    """The same, for `team-launcher <slug>`, which starts panes and changes a configuration by its own words; or ''.

    With `--config` the slug comes as it was typed, and the loader takes it in any case: so does this."""
    slug = slug.strip().lower()
    held = tenant_placement.placement(slug, registry_dir)
    if not held:
        return ""
    return (_said(slug, held["moved_to"], str(held.get("at") or ""), "team-launcher")
            + f"\nswitchyard: open it where it runs, from the host: `switchyard {slug}`")


def _said(slug: str, moved_to: str, at: str, command: str) -> str:
    return (f"switchyard: {slug} runs {'in its own VM' if moved_to == 'vm' else 'on the host'} since {at or 'its move'}; "
            f"the copy here is archived, and `{command}` does not act on it. Nothing was changed.")


def there(slug: str, verb: str, argv: list[str]) -> list[str]:
    """What to run instead, for a project in its VM: one exact command."""
    typed = shlex.join(["switchyard", *argv])
    through = ["switchyard", "vm", slug, "--", "sudo"]
    if verb == "teardown":
        return [f"switchyard: to remove the project itself, its live board included, run "
                f"`{shlex.join([*through, 'switchyard', *argv])}`. To remove only this archived copy there is no "
                "command: it is the way back to the host"]
    if verb == "present" and [word.casefold() for word in argv[2:]] == ["recover", "director"]:
        return [f"switchyard: run `switchyard recover-display {slug}`"]
    if verb in DIRECTORS_PANE:
        lines = [f"switchyard: run it in {slug}'s Director pane: `{typed}`"]
        options = {word.partition("=")[0] for word in argv if word.startswith("--")}
        if verb == "set-role-runtime" and "--model" in options and options <= {"--model", "--cli", "--dry-run"}:
            # The one switch root may make (`stopped_project_model_repair.check_repair`, SYRD-593).
            lines.append("switchyard: only if its Director and that role are both stopped, and only the model changes, "
                         f"run it as root there: `{shlex.join([*through, 'switchyard', *argv])}`")
        return lines
    if verb in THROUGH_PKEXEC:
        through.append("pkexec")
    lines = [f"switchyard: run it there: `{shlex.join([*through, 'switchyard', *argv])}`"]
    if any(word.startswith(("/", "./", "../", "~")) or "=/" in word for word in argv[1:]):
        lines.append("switchyard: a path in it is read in the VM, not here")
    return lines
