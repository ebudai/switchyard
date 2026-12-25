#!/usr/bin/env python3
"""SYRD-1115: `switchyard vm-resize <slug> [--mem-gib N] [--cpus N] [--restart]` and host-setup LimitMEMLOCK preservation."""

from __future__ import annotations

import fcntl
import json
import os
import pwd
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(SCRIPTS))

import project_vm  # noqa: E402
import project_vm_gpu  # noqa: E402
import project_vm_resize as vm_resize  # noqa: E402
from scripts import project_vm_panes, switchyard_commands  # noqa: E402

CHECKS = 0


def check(cond: object, msg: str) -> None:
    global CHECKS
    if not cond:
        raise AssertionError(f"FAILED: {msg}")
    CHECKS += 1


def _make_vm(root: Path, status_dir: Path, slug: str, *, cpus: int = 4, mem_mib: int = 8192,
             disk_gib: int = 64, gpu: dict | None = None,
             board_ui_users: list[dict] | None = None) -> tuple[Path, Path, dict]:
    directory = root / "vms" / slug
    directory.mkdir(parents=True, exist_ok=True)
    info = {
        "slug": slug,
        "cpus": cpus,
        "mem_mib": mem_mib,
        "disk_gib": disk_gib,
        "memlock_mib": mem_mib + 1024,
        "board_port": 8123,
        "forward_ports": [9418],
        "ssh_port": 22222,
        "board_ui_users": board_ui_users if board_ui_users is not None else [{"account": "alice", "uid": 1000}],
        "report_parent": "syrd",
        "image": "/var/lib/switchyard-vm/base.qcow2",
        "image_sha256": "deadbeef" * 8,
        "created_at": 1700000000.0,
    }
    if gpu is not None:
        info["gpu"] = gpu
    (directory / "vm.json").write_text(json.dumps(info, indent=1) + "\n", encoding="utf-8")
    unit = project_vm.unit_path(root, slug)
    unit.parent.mkdir(parents=True, exist_ok=True)
    unit.write_text(project_vm.unit_text(root, status_dir, info), encoding="utf-8")
    status_dir.mkdir(parents=True, exist_ok=True)
    (status_dir / f"{slug}.json").write_text(
        json.dumps({"slug": slug, "state": "stopped", "cpus": cpus, "mem_mib": mem_mib}) + "\n",
        encoding="utf-8",
    )
    return directory / "vm.json", unit, info


def _status_read(status_dir: Path, slug: str) -> dict | None:
    p = status_dir / f"{slug}.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else None


def _status_write(status_dir: Path, slug: str, data: dict) -> None:
    (status_dir / f"{slug}.json").write_text(json.dumps(data) + "\n", encoding="utf-8")


def test_show_current_size() -> None:
    with tempfile.TemporaryDirectory(prefix="syrd1115-show.") as tmp:
        root, status_dir = Path(tmp) / "state", Path(tmp) / "status"
        cfg, unit, _ = _make_vm(root, status_dir, "sapi", cpus=8, mem_mib=49152,
                                gpu={"group": "15", "functions": ["0000:01:00.0"]})
        before_cfg, before_unit = cfg.read_text(), unit.read_text()
        lines: list[str] = []
        reloads: list[int] = []
        vm_resize.resize_vm(
            root, status_dir, "sapi",
            unit_text_fn=project_vm.unit_text, unit_path_fn=project_vm.unit_path,
            memory_max_mib_fn=project_vm.memory_max_mib,
            unit_state_fn=lambda _s: "active",
            daemon_reload_fn=lambda: reloads.append(1),
            status_read_fn=_status_read, status_write_fn=_status_write,
            memlock_fn=lambda _u: (72 << 30, 72 << 30), uid=980, account="switchyard-vm", say=lines.append,
        )
        check(len(lines) == 1 and "48 GiB (49152 MiB)" in lines[0] and "8 vCPUs" in lines[0]
              and "GPU: leased" in lines[0] and "72 GiB" in lines[0], f"show output: {lines}")
        check(not reloads and cfg.read_text() == before_cfg and unit.read_text() == before_unit,
              "show changes nothing")


def test_grow_and_shrink_and_unit_text() -> None:
    with tempfile.TemporaryDirectory(prefix="syrd1115-grow.") as tmp:
        root, status_dir = Path(tmp) / "state", Path(tmp) / "status"
        gpu = {"group": "15", "functions": ["0000:01:00.0", "0000:01:00.1"]}
        cfg, unit, orig = _make_vm(root, status_dir, "sapi", cpus=8, mem_mib=49152, gpu=gpu)
        reloads: list[int] = []
        lines: list[str] = []

        # Pre-stop check on a running GPU VM credits its own pinned RAM (48 GiB + 26 GiB avail = 74 >= 72 GiB needed)
        checked = vm_resize.resize_vm(
            root, status_dir, "sapi", mem_gib=64, cpus=12, check_only=True, allow_running=True,
            unit_text_fn=project_vm.unit_text, unit_path_fn=project_vm.unit_path,
            memory_max_mib_fn=project_vm.memory_max_mib,
            unit_state_fn=lambda _s: "active",
            daemon_reload_fn=lambda: reloads.append(1),
            status_read_fn=_status_read, status_write_fn=_status_write,
            mem_available_fn=lambda: 26 * 1024,
            memlock_fn=lambda _u: (72 << 30, 72 << 30), uid=980, account="switchyard-vm", say=lines.append,
        )
        check(checked["mem_mib"] == 49152 and not reloads,
              "running GPU VM pre-check credits its pinned RAM and writes nothing")

        # Pre-stop shrink on a running non-GPU VM is NOT refused on free memory (48 -> 32 GiB with only 20 GiB free)
        _make_vm(root, status_dir, "plain", cpus=8, mem_mib=49152)
        shrunk_pre = vm_resize.resize_vm(
            root, status_dir, "plain", mem_gib=32, check_only=True, allow_running=True,
            unit_text_fn=project_vm.unit_text, unit_path_fn=project_vm.unit_path,
            memory_max_mib_fn=project_vm.memory_max_mib,
            unit_state_fn=lambda _s: "active",
            daemon_reload_fn=lambda: reloads.append(1),
            status_read_fn=_status_read, status_write_fn=_status_write,
            mem_available_fn=lambda: 20 * 1024,
            memlock_fn=lambda _u: (64 << 30, 64 << 30), uid=980, account="switchyard-vm", say=lines.append,
        )
        check(shrunk_pre["mem_mib"] == 49152 and not reloads,
              "running VM shrink with --restart is not held on free memory")

        # Grow 48 -> 64 GiB, 8 -> 12 vCPUs
        updated = vm_resize.resize_vm(
            root, status_dir, "sapi", mem_gib=64, cpus=12,
            unit_text_fn=project_vm.unit_text, unit_path_fn=project_vm.unit_path,
            memory_max_mib_fn=project_vm.memory_max_mib,
            unit_state_fn=lambda _s: "inactive",
            daemon_reload_fn=lambda: reloads.append(1),
            status_read_fn=_status_read, status_write_fn=_status_write,
            mem_available_fn=lambda: 80 * 1024,
            memlock_fn=lambda _u: (72 << 30, 72 << 30), uid=980, account="switchyard-vm", say=lines.append,
        )
        check(reloads == [1], "daemon-reload called once")
        check(updated["mem_mib"] == 65536 and updated["memlock_mib"] == 66560 and updated["cpus"] == 12,
              f"updated vm.json: {updated}")
        check(updated["gpu"] == gpu and updated["disk_gib"] == orig["disk_gib"]
              and updated["board_port"] == orig["board_port"] and updated["ssh_port"] == orig["ssh_port"]
              and updated["forward_ports"] == orig["forward_ports"],
              "gpu lease, disk, and ports preserved")
        expected_unit = project_vm.unit_text(root, status_dir, updated)
        check(unit.read_text() == expected_unit, "unit generated by unit_text")
        check("MemoryMax=73728M" in expected_unit and "CPUQuota=1200%" in expected_unit, "unit limits match")
        st = _status_read(status_dir, "sapi")
        check(st is not None and st["mem_mib"] == 65536 and st["cpus"] == 12, f"status updated: {st}")

        # Shrink 64 -> 32 GiB on a stopped VM with low MemAvailable (20 GiB < 32 GiB): succeeds!
        shrunk = vm_resize.resize_vm(
            root, status_dir, "sapi", mem_gib=32,
            unit_text_fn=project_vm.unit_text, unit_path_fn=project_vm.unit_path,
            memory_max_mib_fn=project_vm.memory_max_mib,
            unit_state_fn=lambda _s: "inactive",
            daemon_reload_fn=lambda: reloads.append(1),
            status_read_fn=_status_read, status_write_fn=_status_write,
            mem_available_fn=lambda: 20 * 1024,
            memlock_fn=lambda _u: (72 << 30, 72 << 30), uid=980, account="switchyard-vm", say=lines.append,
        )
        check(shrunk["mem_mib"] == 32768 and shrunk["memlock_mib"] == 33792 and shrunk["cpus"] == 12,
              f"shrunk vm.json even with low MemAvailable: {shrunk}")
        check("MemoryMax=36864M" in unit.read_text(), "shrunk MemoryMax matches")

        # CPUs only: does not require LimitMEMLOCK or MemAvailable
        cpu_only = vm_resize.resize_vm(
            root, status_dir, "sapi", cpus=6,
            unit_text_fn=project_vm.unit_text, unit_path_fn=project_vm.unit_path,
            memory_max_mib_fn=project_vm.memory_max_mib,
            unit_state_fn=lambda _s: "inactive",
            daemon_reload_fn=lambda: reloads.append(1),
            status_read_fn=_status_read, status_write_fn=_status_write,
            mem_available_fn=lambda: 0,
            memlock_fn=lambda _u: (0, 0), uid=980, account="switchyard-vm", say=lines.append,
        )
        check(cpu_only["cpus"] == 6 and cpu_only["mem_mib"] == 32768 and "CPUQuota=600%" in unit.read_text(),
              "cpus-only resize works without memory checks")

        # daemon-reload failure restores BOTH vm.json and the unit file to the previous size
        cfg_before_boom = cfg.read_text()
        unit_before_boom = unit.read_text()

        def boom() -> None:
            raise project_vm.RunnerError("systemctl daemon-reload failed")

        try:
            vm_resize.resize_vm(
                root, status_dir, "sapi", cpus=4,
                unit_text_fn=project_vm.unit_text, unit_path_fn=project_vm.unit_path,
                memory_max_mib_fn=project_vm.memory_max_mib,
                unit_state_fn=lambda _s: "inactive",
                daemon_reload_fn=boom,
                status_read_fn=_status_read, status_write_fn=_status_write,
                uid=980, account="switchyard-vm", say=lines.append,
            )
        except vm_resize.ResizeRefusal as exc:
            check("restored vm.json" in str(exc) and "daemon-reload" in str(exc),
                  f"daemon-reload failure says both files restored: {exc}")
            check(cfg.read_text() == cfg_before_boom and unit.read_text() == unit_before_boom,
                  "daemon-reload failure actually restored vm.json and unit file")
        else:
            raise AssertionError("expected ResizeRefusal when daemon-reload fails")


def test_refusals_change_nothing() -> None:
    with tempfile.TemporaryDirectory(prefix="syrd1115-refuse.") as tmp:
        root, status_dir = Path(tmp) / "state", Path(tmp) / "status"
        gpu = {"group": "15", "functions": ["0000:01:00.0"]}
        cfg, unit, _ = _make_vm(root, status_dir, "sapi", cpus=8, mem_mib=49152, gpu=gpu)
        _make_vm(root, status_dir, "otto", cpus=4, mem_mib=8192)
        _make_vm(root, status_dir, "pie", cpus=4, mem_mib=8192)
        before_cfg, before_unit = cfg.read_text(), unit.read_text()
        reloads: list[int] = []

        def attempt(**kw) -> str:
            kw.setdefault("account", "switchyard-vm")
            try:
                vm_resize.resize_vm(
                    root, status_dir, "sapi",
                    unit_text_fn=project_vm.unit_text, unit_path_fn=project_vm.unit_path,
                    memory_max_mib_fn=project_vm.memory_max_mib,
                    daemon_reload_fn=lambda: reloads.append(1),
                    status_read_fn=_status_read, status_write_fn=_status_write,
                    uid=980, **kw,
                )
            except vm_resize.ResizeRefusal as exc:
                return str(exc)
            raise AssertionError(f"expected ResizeRefusal for {kw}")

        # 1. Running VM refused
        msg = attempt(mem_gib=64, unit_state_fn=lambda _s: "active",
                      mem_available_fn=lambda: 96 * 1024, memlock_fn=lambda _u: (72 << 30, 72 << 30))
        check("running" in msg and "--restart" in msg and "Nothing was changed" in msg, f"running refusal: {msg}")

        # 1b. --allow-running without --check-only is refused (never writes a running VM)
        msg = attempt(mem_gib=64, allow_running=True, check_only=False, unit_state_fn=lambda _s: "active",
                      mem_available_fn=lambda: 96 * 1024, memlock_fn=lambda _u: (72 << 30, 72 << 30))
        check("--allow-running" in msg and "--check-only" in msg, f"allow-running without check-only: {msg}")

        # 2. Low LimitMEMLOCK (both configured and live too low) + names other running VMs
        states = {"sapi": "inactive", "otto": "active", "pie": "inactive"}
        msg = attempt(mem_gib=64, unit_state_fn=lambda s: states[s],
                      mem_available_fn=lambda: 96 * 1024, memlock_fn=lambda _u: (64 << 30, 64 << 30))
        check("switchyard-project-vm-host-setup --memlock-gib 65" in msg
              and "--account" not in msg
              and "systemctl restart user@980.service" in msg
              and "otto" in msg and "pie" not in msg and "Nothing was changed" in msg,
              f"low memlock refusal: {msg}")

        # 2b. Low LimitMEMLOCK with --restart while sapi itself is running warns about stopping sapi cleanly first
        states_self = {"sapi": "active", "otto": "inactive", "pie": "inactive"}
        msg = attempt(mem_gib=64, check_only=True, allow_running=True, unit_state_fn=lambda s: states_self[s],
                      mem_available_fn=lambda: 96 * 1024, memlock_fn=lambda _u: (64 << 30, 64 << 30))
        check("would stop sapi" in msg and "switchyard stop sapi" in msg,
              f"low memlock while self running warns about sapi: {msg}")

        # 2c. Non-default VM account includes --account NAME in the host-setup command
        msg = attempt(mem_gib=64, account="custom-vm", unit_state_fn=lambda _s: "inactive",
                      mem_available_fn=lambda: 96 * 1024, memlock_fn=lambda _u: (64 << 30, 64 << 30))
        check("switchyard-project-vm-host-setup --account custom-vm --memlock-gib 65" in msg,
              f"non-default account includes --account: {msg}")

        # 3. Configured LimitMEMLOCK high enough, but running user manager still has old lower limit
        msg = attempt(mem_gib=64, unit_state_fn=lambda _s: "inactive",
                      mem_available_fn=lambda: 96 * 1024, memlock_fn=lambda _u: (64 << 30, 72 << 30))
        check("systemctl restart user@980.service" in msg and "takes effect on restart" in msg
              and "No other project VMs are running" in msg, f"stale live memlock refusal: {msg}")

        # 4. Too little host free memory for GPU VM (pins 64 GiB + cgroup headroom = 72 GiB)
        msg = attempt(mem_gib=64, unit_state_fn=lambda _s: "inactive",
                      mem_available_fn=lambda: 68 * 1024, memlock_fn=lambda _u: (72 << 30, 72 << 30))
        check("available" in msg and "GPU passthrough pins" in msg and "Nothing was changed" in msg,
              f"low free mem refusal: {msg}")

        # 5. Non-GPU VM with too little free memory
        msg_non_gpu = None
        try:
            vm_resize.resize_vm(
                root, status_dir, "pie", mem_gib=16,
                unit_text_fn=project_vm.unit_text, unit_path_fn=project_vm.unit_path,
                memory_max_mib_fn=project_vm.memory_max_mib,
                unit_state_fn=lambda _s: "inactive",
                daemon_reload_fn=lambda: reloads.append(1),
                status_read_fn=_status_read, status_write_fn=_status_write,
                mem_available_fn=lambda: 12 * 1024, memlock_fn=lambda _u: (32 << 30, 32 << 30),
                uid=980, account="switchyard-vm",
            )
        except vm_resize.ResizeRefusal as exc:
            msg_non_gpu = str(exc)
        check(msg_non_gpu is not None and "available" in msg_non_gpu and "Nothing was changed" in msg_non_gpu,
              f"non-gpu low free mem refusal: {msg_non_gpu}")

        check(not reloads and cfg.read_text() == before_cfg and unit.read_text() == before_unit,
              "none of the refusals changed anything")


def test_proc_and_systemctl_readers() -> None:
    with tempfile.TemporaryDirectory(prefix="syrd1115-proc.") as tmp:
        proc = Path(tmp)
        (proc / "1234").mkdir()
        (proc / "1234" / "limits").write_text(
            "Limit                     Soft Limit           Hard Limit           Units\n"
            "Max locked memory         68719476736          68719476736          bytes\n",
            encoding="utf-8",
        )
        (proc / "5678").mkdir()
        (proc / "5678" / "limits").write_text(
            "Limit                     Soft Limit           Hard Limit           Units\n"
            "Max locked memory         unlimited            unlimited            bytes\n",
            encoding="utf-8",
        )
        check(vm_resize._proc_memlock_hard(1234, proc=proc) == 68719476736,
              "_proc_memlock_hard parses finite hard limit")
        check(vm_resize._proc_memlock_hard(5678, proc=proc) == -1,
              "_proc_memlock_hard parses unlimited")
        check(vm_resize._proc_memlock_hard(9999, proc=proc) is None,
              "_proc_memlock_hard returns None when missing")

        # user_manager_memlock parses key=value in any order and reads /proc/<MainPID>/limits
        def fake_systemctl_reversed(argv, **_kw):
            return subprocess.CompletedProcess(argv, 0, stdout="MainPID=1234\nLimitMEMLOCK=77309411328\n")

        live, configured = vm_resize.user_manager_memlock(980, run=fake_systemctl_reversed, proc=proc)
        check(live == 68719476736 and configured == 77309411328,
              f"user_manager_memlock reads live from /proc and configured from systemctl: {live}, {configured}")

        def fake_systemctl_inf(argv, **_kw):
            return subprocess.CompletedProcess(argv, 0, stdout="LimitMEMLOCK=infinity\nMainPID=5678\n")

        live_inf, cfg_inf = vm_resize.user_manager_memlock(980, run=fake_systemctl_inf, proc=proc)
        check(live_inf == -1 and cfg_inf == -1, f"user_manager_memlock infinity: {live_inf}, {cfg_inf}")

        def fake_systemctl_fail(argv, **_kw):
            return subprocess.CompletedProcess(argv, 1, stdout="")

        check(vm_resize.user_manager_memlock(980, run=fake_systemctl_fail, proc=proc) == (None, None),
              "user_manager_memlock returns (None, None) on systemctl failure")


def test_concurrent_gpu_lease_preserved() -> None:
    """Holding lease.lock around read-modify-write prevents losing a concurrent set_gpu write (SYRD-1004)."""
    with tempfile.TemporaryDirectory(prefix="syrd1115-lock.") as tmp:
        root, status_dir = Path(tmp) / "state", Path(tmp) / "status"
        cfg, _, _ = _make_vm(root, status_dir, "sapi", cpus=8, mem_mib=16384, gpu=None)

        lock_acquired = threading.Event()
        errors: list[BaseException] = []

        # Hold lease.lock (as set_gpu does), start resize_vm in a worker thread, write a GPU lease while holding
        # the lock, then release it. resize_vm must see the GPU lease and preserve it in vm.json.
        with open(root / project_vm_gpu.LOCK_NAME, "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)

            def do_resize() -> None:
                try:
                    vm_resize.resize_vm(
                        root, status_dir, "sapi", cpus=12,
                        unit_text_fn=project_vm.unit_text, unit_path_fn=project_vm.unit_path,
                        memory_max_mib_fn=project_vm.memory_max_mib,
                        unit_state_fn=lambda _s: "inactive",
                        daemon_reload_fn=lambda: None,
                        status_read_fn=_status_read, status_write_fn=_status_write,
                        uid=980, account="switchyard-vm", say=lambda _m: None,
                    )
                except BaseException as exc:
                    errors.append(exc)

            worker = threading.Thread(target=do_resize)
            worker.start()
            # Give the worker a moment to block on lease.lock
            time.sleep(0.05)
            check(worker.is_alive(), "resize_vm blocks on lease.lock while set_gpu holds it")
            info = json.loads(cfg.read_text(encoding="utf-8"))
            info["gpu"] = {"group": "13", "functions": ["0000:01:00.0"]}
            cfg.write_text(json.dumps(info, indent=1) + "\n", encoding="utf-8")
            lock_acquired.set()
            fcntl.flock(lock, fcntl.LOCK_UN)
            worker.join(timeout=5)

        check(not errors and not worker.is_alive(), f"worker finished cleanly: {errors}")
        final = json.loads(cfg.read_text(encoding="utf-8"))
        check(final.get("gpu", {}).get("group") == "13" and final["cpus"] == 12,
              f"GPU lease preserved across concurrent resize: {final}")


def test_pane_verb_wiring_and_caller_check() -> None:
    """Exercise the real `project_vm.main(['pane', SLUG, 'resize', ...])` path end-to-end."""
    me = pwd.getpwuid(os.getuid())
    with tempfile.TemporaryDirectory(prefix="syrd1115-pane.") as tmp:
        root, status_dir = Path(tmp) / "state", Path(tmp) / "status"
        cfg, unit, _ = _make_vm(root, status_dir, "sapi", cpus=4, mem_mib=8192,
                                board_ui_users=[{"account": me.pw_name, "uid": me.pw_uid}])
        before_cfg, before_unit = cfg.read_text(), unit.read_text()

        def run_pane(resize_words: list[str], *, sudo_uid: str, active: bool = False) -> int:
            env = {k: v for k, v in os.environ.items() if k != "SUDO_UID"}
            env["SUDO_UID"] = sudo_uid
            with mock.patch.object(project_vm, "refuse_root", return_value=None), \
                 mock.patch.object(project_vm, "unit_state", return_value="active" if active else "inactive"), \
                 mock.patch.object(project_vm, "systemctl", return_value=subprocess.CompletedProcess([], 0, stdout="")), \
                 mock.patch.object(vm_resize, "host_mem_available_mib", return_value=64 * 1024), \
                 mock.patch.object(vm_resize, "user_manager_memlock", return_value=(64 << 30, 64 << 30)), \
                 mock.patch.dict(os.environ, env, clear=True):
                # Bypass the `SUDO_UID` guard on `--state-dir` by patching state_root / DEFAULT_STATUS_DIR
                with mock.patch.object(project_vm, "state_root", return_value=root), \
                     mock.patch.object(project_vm.status, "DEFAULT_STATUS_DIR", status_dir):
                    return project_vm.main(["pane", "sapi", "resize", *resize_words])

        # 1. Unrecorded non-root caller refused by check_caller
        code = run_pane(["--cpus", "6"], sudo_uid=str(me.pw_uid + 999))
        check(code == 2 and cfg.read_text() == before_cfg, f"unrecorded caller refused: {code}")

        # 2. --check-only --allow-running on a running VM succeeds and writes NOTHING
        code = run_pane(["--check-only", "--allow-running", "--mem-gib", "12", "--cpus", "6"],
                        sudo_uid=str(me.pw_uid), active=True)
        check(code == 0 and cfg.read_text() == before_cfg and unit.read_text() == before_unit,
              f"pane --check-only --allow-running writes nothing: {code}")

        # 3. --allow-running without --check-only refused by parse_resize_words
        code = run_pane(["--allow-running", "--cpus", "6"], sudo_uid=str(me.pw_uid), active=True)
        check(code == 2 and cfg.read_text() == before_cfg, f"pane --allow-running alone refused: {code}")

        # 4. Recorded caller resizes --cpus 6 through pane verb
        code = run_pane(["--cpus", "6"], sudo_uid=str(me.pw_uid), active=False)
        check(code == 0, f"pane resize --cpus 6 exits 0: {code}")
        after = json.loads(cfg.read_text())
        check(after["cpus"] == 6 and "CPUQuota=600%" in unit.read_text(),
              f"pane resize applied --cpus 6: {after}")


def test_host_command_and_restart_wiring() -> None:
    check("vm-resize" in switchyard_commands.SWITCHYARD_COMMANDS
          and "vm-resize" in switchyard_commands.SWITCHYARD_UNPRIVILEGED_COMMANDS
          and "vm-resize" not in switchyard_commands.SWITCHYARD_PRIVILEGED_COMMANDS
          and "\n  vm-resize  " in switchyard_commands.switchyard_help_text(),
          "vm-resize registered as unprivileged command and in help")

    printed: list[str] = []

    with mock.patch.object(project_vm_panes, "vm_project", return_value="switchyard-vm"), \
         mock.patch.object(os, "geteuid", return_value=1000), \
         mock.patch.object(os, "chdir", return_value=None):
        # Usage errors
        check(project_vm_panes.resize_command([], print_func=printed.append) == 2, "missing slug -> 2")
        check(project_vm_panes.resize_command(["sapi", "--restart"], print_func=printed.append) == 2,
              "--restart without change -> 2")
        check(project_vm_panes.resize_command(["sapi", "--mem-gib", "0"], print_func=printed.append) == 2,
              "--mem-gib 0 -> 2")

        # Non-restart forwards --cpus 6
        seen_non_restart: list[list[str]] = []
        code = project_vm_panes.resize_command(
            ["sapi", "--cpus", "6"],
            run=lambda argv, **_kw: (seen_non_restart.append(list(argv)), subprocess.CompletedProcess(argv, 0))[1],
            print_func=printed.append,
        )
        check(code == 0 and any("resize" in c and "--cpus" in c and "6" in c and c[-1] != "probe"
                                for c in seen_non_restart),
              f"non-restart forwards --cpus 6: {seen_non_restart}")

        # Full --restart happy path: exact order of steps
        events: list[tuple] = []

        def fake_run_ok(argv, **_kw):
            if argv[-1] != "probe":
                events.append(("run", list(argv[argv.index("pane"):])))
            return subprocess.CompletedProcess(argv, 0)

        def fake_lifecycle_ok(slug, verb, **kw):
            events.append(("lifecycle", slug, verb, kw.get("power_vm", True)))
            return 0

        with mock.patch.object(project_vm_panes, "lifecycle", side_effect=fake_lifecycle_ok):
            code = project_vm_panes.resize_command(
                ["sapi", "--mem-gib", "64", "--cpus", "12", "--restart"],
                run=fake_run_ok, print_func=printed.append,
            )
        check(code == 0, f"happy --restart exits 0: {code}")
        check(events == [
            ("run", ["pane", "sapi", "resize", "--check-only", "--allow-running", "--mem-gib", "64", "--cpus", "12"]),
            ("lifecycle", "sapi", "stop", False),
            ("lifecycle", "sapi", "stop", True),
            ("run", ["pane", "sapi", "resize", "--mem-gib", "64", "--cpus", "12"]),
            ("lifecycle", "sapi", "start", True),
        ], f"--restart exact order: {events}")

        # --restart when pre-check fails: stop-panes/stop/resize/start NEVER called
        events.clear()
        with mock.patch.object(project_vm_panes, "lifecycle", side_effect=fake_lifecycle_ok):
            code = project_vm_panes.resize_command(
                ["sapi", "--mem-gib", "64", "--restart"],
                run=lambda argv, **_kw: subprocess.CompletedProcess(
                    argv, 1 if "--check-only" in argv else 0),
                print_func=printed.append,
            )
        check(code == 1 and events == [], f"failed pre-check stops nothing: code={code}, events={events}")

        # --restart when guest start-check refuses (SYRD-1094, exit 76): stop/resize/start NEVER called
        events.clear()
        printed.clear()

        def fake_lifecycle_start_refused(slug, verb, **kw):
            events.append(("lifecycle", slug, verb, kw.get("power_vm", True)))
            if verb == "stop" and not kw.get("power_vm", True):
                return project_vm_panes.START_REFUSED
            return 0

        with mock.patch.object(project_vm_panes, "lifecycle", side_effect=fake_lifecycle_start_refused):
            code = project_vm_panes.resize_command(
                ["sapi", "--mem-gib", "64", "--restart"],
                run=fake_run_ok, print_func=printed.append,
            )
        check(code == project_vm_panes.START_REFUSED, f"start-check refusal returns 76: {code}")
        check(events == [
            ("run", ["pane", "sapi", "resize", "--check-only", "--allow-running", "--mem-gib", "64"]),
            ("lifecycle", "sapi", "stop", False),
        ], f"start-check refusal stops nothing: {events}")

        # --restart when tenant stop (stop-panes) fails (non-76): never calls stop, resize, or start,
        # and does NOT claim "nothing was changed"
        events.clear()
        printed.clear()

        def fake_lifecycle_stop_panes_fail(slug, verb, **kw):
            events.append(("lifecycle", slug, verb, kw.get("power_vm", True)))
            if verb == "stop" and not kw.get("power_vm", True):
                return 1
            return 0

        with mock.patch.object(project_vm_panes, "lifecycle", side_effect=fake_lifecycle_stop_panes_fail):
            code = project_vm_panes.resize_command(
                ["sapi", "--mem-gib", "64", "--restart"],
                run=fake_run_ok, print_func=printed.append,
            )
        check(code == 1 and events == [
            ("run", ["pane", "sapi", "resize", "--check-only", "--allow-running", "--mem-gib", "64"]),
            ("lifecycle", "sapi", "stop", False),
        ], f"failed stop-panes aborts before power-off/resize/start: {events}")
        check(any("switchyard start sapi" in line for line in printed)
              and not any("nothing was changed" in line.lower() for line in printed),
              f"failed stop-panes message does not claim nothing changed: {printed}")

        # --restart when sudo would ask for a password: refuses before running anything
        events.clear()
        printed.clear()

        def fake_run_no_rule(argv, **_kw):
            if argv[-1] == "probe":
                return subprocess.CompletedProcess(argv, 1, stderr="sudo: a password is required\n")
            events.append(("run", list(argv)))
            return subprocess.CompletedProcess(argv, 0)

        with mock.patch.object(project_vm_panes, "lifecycle", side_effect=fake_lifecycle_ok):
            code = project_vm_panes.resize_command(
                ["sapi", "--mem-gib", "64", "--restart"],
                run=fake_run_no_rule, print_func=printed.append,
            )
        check(code == 1 and events == [] and any("password" in line for line in printed),
              f"a missing sudo rule is refused before running anything: code={code}, events={events}")

        # --restart when stop (power-off) fails: resize and start NEVER called, says tenant was stopped
        events.clear()
        printed.clear()

        def fake_lifecycle_stop_fail(slug, verb, **kw):
            events.append(("lifecycle", slug, verb, kw.get("power_vm", True)))
            if verb == "stop" and kw.get("power_vm", True):
                return 1
            return 0

        with mock.patch.object(project_vm_panes, "lifecycle", side_effect=fake_lifecycle_stop_fail):
            code = project_vm_panes.resize_command(
                ["sapi", "--mem-gib", "64", "--restart"],
                run=fake_run_ok, print_func=printed.append,
            )
        check(code == 1 and events == [
            ("run", ["pane", "sapi", "resize", "--check-only", "--allow-running", "--mem-gib", "64"]),
            ("lifecycle", "sapi", "stop", False),
            ("lifecycle", "sapi", "stop", True),
        ], f"failed stop skips resize and start: {events}")
        check(any("tenant was already stopped" in line and "switchyard start sapi" in line for line in printed)
              and not any("nothing was changed" in line.lower() for line in printed),
              f"failed power-off says tenant was stopped: {printed}")

        # Whole --restart shrink path with real resize_vm (pre-check AND post-stop resize) under low free memory:
        # 48 GiB non-GPU VM shrinking to 32 GiB with 20 GiB free before stop, 28 GiB free after stop -> succeeds!
        with tempfile.TemporaryDirectory(prefix="syrd1115-e2e-shrink.") as tmp:
            root, status_dir = Path(tmp) / "state", Path(tmp) / "status"
            cfg, unit, _ = _make_vm(root, status_dir, "plain", cpus=8, mem_mib=49152)
            state = {"running": True, "avail_mib": 20 * 1024}

            def fake_e2e_run(argv, **_kw):
                if argv[-1] == "probe":
                    return subprocess.CompletedProcess(argv, 0)
                if "resize" in argv:
                    words = argv[argv.index("resize") + 1:]
                    m, c, co, ar = vm_resize.parse_resize_words(words)
                    try:
                        vm_resize.resize_vm(
                            root, status_dir, "plain", mem_gib=m, cpus=c, check_only=co, allow_running=ar,
                            unit_text_fn=project_vm.unit_text, unit_path_fn=project_vm.unit_path,
                            memory_max_mib_fn=project_vm.memory_max_mib,
                            unit_state_fn=lambda _s: "active" if state["running"] else "inactive",
                            daemon_reload_fn=lambda: None,
                            status_read_fn=_status_read, status_write_fn=_status_write,
                            mem_available_fn=lambda: state["avail_mib"],
                            memlock_fn=lambda _u: (64 << 30, 64 << 30), uid=980, account="switchyard-vm",
                            say=lambda _m: None,
                        )
                    except vm_resize.ResizeRefusal:
                        return subprocess.CompletedProcess(argv, 1)
                    return subprocess.CompletedProcess(argv, 0)
                return subprocess.CompletedProcess(argv, 0)

            def fake_e2e_lifecycle(_slug, verb, **kw):
                if verb == "stop" and kw.get("power_vm", True):
                    state["running"] = False
                    state["avail_mib"] = 28 * 1024  # still below 32 GiB!
                elif verb == "start":
                    state["running"] = True
                return 0

            with mock.patch.object(project_vm_panes, "lifecycle", side_effect=fake_e2e_lifecycle):
                code = project_vm_panes.resize_command(
                    ["plain", "--mem-gib", "32", "--restart"],
                    run=fake_e2e_run, print_func=printed.append,
                )
            check(code == 0 and state["running"] and json.loads(cfg.read_text())["mem_mib"] == 32768
                  and "MemoryMax=36864M" in unit.read_text(),
                  f"end-to-end --restart shrink succeeds under low free memory: code={code}, state={state}")

        # --restart when post-stop resize is refused: restarts VM at old size and says so
        events.clear()
        printed.clear()

        def fake_run_second_resize_fails(argv, **_kw):
            if argv[-1] != "probe":
                events.append(("run", list(argv[argv.index("pane"):])))
                if "resize" in argv and "--check-only" not in argv:
                    return subprocess.CompletedProcess(argv, 1)
            return subprocess.CompletedProcess(argv, 0)

        with mock.patch.object(project_vm_panes, "lifecycle", side_effect=fake_lifecycle_ok):
            code = project_vm_panes.resize_command(
                ["sapi", "--mem-gib", "64", "--restart"],
                run=fake_run_second_resize_fails, print_func=printed.append,
            )
        check(code == 1 and events[-1] == ("lifecycle", "sapi", "start", True)
              and any("old size" in line for line in printed),
              f"post-stop refusal restarts VM at old size: code={code}, events={events}, printed={printed}")

        # --restart when post-stop resize fails AND recovery start fails: prints `switchyard start <slug>`
        events.clear()
        printed.clear()

        def fake_lifecycle_recovery_fails(slug, verb, **kw):
            events.append(("lifecycle", slug, verb, kw.get("power_vm", True)))
            return 1 if verb == "start" else 0

        with mock.patch.object(project_vm_panes, "lifecycle", side_effect=fake_lifecycle_recovery_fails):
            code = project_vm_panes.resize_command(
                ["sapi", "--mem-gib", "64", "--restart"],
                run=fake_run_second_resize_fails, print_func=printed.append,
            )
        check(code == 1 and any("switchyard start sapi" in line for line in printed),
              f"failed recovery start prints command: printed={printed}")


def test_host_setup_keeps_existing_memlock() -> None:
    """Run the actual LimitMEMLOCK block extracted from scripts/switchyard-project-vm-host-setup."""
    script = SCRIPTS / "switchyard-project-vm-host-setup"
    check(subprocess.run(["bash", "-n", str(script)], check=False).returncode == 0,
          "switchyard-project-vm-host-setup passes bash -n")
    lines = script.read_text(encoding="utf-8").splitlines()

    # Extract the real variable defaults and drop-in calculation + write block directly from the script
    defaults = [line for line in lines if line.startswith(("MEMLOCK_GIB=", "DEFAULT_MEMLOCK_GIB=", "STOP_TIMEOUT="))]
    start = lines.index('install -d -m 0755 "${dropin%/*}"')
    end = lines.index("systemctl daemon-reload", start)
    block = "\n".join([
        "set -euo pipefail",
        *defaults,
        'if [[ -n ${1:-} ]]; then MEMLOCK_GIB=$1; fi',
        'dropin="$2"',
        *lines[start:end],
        'echo "$memlock_value"',
    ])

    with tempfile.TemporaryDirectory(prefix="syrd1115-dropin.") as tmp:
        dropin = Path(tmp) / "user@980.service.d" / "50-switchyard-project-vm.conf"
        r1 = subprocess.run(["bash", "-c", block, "_", "", str(dropin)], capture_output=True, text=True, check=True)
        check(r1.stdout.strip() == str(32 << 30) and f"LimitMEMLOCK={32 << 30}" in dropin.read_text(),
              f"fresh default is 32 GiB: {r1.stdout}")
        r2 = subprocess.run(["bash", "-c", block, "_", "72", str(dropin)], capture_output=True, text=True, check=True)
        check(r2.stdout.strip() == str(72 << 30) and f"LimitMEMLOCK={72 << 30}" in dropin.read_text(),
              f"explicit --memlock-gib 72 sets 72 GiB: {r2.stdout}")
        r3 = subprocess.run(["bash", "-c", block, "_", "", str(dropin)], capture_output=True, text=True, check=True)
        check(r3.stdout.strip() == str(72 << 30) and f"LimitMEMLOCK={72 << 30}" in dropin.read_text(),
              f"second run without --memlock-gib keeps 72 GiB: {r3.stdout}")


def main() -> int:
    for name in (
        "test_show_current_size",
        "test_grow_and_shrink_and_unit_text",
        "test_refusals_change_nothing",
        "test_proc_and_systemctl_readers",
        "test_concurrent_gpu_lease_preserved",
        "test_pane_verb_wiring_and_caller_check",
        "test_host_command_and_restart_wiring",
        "test_host_setup_keeps_existing_memlock",
    ):
        globals()[name]()
    print(f"project_vm_resize_test: {CHECKS} checks ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
