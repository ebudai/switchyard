"""Resize a project VM's memory and CPUs (SYRD-1115).

All four values must agree: `mem_mib` and `memlock_mib` in `vm.json`, `MemoryMax` (and `CPUQuota`) in the VM's
systemd unit (remade by `unit_text`, never hand-edited), and `LimitMEMLOCK` on the VM account's user manager
(`user@<uid>.service`). Every check runs before anything is changed.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import pwd
import subprocess
import sys
from pathlib import Path
from typing import Callable

HOST_SETUP = "/opt/switchyard/current/scripts/switchyard-project-vm-host-setup"
LOCK_NAME = "lease.lock"


class ResizeRefusal(Exception):
    """A pre-check refused the resize before anything was changed."""


def host_mem_available_mib(meminfo: Path = Path("/proc/meminfo")) -> int | None:
    """Host MemAvailable in MiB from /proc/meminfo, or None if unreadable."""
    try:
        for line in meminfo.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("MemAvailable:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    return int(parts[1]) // 1024
    except OSError:
        return None
    return None


def _proc_memlock_hard(pid: int, proc: Path = Path("/proc")) -> int | None:
    """Hard RLIMIT_MEMLOCK in bytes for `pid`, -1 for unlimited, or None if unreadable."""
    try:
        for line in (proc / str(pid) / "limits").read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("Max locked memory"):
                rest = line[len("Max locked memory"):].split()
                if len(rest) >= 2:
                    if rest[1] == "unlimited":
                        return -1
                    if rest[1].isdigit():
                        return int(rest[1])
    except OSError:
        return None
    return None


def user_manager_memlock(
    uid: int,
    *,
    run: Callable = subprocess.run,
    proc: Path = Path("/proc"),
) -> tuple[int | None, int | None]:
    """(live_bytes, configured_bytes) for user@<uid>.service; -1 means unlimited, None means unknown."""
    done = run(
        ["systemctl", "show", f"user@{uid}.service", "-p", "LimitMEMLOCK", "-p", "MainPID"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, check=False,
    )
    if done.returncode != 0:
        return None, None
    props: dict[str, str] = {}
    for line in (done.stdout or "").splitlines():
        key, sep, val = line.partition("=")
        if sep:
            props[key.strip()] = val.strip()
    configured: int | None = None
    raw_limit = props.get("LimitMEMLOCK", "")
    if raw_limit == "infinity":
        configured = -1
    elif raw_limit.isdigit():
        configured = int(raw_limit)
    live: int | None = None
    raw_pid = props.get("MainPID", "")
    if raw_pid.isdigit() and int(raw_pid) > 0:
        live = _proc_memlock_hard(int(raw_pid), proc=proc)
    return live, configured


def _fmt_bytes(value: int | None) -> str:
    if value is None:
        return "unknown"
    if value == -1:
        return "unlimited"
    gib = value / (1 << 30)
    if value % (1 << 30) == 0:
        return f"{value >> 30} GiB"
    return f"{gib:.1f} GiB ({value >> 20} MiB)"


def _fmt_mib(mib: int) -> str:
    if mib % 1024 == 0:
        return f"{mib // 1024} GiB ({mib} MiB)"
    return f"{mib} MiB"


def other_vm_slugs(root: Path, *, exclude: str) -> list[str]:
    """Slugs of every other project VM configured under `root`."""
    vms = root / "vms"
    if not vms.is_dir():
        return []
    return sorted(p.parent.name for p in vms.glob("*/vm.json") if p.parent.name != exclude)


def parse_resize_words(words: list[str]) -> tuple[int | None, int | None, bool, bool]:
    """Parse `--mem-gib N`, `--cpus N`, `--check-only`, `--allow-running` from `words`."""
    mem_gib: int | None = None
    cpus: int | None = None
    check_only = False
    allow_running = False
    i = 0
    while i < len(words):
        word = words[i]
        if word == "--mem-gib":
            if i + 1 >= len(words) or not words[i + 1].isdigit():
                raise ResizeRefusal("--mem-gib needs a whole number of GiB (>= 1)")
            mem_gib = int(words[i + 1])
            if mem_gib < 1:
                raise ResizeRefusal("--mem-gib must be at least 1")
            i += 2
        elif word == "--cpus":
            if i + 1 >= len(words) or not words[i + 1].isdigit():
                raise ResizeRefusal("--cpus needs a whole number (>= 1)")
            cpus = int(words[i + 1])
            if cpus < 1:
                raise ResizeRefusal("--cpus must be at least 1")
            i += 2
        elif word == "--check-only":
            check_only = True
            i += 1
        elif word == "--allow-running":
            allow_running = True
            i += 1
        else:
            raise ResizeRefusal(f"unknown resize option {word!r} (use --mem-gib N, --cpus N)")
    if allow_running and not check_only:
        raise ResizeRefusal("--allow-running may only be used with --check-only")
    return mem_gib, cpus, check_only, allow_running


def resize_vm(
    root: Path,
    status_dir: Path,
    slug: str,
    *,
    mem_gib: int | None = None,
    cpus: int | None = None,
    check_only: bool = False,
    allow_running: bool = False,
    unit_text_fn: Callable[[Path, Path, dict], str],
    unit_path_fn: Callable[[Path, str], Path],
    memory_max_mib_fn: Callable[[int], int],
    unit_state_fn: Callable[[str], str],
    daemon_reload_fn: Callable[[], None],
    status_read_fn: Callable[[Path, str], dict | None],
    status_write_fn: Callable[[Path, str, dict], None],
    mem_available_fn: Callable[[], int | None] | None = None,
    memlock_fn: Callable[[int], tuple[int | None, int | None]] | None = None,
    uid: int | None = None,
    account: str | None = None,
    say: Callable[[str], None] = print,
) -> dict:
    """Inspect or resize one project VM's memory and/or CPUs, checking every invariant before writing."""
    if mem_available_fn is None:
        mem_available_fn = host_mem_available_mib
    if memlock_fn is None:
        memlock_fn = user_manager_memlock
    if allow_running and not check_only:
        raise ResizeRefusal("--allow-running may only be used with --check-only. Nothing was changed.")
    directory = root / "vms" / slug
    config_path = directory / "vm.json"
    writing = not check_only and (mem_gib is not None or cpus is not None)
    with contextlib.ExitStack() as stack:
        if writing and root.is_dir():
            # Hold the same lock as `set_gpu` (SYRD-1004) from read through write so a concurrent GPU lease/release
            # is never overwritten by a stale vm.json copy.
            lock = stack.enter_context(open(root / LOCK_NAME, "a"))
            fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            info = json.loads(config_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise ResizeRefusal(f"{slug} has no project VM here ({directory})") from None

        owner_uid = os.getuid() if uid is None else uid
        if account is not None:
            owner_account = account
        else:
            try:
                owner_account = pwd.getpwuid(owner_uid).pw_name
            except KeyError:
                owner_account = "switchyard-vm"
        old_mem_mib = int(info["mem_mib"])
        old_memlock_mib = int(info["memlock_mib"])
        old_cpus = int(info["cpus"])
        disk_gib = int(info.get("disk_gib", 0))
        has_gpu = bool(info.get("gpu"))
        state = unit_state_fn(slug)
        running = state in ("active", "activating", "deactivating", "reloading")

        if mem_gib is None and cpus is None:
            live, configured = memlock_fn(owner_uid)
            effective = live if live is not None else configured
            limit_note = _fmt_bytes(effective)
            if live is not None and configured is not None and live != configured:
                limit_note = f"{_fmt_bytes(live)} live ({_fmt_bytes(configured)} configured, takes effect on restart)"
            say(
                f"{slug}: {_fmt_mib(old_mem_mib)} memory, {old_cpus} vCPUs, {disk_gib} GiB disk "
                f"(memlock {_fmt_mib(old_memlock_mib)}, MemoryMax {memory_max_mib_fn(old_mem_mib)}M, "
                f"GPU: {'leased' if has_gpu else 'none'}, state: {state or 'stopped'}, "
                f"user@{owner_uid}.service LimitMEMLOCK: {limit_note})"
            )
            return info

        if mem_gib is not None and mem_gib < 1:
            raise ResizeRefusal("--mem-gib must be at least 1. Nothing was changed.")
        if cpus is not None and cpus < 1:
            raise ResizeRefusal("--cpus must be at least 1. Nothing was changed.")

        new_mem_mib = old_mem_mib if mem_gib is None else mem_gib * 1024
        new_memlock_mib = old_memlock_mib if mem_gib is None else new_mem_mib + 1024
        new_cpus = old_cpus if cpus is None else cpus

        if running and not allow_running:
            raise ResizeRefusal(
                f"{slug} is running ({state}): stop it first (`switchyard stop {slug}`), or pass `--restart` "
                "to stop, resize and start it. Nothing was changed."
            )

        if mem_gib is not None:
            needed_bytes = new_memlock_mib << 20
            needed_gib = (new_memlock_mib + 1023) // 1024
            live, configured = memlock_fn(owner_uid)
            effective = live if live is not None else configured
            if effective is None:
                raise ResizeRefusal(
                    f"{slug}: could not read LimitMEMLOCK for user@{owner_uid}.service; refusing to change memory. "
                    "Nothing was changed."
                )
            if effective != -1 and effective < needed_bytes:
                other_running = [
                    other for other in other_vm_slugs(root, exclude=slug)
                    if unit_state_fn(other) in ("active", "activating", "deactivating", "reloading")
                ]
                if running:
                    self_note = (
                        f"Restarting user@{owner_uid}.service would stop {slug} "
                        f"(without a clean stop of its project; run `switchyard stop {slug}` first)"
                    )
                    impact = (
                        f"{self_note} and these other running VMs: {', '.join(other_running)}."
                        if other_running else
                        f"{self_note}. No other project VMs are running under user@{owner_uid}.service."
                    )
                else:
                    impact = (
                        f"Restarting user@{owner_uid}.service would also stop these running VMs: "
                        f"{', '.join(other_running)}."
                        if other_running else f"No other project VMs are running under user@{owner_uid}.service."
                    )
                if configured is not None and (configured == -1 or configured >= needed_bytes):
                    cmd = f"sudo systemctl restart user@{owner_uid}.service"
                    why = (
                        f"the running user@{owner_uid}.service has LimitMEMLOCK {_fmt_bytes(effective)}, below the "
                        f"{needed_gib} GiB ({new_memlock_mib} MiB) a {mem_gib} GiB guest needs "
                        f"(the unit already configures {_fmt_bytes(configured)}, which takes effect on restart)"
                    )
                else:
                    acct_flag = f" --account {owner_account}" if owner_account != "switchyard-vm" else ""
                    cmd = (
                        f"SHELL=/bin/bash pkexec {HOST_SETUP}{acct_flag} --memlock-gib {needed_gib} "
                        f"&& sudo systemctl restart user@{owner_uid}.service"
                    )
                    why = (
                        f"user@{owner_uid}.service has LimitMEMLOCK {_fmt_bytes(effective)}, below the "
                        f"{needed_gib} GiB ({new_memlock_mib} MiB) a {mem_gib} GiB guest needs"
                    )
                raise ResizeRefusal(f"{slug}: {why}. Raise it with:\n  {cmd}\n{impact} Nothing was changed.")

            # Only growing memory needs extra host headroom; shrinking (running or stopped) never needs more than before.
            if new_mem_mib > old_mem_mib:
                avail_mib = mem_available_fn()
                if avail_mib is None:
                    raise ResizeRefusal(
                        f"{slug}: could not read host MemAvailable from /proc/meminfo. Nothing was changed."
                    )
                # Stopping a running GPU VM frees its pinned RAM; account for that during a pre-stop `--restart` check.
                effective_avail_mib = avail_mib + (old_mem_mib if (allow_running and running and has_gpu) else 0)
                wanted_mib = memory_max_mib_fn(new_mem_mib) if has_gpu else new_mem_mib
                if effective_avail_mib < wanted_mib:
                    gpu_note = (
                        f" (GPU passthrough pins all {new_mem_mib} MiB, plus cgroup headroom)" if has_gpu else ""
                    )
                    raise ResizeRefusal(
                        f"{slug}: host has only {_fmt_mib(effective_avail_mib)} available, below the "
                        f"{_fmt_mib(wanted_mib)} needed{gpu_note}. Nothing was changed."
                    )

        if check_only:
            return info

        new_info = dict(info)
        new_info["mem_mib"] = new_mem_mib
        new_info["memlock_mib"] = new_memlock_mib
        new_info["cpus"] = new_cpus

        new_unit = unit_text_fn(root, status_dir, new_info)
        unit_file = unit_path_fn(root, slug)
        unit_file.parent.mkdir(parents=True, exist_ok=True)

        old_cfg_text = config_path.read_text(encoding="utf-8")
        old_unit_text = unit_file.read_text(encoding="utf-8") if unit_file.is_file() else None

        partial_cfg = directory / ".vm.json.new"
        partial_cfg.write_text(json.dumps(new_info, indent=1) + "\n", encoding="utf-8")
        partial_cfg.replace(config_path)

        partial_unit = unit_file.with_name(f".{unit_file.name}.new")
        partial_unit.write_text(new_unit, encoding="utf-8")
        partial_unit.replace(unit_file)

        try:
            daemon_reload_fn()
        except (Exception, SystemExit) as exc:
            try:
                partial_cfg.write_text(old_cfg_text, encoding="utf-8")
                partial_cfg.replace(config_path)
                if old_unit_text is not None:
                    partial_unit.write_text(old_unit_text, encoding="utf-8")
                    partial_unit.replace(unit_file)
                else:
                    unit_file.unlink(missing_ok=True)
            except OSError as restore_exc:
                raise ResizeRefusal(
                    f"{slug}: `systemctl --user daemon-reload` failed ({exc}) and restoring vm.json/{unit_file} "
                    f"failed ({restore_exc}); run `systemctl --user daemon-reload` before starting {slug}"
                ) from None
            raise ResizeRefusal(
                f"{slug}: `systemctl --user daemon-reload` failed ({exc}); restored vm.json and {unit_file} "
                "to the previous size"
            ) from None

    existing_status = status_read_fn(status_dir, slug)
    if isinstance(existing_status, dict):
        updated_status = dict(existing_status)
        updated_status["cpus"] = new_cpus
        updated_status["mem_mib"] = new_mem_mib
        status_write_fn(status_dir, slug, updated_status)

    say(
        f"{slug}: resized: memory {_fmt_mib(old_mem_mib)} -> {_fmt_mib(new_mem_mib)} "
        f"(memlock {_fmt_mib(new_memlock_mib)}, MemoryMax {memory_max_mib_fn(new_mem_mib)}M), "
        f"CPUs {old_cpus} -> {new_cpus}"
    )
    return new_info
