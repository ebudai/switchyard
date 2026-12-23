"""Construct and configure owner-side display sessions for worker slots.

This owner probes a worker, builds its proxy/status pane, locks the outer and
cross-account tmux transport, labels the slot, and installs its recovery hook.
Callers decide mapping, viewer, live recovery and desktop handoff.
"""

from __future__ import annotations

import hashlib
import json
import shlex
import subprocess
from pathlib import Path
from typing import Any, Callable, Mapping

from scripts import team_launcher
from scripts.presentation_runtime_assignments import _exact_tmux_target
from scripts.ticket_board.tmux_target import exact_tmux_target

DIRECTOR_ROLE = "director"
#: The key table a display slot's clients are put in: one that has no bindings,
#: so every key falls through to the pane instead of reaching tmux. Naming a
#: table that was never created is deliberate and sufficient -- a lookup that
#: finds nothing is what makes the client incapable of a tmux command.
DISPLAY_KEY_TABLE = "switchyard-display"
# SYRD-969: a crossing `switchyard attach` reaches the worker through a session of its own, grouped with the worker's
# (the same windows), whose root table binds only Ctrl-b, to a table that binds only d, to detach-client.
ATTACH_KEY_TABLE = "switchyard-attach"
ATTACH_DETACH_TABLE = "switchyard-attach-detach"
ATTACH_DETACH_KEYS = "Ctrl-b d"



def display_session_name(project: str, slot: int) -> str:
    return f"{project}-display-{slot}"


def _role_by_name(config: team_launcher.ProjectConfig, role_name: str) -> team_launcher.RoleConfig | None:
    return next((role for role in config.roles if role.role == role_name), None)


def _session_exists(
    session: str,
    *,
    runner: Callable[..., subprocess.CompletedProcess[Any]],
) -> bool:
    return runner(
        ["tmux", "has-session", "-t", _exact_tmux_target(session)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ).returncode == 0


def _role_status(
    config: team_launcher.ProjectConfig,
    role_name: str,
    *,
    runner: Callable[..., subprocess.CompletedProcess[Any]],
) -> dict[str, Any]:
    role = _role_by_name(config, role_name)
    if role is None:
        return {"role": role_name, "state": "removed", "live": False, "resumable": False}
    session_probe = runner(
        ["tmux", "has-session", "-t", _exact_tmux_target(role.tmux_session)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    live = session_probe.returncode == 0
    if not live:
        error = str(getattr(session_probe, "stderr", "") or "").strip()
        missing_markers = (
            "can't find session",
            "no server running",
            "failed to connect to server",
            "no such file or directory",
        )
        if error and not any(marker in error.lower() for marker in missing_markers):
            raise RuntimeError(
                f"tmux could not query {role_name}'s configured server: {error}"
            )
    pane_dead = False
    if live:
        proc = runner(
            ["tmux", "display-message", "-p", "-t", _exact_tmux_target(role.target), "#{pane_dead}"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        pane_dead = proc.returncode != 0 or str(getattr(proc, "stdout", "") or "").strip() == "1"
    resumable = bool(_recorded_session_id(config, role))
    state = "live" if live and not pane_dead else "dead" if live else "missing"
    return {"role": role_name, "state": state, "live": live and not pane_dead, "resumable": resumable}


def _recorded_session_id(config: team_launcher.ProjectConfig, role: team_launcher.RoleConfig) -> str:
    """The role's resume id, for its slot's label: as root for the owner by descriptor, never through a link the
    tenant left at its record or above it -- one root refuses labels the slot not resumable (SYRD-612)."""
    session_dir = team_launcher.role_session_dir(config, role)
    if not team_launcher.root_writes_for(config.run_as_user):
        return team_launcher.session_id_for_role(role, session_dir)
    try:
        data = team_launcher.read_owner_bytes(config.run_as_user, session_dir / team_launcher.session_file_name(role.target))
        parsed = json.loads(data.decode("utf-8")) if data is not None else None
    except (OSError, ValueError, SystemExit):
        return ""
    if not isinstance(parsed, dict) or str(parsed.get("target") or "") != role.target:
        return ""
    return str(parsed.get("session_id") or "").strip()


def _worker_has_independent_client(
    role: team_launcher.RoleConfig,
    *,
    presentation_ttys: set[str],
    runner: Callable[..., subprocess.CompletedProcess[Any]],
) -> bool:
    """True when a client outside presentation already displays this worker."""
    proc = runner(
        [
            "tmux", "list-clients", "-t", _exact_tmux_target(role.tmux_session),
            "-F", "#{client_tty}",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    if proc.returncode != 0:
        return False
    return any(
        tty.strip() and tty.strip() not in presentation_ttys
        for tty in str(getattr(proc, "stdout", "") or "").splitlines()
    )


def display_lock_options() -> tuple[tuple[str, str], ...]:
    """The session options that make an attached display client input-only.

    Attaching a client to a session hands it that session's key tables, and
    exact-target selection constrains only which session is attached: it says
    nothing about what the client may then do. With the tenant owner's default
    prefix still live, a desktop user given a display slot can press prefix-c
    for a shell in the owner's account, prefix-colon for a tmux command prompt,
    or prefix-s to switch to any other session on that server -- including
    another project's, when two share an owner (SYRD-65 review).

    Three options close it, and all three are needed. Both prefixes go, so the
    prefix table is unreachable. The key table goes too, because the root table
    is still consulted without a prefix and an owner whose tmux.conf carries
    any `bind -n` would keep exactly one of those bindings live; pointing the
    session at a table with no bindings in it leaves nothing to find. What is
    left is a client whose keys all fall through to the pane, which is the
    proxy attached to the worker -- so ordinary typing still reaches the role.
    """
    return (("prefix", "None"), ("prefix2", "None"), ("key-table", DISPLAY_KEY_TABLE))


def display_lock_commands(session: str) -> tuple[list[str], ...]:
    """`tmux` argv that locks one display session's transport."""
    return tuple(
        ["tmux", "set-option", "-t", _exact_tmux_target(f"{session}:"), option, value]
        for option, value in display_lock_options()
    )


def locked_attach_commands(role: team_launcher.RoleConfig, session: str) -> tuple[list[str], ...]:
    """`tmux` argv, run as the worker's account, that make `session` the place a crossing attach lands (SYRD-969).

    The worker's own session keeps exactly what a display slot gave it: its options are every client's, a display
    slot's nested client among them, so a detach key there would be a display slot's too. This session is grouped
    with the worker's -- the same windows -- and has options of its own: no prefix, so the global prefix table and its
    shell-opening bindings are unreachable, and a root table holding one binding, Ctrl-b, to a table holding one, d,
    to detach-client. Nothing else is bound, so nothing else runs a command as the worker's account. The session goes
    when its client detaches (destroy-unattached, set once it is attached: set before, tmux removes it at once).
    """
    target = _exact_tmux_target(f"{session}:")
    return (
        ["tmux", "new-session", "-d", "-t", _exact_tmux_target(role.tmux_session), "-s", session],
        *(["tmux", "set-option", "-t", _exact_tmux_target(f"{session}:"), option, value]
          for option, value in (("prefix", "None"), ("prefix2", "None"), ("key-table", ATTACH_KEY_TABLE))),
        ["tmux", "bind-key", "-T", ATTACH_KEY_TABLE, "C-b", "switch-client", "-T", ATTACH_DETACH_TABLE],
        ["tmux", "bind-key", "-T", ATTACH_DETACH_TABLE, "d", "detach-client"],
        ["tmux", "set-hook", "-t", _exact_tmux_target(f"{session}:"), "client-attached",
         f"set-option -t {target} destroy-unattached on"],
    )


def prepare_locked_attach(
    config: team_launcher.ProjectConfig,
    role: team_launcher.RoleConfig,
    *,
    caller: str,
    runner: Callable[..., subprocess.CompletedProcess[Any]],
    token: str,
) -> tuple[str, Callable[..., subprocess.CompletedProcess[Any]]]:
    """Make a crossing attach's own session on the worker's server, as the worker's account; its name and the runner
    that reaches that server. Raises RuntimeError, naming why, when tmux refuses any step."""
    worker = team_launcher.role_run_as_user(config, role)
    run = runner if caller == worker else team_launcher._owner_process_runner(owner_user=worker, runner=runner)
    session = f"{role.tmux_session}-attach-{token}"
    for step, args in enumerate(locked_attach_commands(role, session)):
        done = run(args, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        if done.returncode != 0:
            if step:  # SYRD-973: made but not secured -- the server's prefix, no hook -- so it goes before the refusal
                run(["tmux", "kill-session", "-t", _exact_tmux_target(session)], stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL)
            raise RuntimeError(str(getattr(done, "stderr", "") or "").strip() or f"{args[1]} failed")
    return session, run


def _proxy_client_flags(observer: bool) -> str:
    # A display slot is the worker's only client in the ordinary presentation
    # topology, so it must keep sizing that worker: otherwise the worker stops
    # following the presentation window and leaves unused space in the slot.
    # When the worker is already visible in a client of its own, the slot is a
    # second observer instead and must not resize what that client shows.
    flags = ["!no-detach-on-destroy"]
    if observer:
        flags.insert(0, "ignore-size")
    return ",".join(flags)


def worker_attach_argv(
    config: team_launcher.ProjectConfig,
    role: team_launcher.RoleConfig,
    *,
    observer: bool,
    caller: str | None = None,
    session: str | None = None,
) -> list[str]:
    """The one argv that attaches a terminal to a role's live worker session.

    Display slots and `switchyard attach` share it deliberately. It is the only
    place that decides whether reaching a worker crosses a Unix account, and a
    second copy of that decision is a second thing to get wrong. `caller` is the
    account running the attach: a display slot runs as the project owner (the
    default); `switchyard attach` names whoever ran it -- root under sudo, or the
    User's own account -- so a shared-account tenant is reached as its owner
    rather than in the caller's empty tmux (SYRD-964).

    `session` is the session to attach, the worker's own unless a crossing
    attach made one of its own (SYRD-969, `prepare_locked_attach`).

    `TMUX=` is cleared because the caller may itself be inside tmux, and tmux
    refuses to nest without it.
    """
    argv = ["env", "TMUX="]
    if _attach_crosses_account(config, role, caller):
        # The caller is not the worker's account. Historical migrated tenants
        # keep one tmux server per role, and the project owner crosses that
        # boundary through the preinstalled role-control grant, which permits
        # only tmux as the configured role account: no root shell and no
        # arbitrary program. Root under sudo, or another account, reaching a
        # shared-account tenant's owner takes the same path (SYRD-964).
        argv.extend(
            [
                "/usr/bin/sudo", "-n", "-u",
                team_launcher.role_run_as_user(config, role),
                "/usr/bin/tmux",
            ]
        )
    else:
        # Shared-account tenants (including legacy PGU and SYRD-69 process
        # authority projects) keep the zero-artifact direct path.
        argv.append("tmux")
    argv.extend(
        ["attach", "-f", _proxy_client_flags(observer), "-t", _exact_tmux_target(session or role.tmux_session)]
    )
    return argv


def _attach_crosses_account(
    config: team_launcher.ProjectConfig, role: team_launcher.RoleConfig, caller: str | None = None
) -> bool:
    """Whether the account attaching (`caller`, else the project owner) is not the one the worker runs as."""
    worker_account = team_launcher.role_run_as_user(config, role)
    owner_account = (config.run_as_user or team_launcher.current_user_name()).strip()
    return bool(worker_account and worker_account != (caller or owner_account).strip())


def _proxy_crosses_account(
    config: team_launcher.ProjectConfig, role: team_launcher.RoleConfig
) -> bool:
    """A display slot's crossing: it runs as the project owner."""
    return _attach_crosses_account(config, role)


def _proxy_command(
    config: team_launcher.ProjectConfig,
    role_name: str | None,
    role_status: Mapping[str, Any],
    *,
    observer: bool = False,
) -> tuple[str, str]:
    if role_name is None:
        message = f"{config.project}: display slot hidden"
        return str(Path.home()), _status_command(message)
    role = _role_by_name(config, role_name)
    if role is not None and role_status.get("live"):
        recovery = _recovery_instruction(config, role_name)
        message = f"{config.project}: {role_name} disconnected; use `{recovery}`"
        attach = shlex.join(worker_attach_argv(config, role, observer=observer))
        script = f"{attach}; {_status_script(message)}"
        return role.workdir, shlex.join(["sh", "-lc", script])
    state = role_status.get("state", "unavailable")
    recovery = " (resume available)" if role_status.get("resumable") else ""
    message = (
        f"{config.project}: {role_name} is {state}{recovery}; "
        f"use `{_recovery_instruction(config, role_name)}`"
    )
    return role.workdir if role is not None else str(Path.home()), _status_command(message)


def _recovery_instruction(config: team_launcher.ProjectConfig, role_name: str) -> str:
    """The command the person reading this slot can actually run.

    A disconnected DIRECTOR slot is the catch-22 this exists for: the screen
    used to name `switchyard present <project> recover director`, which is
    gated to the Director pane that had just gone away, so the desktop operator
    reading it was told to run the one command they could not (SYRD-239). They
    get the operator entry point instead.

    Every other slot keeps the Director's own command, because for those the
    Director is still attached and it is still their call.
    """
    if (role_name or "").strip().lower() == DIRECTOR_ROLE:
        return f"switchyard recover-display {config.project}"
    return f"switchyard present {config.project} recover {role_name}"


def _status_script(message: str) -> str:
    """A slot's status screen: the message at the top, redrawn on every resize.

    Printed once and left, a message is reflowed by tmux when its slot is
    resized, and tmux keeps the cursor row -- so a slot narrowed after the
    message was drawn pushes its first line into history, and the person reads
    "over app`" with the recovery command scrolled away. Slots follow their
    window now, so they are resized whenever it is (SYRD-221 UAT, test12).
    Trapping WINCH redraws it instead; checked under bash and dash, Ubuntu's
    /bin/sh, with one sleeping child whatever the number of resizes.
    """
    return (
        f"show() {{ printf '\\033[H\\033[2J%s\\n' {shlex.quote(message)}; }}; trap show WINCH; show; "
        "while :; do sleep 2147483647 & pid=$!; wait $pid; kill $pid 2>/dev/null; done"
    )


def _status_command(message: str) -> str:
    return shlex.join(["sh", "-lc", _status_script(message)])


def _recovery_hook_index(project: str, slot: int) -> int:
    digest = hashlib.blake2s(f"{project}:{slot}".encode("utf-8"), digest_size=4).digest()
    return int.from_bytes(digest, "big") & 0x7FFFFFFF


def _configure_recovery_hook(
    config: team_launcher.ProjectConfig,
    slot: int,
    role_name: str | None,
    role_status: Mapping[str, Any],
    *,
    runner: Callable[..., subprocess.CompletedProcess[Any]],
) -> None:
    hook = f"session-closed[{_recovery_hook_index(config.project, slot)}]"
    if role_name is None or not role_status.get("live"):
        proc = runner(["tmux", "set-hook", "-gu", hook])
    else:
        role = _role_by_name(config, role_name)
        assert role is not None
        message = (
            f"{config.project}: {role_name} disconnected; use "
            f"`{_recovery_instruction(config, role_name)}`"
        )
        session = display_session_name(config.project, slot)
        respawn = shlex.join(
            [
                "respawn-pane", "-k", "-t", _exact_tmux_target(f"{session}:0.0"),
                "-c", role.workdir, _status_command(message),
            ]
        )
        # And the split says so: its header follows what the slot now shows (SYRD-733).
        relabel = display_slot_terminal_title_commands(
            config, session, display_slot_split_title(config, slot, role_name, {"state": "disconnected"})
        )[1]
        respawn = f"{respawn} ; {shlex.join(relabel[1:])}"
        condition = f"#{{==:#{{hook_session_name}},{role.tmux_session}}}"
        hook_command = shlex.join(["if-shell", "-F", condition, respawn, ""])
        proc = runner(["tmux", "set-hook", "-g", hook, hook_command])
    if proc.returncode != 0:
        raise RuntimeError(f"tmux could not configure recovery hook for slot {slot} (exit {proc.returncode})")


#: Ends the window title tmux sends and opens the split's own: BEL, then OSC 30, Konsole's escape for one split's
#: title. tmux wraps the whole string in its own `ESC ]0;` ... `BEL`, so what reaches the terminal is the two escapes
#: the pane wrapper sends at start, in the same order (SYRD-733).
SPLIT_TITLE_ESCAPE = "\a\033]30;"


def _terminal_title_text(text: str) -> str:
    """Text as tmux sends it, and only as text: no control character to end an escape early -- the ones a handoff's
    titles are refused for -- and `#` literal in what tmux reads as a format."""
    return team_launcher.PRESENTATION_TITLE_REJECTED.sub(" ", str(text)).replace("#", "##")


def display_slot_split_title(
    config: team_launcher.ProjectConfig, slot: int, role_name: str | None, role_status: Mapping[str, Any]
) -> str:
    """What the split showing this slot calls itself: the role the slot shows now (SYRD-733).

    The pane wrapper names its split once, as the window opens, after the role configured for that slot. A runtime
    swap moves another role into the slot, and the header went on naming the configured one. So the slot says it
    itself, through its own client, every time what it shows changes: the role's label while it runs, the label and
    why not otherwise, and plainly hidden when it shows no role.
    """
    if role_name is None:
        return f"Slot {slot}: hidden"
    role = _role_by_name(config, role_name)
    label = team_launcher.pane_split_title(config, role) if role is not None else role_name
    if role_status.get("live"):
        return label
    return f"{label} ({'disconnected' if role_status.get('state') == 'disconnected' else 'not running'})"


def display_slot_terminal_title_commands(
    config: team_launcher.ProjectConfig, session: str, split_title: str
) -> tuple[list[str], ...]:
    """What a display slot tells the terminal around it to call the window, and the split it is in.

    The project, never the slot. A display slot is a frame around one worker,
    and its pane is attached to by the terminal the User is looking at -- so
    whatever this session sends as a terminal title becomes that window's
    caption. It used to send `<project> slot <n>: <role>`, which is how the
    Konsole caption came to read `syrd slot 1: director` as soon as a pane was
    focused: the pane wrapper had already named the window after the project,
    and tmux overwrote it the moment its client attached (SYRD-141).

    Sent rather than silenced. Turning `set-titles` off would leave whatever
    was last set standing, which is right today only because the wrapper set it
    first; sending the project name means every redraw re-asserts it, so a
    program inside the pane that names the terminal is corrected rather than
    obeyed.

    The slot's own label is not lost: it is on `status-left` and in the
    `@switchyard_slot`/`@switchyard_role` pane options, which is where the
    viewer reads it for its pane borders.

    The split's header goes the same way, after the window's title: OSC 30
    with `split_title`, from `display_slot_split_title`. tmux sends its title
    to every client as it attaches and again whenever this option changes, so
    a swap, a hide, a recovery or a reconnected window relabels the split
    through the client already in it. Nothing types into the worker, and
    nothing writes to a terminal of the desktop account's from outside it
    (SYRD-733).
    """
    target = _exact_tmux_target(f"{session}:")
    title = _terminal_title_text(team_launcher.project_window_title(config))
    return (
        ["tmux", "set-option", "-t", exact_tmux_target(target), "set-titles", "on"],
        [
            "tmux", "set-option", "-t", exact_tmux_target(target), "set-titles-string",
            f"{title}{SPLIT_TITLE_ESCAPE}{_terminal_title_text(split_title)}",
        ],
    )


def _configure_display_session(
    config: team_launcher.ProjectConfig,
    slot: int,
    role_name: str | None,
    *,
    runner: Callable[..., subprocess.CompletedProcess[Any]],
    presentation_ttys: set[str] | None = None,
) -> None:
    session = display_session_name(config.project, slot)
    status = _role_status(config, role_name, runner=runner) if role_name else {"state": "hidden", "live": False}
    role = _role_by_name(config, role_name or "")
    if role is not None and status.get("live"):
        if _proxy_crosses_account(config, role):
            # The desktop-facing display session is already locked, but its
            # pane is a nested client of the role's tmux server.  Lock that
            # transport too before attaching: otherwise the same keystrokes
            # could reach the inner prefix and open a role-account shell or
            # tmux command prompt (SYRD-66).
            for lock_args in display_lock_commands(role.tmux_session):
                lock_proc = runner(lock_args)
                if lock_proc.returncode != 0:
                    raise RuntimeError(
                        f"tmux could not secure the {role_name} proxy transport "
                        f"(exit {lock_proc.returncode})"
                    )
        detach_proc = runner(
            [
                "tmux", "set-option", "-t", _exact_tmux_target(f"{role.tmux_session}:"),
                "detach-on-destroy", "on",
            ]
        )
        if detach_proc.returncode != 0:
            raise RuntimeError(f"tmux could not configure recovery for {role_name} (exit {detach_proc.returncode})")
        # The slot hands the wheel to this nested client, and the role's own
        # session decides what it does: forward it to a program that asked for
        # the mouse, or enter copy mode over the role's scrollback. With mouse
        # off it does neither. A detached start sets it, but a session made by
        # `attach-role` or an older release inherits the server's default, which
        # is off -- live syrd Audit did -- so the slot sets it each time it
        # shows a role (SYRD-389).
        mouse_proc = runner(
            ["tmux", "set-option", "-t", _exact_tmux_target(f"{role.tmux_session}:"), "mouse", "on"]
        )
        if mouse_proc.returncode != 0:
            raise RuntimeError(f"tmux could not turn on the mouse for {role_name} (exit {mouse_proc.returncode})")
    observer = bool(
        role is not None
        and status.get("live")
        and _worker_has_independent_client(
            role,
            presentation_ttys=presentation_ttys if presentation_ttys is not None else set(),
            runner=runner,
        )
    )
    workdir, command = _proxy_command(config, role_name, status, observer=observer)
    if _session_exists(session, runner=runner):
        proc = runner(
            ["tmux", "respawn-pane", "-k", "-t", _exact_tmux_target(f"{session}:0.0"), "-c", workdir, command]
        )
    else:
        proc = runner(
            [
                "tmux", "new-session", "-d", "-x", str(team_launcher.DEFAULT_VIEWER_COLUMNS),
                "-y", str(team_launcher.DEFAULT_VIEWER_ROWS), "-s", session, "-c", workdir, command,
            ]
        )
    if proc.returncode != 0:
        raise RuntimeError(f"tmux could not update display slot {slot} (exit {proc.returncode})")
    label = role_name or "hidden"
    commands = (
        # Before anything else about the slot: a client may attach the moment
        # the session exists, and it must never be one that can drive the
        # owner's tmux server (SYRD-65 review).
        *display_lock_commands(session),
        ["tmux", "set-window-option", "-t", _exact_tmux_target(f"{session}:0"), "remain-on-exit", "on"],
        # The slot is a frame around a worker that draws its own status line.
        # Leaving this one on stacks two status bars in every presentation
        # client, so the label lives in the window title and pane options.
        ["tmux", "set-option", "-t", _exact_tmux_target(f"{session}:"), "status", "off"],
        [
            "tmux", "set-option", "-t", _exact_tmux_target(f"{session}:"),
            "status-left", f" slot {slot}: {label} ",
        ],
        *display_slot_terminal_title_commands(
            config, session, display_slot_split_title(config, slot, role_name, status)
        ),
        [
            "tmux", "set-option", "-p", "-t", _exact_tmux_target(f"{session}:0.0"),
            "@switchyard_project", config.project,
        ],
        [
            "tmux", "set-option", "-p", "-t", _exact_tmux_target(f"{session}:0.0"),
            "@switchyard_slot", str(slot),
        ],
        [
            "tmux", "set-option", "-p", "-t", _exact_tmux_target(f"{session}:0.0"),
            "@switchyard_role", label,
        ],
    )
    for args in commands:
        option_proc = runner(args)
        if option_proc.returncode != 0:
            raise RuntimeError(f"tmux could not label display slot {slot} (exit {option_proc.returncode})")
    _configure_recovery_hook(config, slot, role_name, status, runner=runner)
