"""Run a pane's key-holding loopback proxy as the helper of the CLI this process is about to become.

A pane's hooks, its registration and the board's child-work reading take the pane's root process for the provider, so
the CLI has to be that process and the proxy its child: `serve_beside` forks the proxy, and the caller then execs the
CLI (SYRD-1081; shared with the OpenRouter proxy, SYRD-1091).
"""

from __future__ import annotations

import ctypes
import json
import os
import signal
from typing import Any, Callable

PR_SET_PDEATHSIG = 1
PR_SET_DUMPABLE = 4


class ProxyError(RuntimeError):
    """Why the proxy did not start. Never holds key material."""


def _prctl(option: int, value: int) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(option, value, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), f"prctl {option}")


def _serve(owner_pid: int, build: Callable[[int], Any], report: int) -> None:
    """The proxy process: reads the key, says its port and token once, and lives exactly as long as the pane's CLI."""
    try:
        for signum in (signal.SIGINT, signal.SIGQUIT, signal.SIGTSTP, signal.SIGHUP):
            signal.signal(signum, signal.SIG_IGN)  # the terminal's keys are the CLI's
        _prctl(PR_SET_PDEATHSIG, signal.SIGKILL)
        _prctl(PR_SET_DUMPABLE, 0)  # no other process of this account reads its memory
        if os.getppid() != owner_pid:
            return
        proxy = build(owner_pid)
        proxy.start()
        answer = {"port": proxy.port, "token": proxy.proxy_token}
    except (RuntimeError, OSError, ValueError) as exc:
        answer = {"error": str(exc)}
    null = os.open(os.devnull, os.O_RDWR)
    for stream in (0, 1, 2):
        os.dup2(null, stream)
    os.write(report, json.dumps(answer).encode("utf-8"))
    os.close(report)
    while "port" in answer:
        signal.pause()


def serve_beside(build: Callable[[int], Any]) -> tuple[int, str]:
    """`(port, token)` of the proxy `build(owner_pid)` makes, which serves this process and ends with it. `build` runs
    in the proxy's process alone, so the key it reads never enters this one."""
    owner = os.getpid()
    read_end, write_end = os.pipe()
    if os.fork() == 0:
        try:
            os.close(read_end)
            _serve(owner, build, write_end)
        finally:
            os._exit(1)
    os.close(write_end)
    with os.fdopen(read_end, "rb") as pipe:
        raw = pipe.read()
    answer = json.loads(raw) if raw else {"error": "the proxy did not start"}
    if "error" in answer:
        raise ProxyError(answer["error"])
    return int(answer["port"]), str(answer["token"])
