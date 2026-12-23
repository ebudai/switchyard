#!/usr/bin/env python3
"""SYRD-1016 canary: real installed `agy` + real pane hooks record background_work while a run_command task runs.

Runs the host's real `agy` offline in a private user and network namespace (loopback only), with a throwaway HOME,
a fake account, a throwaway CA, a private tmux pane, and this tree's real `ticket-board-install-pane-hooks`,
`ticket-board-pane-idle-hook`, and `PaneActivityGate`:

* The mock model issues a `run_command` (`sleep 6 && echo PROBE-BG-DONE`, `WaitMsBeforeAsync=500`) and then yields
  its turn to wait for reactive wakeup.
* While `sleep 6` is running and `agy` has fired `Stop` (`fullyIdle: false`), the real pane-state file records
  `background_work` bound to `agy`'s `(pane_pid, pane_start_time)` and conversation id, and `PaneActivityGate`
  suppresses both `turn_end_idle_since_by_role` and `idle_since_by_role`.
* Once `sleep 6` finishes and `agy` completes its reactive wakeup turn (`Stop`, `fullyIdle: true`), `background_work`
  is cleared and `PaneActivityGate.turn_end_idle_since_by_role` reports the role idle again.

Where `agy`, `unshare`, `tmux`, `openssl`, or private user+net namespaces are unavailable (e.g. inside the sweep
sandbox), prints SKIP with the reason and exits 0.
"""
from __future__ import annotations

import base64
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(ROOT / "tests"))

from tmux_bus_isolation import isolate_tmux_bus

isolate_tmux_bus()

TARGET = "p1016-main:0.0"
ROLE = "main"
MODEL_ID = "probe-flash"
MODELS = {
    "models": {
        MODEL_ID: {
            "displayName": "Probe Flash", "model": "MODEL_PLACEHOLDER_M26",
            "apiProvider": "API_PROVIDER_GOOGLE_GEMINI", "modelProvider": "MODEL_PROVIDER_GOOGLE",
            "maxTokens": 1000000, "maxOutputTokens": 65536, "recommended": True,
            "supportsImages": True, "supportsThinking": False,
        }
    },
    "defaultAgentModelId": MODEL_ID, "commandModelIds": [MODEL_ID], "tabModelIds": [MODEL_ID],
    "agentModelSorts": [{"displayName": "Recommended", "groups": [{"displayName": "Probe", "modelIds": [MODEL_ID]}]}],
}
CHECKS = 0


def check(condition: object, detail: object) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(f"FAILED CHECK: {detail}")
    CHECKS += 1


def skip_reason() -> str:
    if shutil.which("agy") is None:
        return "agy is not installed on this host"
    for tool in ("unshare", "tmux", "openssl"):
        if shutil.which(tool) is None:
            return f"{tool} is not installed"
    probe = subprocess.run(["unshare", "-rn", "true"], capture_output=True, text=True)
    if probe.returncode != 0:
        return f"no private user and network namespace here ({probe.stderr.strip()[:200]})"
    return ""


def _make_tls(tls: Path) -> Path:
    tls.mkdir(parents=True, exist_ok=True)
    names = ",".join(f"DNS:{n}" for n in ("*.googleapis.com", "googleapis.com", "*.google.com", "google.com",
                                           "antigravity.google", "*.antigravity.google", "*.gstatic.com"))
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=probe-ca",
                    "-keyout", str(tls / "ca.key"), "-out", str(tls / "ca.pem")], check=True, capture_output=True)
    subprocess.run(["openssl", "req", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=googleapis.com",
                    "-keyout", str(tls / "leaf.key"), "-out", str(tls / "leaf.csr")], check=True, capture_output=True)
    (tls / "ext.cnf").write_text(f"subjectAltName={names}\n")
    subprocess.run(["openssl", "x509", "-req", "-in", str(tls / "leaf.csr"), "-CA", str(tls / "ca.pem"),
                    "-CAkey", str(tls / "ca.key"), "-CAcreateserial", "-days", "2", "-extfile", str(tls / "ext.cnf"),
                    "-out", str(tls / "leaf.pem")], check=True, capture_output=True)
    bundle = tls / "bundle.pem"
    bundle.write_text(Path("/etc/ssl/certs/ca-certificates.crt").read_text() + (tls / "ca.pem").read_text())
    return bundle


def _sse_parts(parts: list[dict], finish: str | None = None) -> bytes:
    cand = {"content": {"role": "model", "parts": parts}}
    if finish:
        cand["finishReason"] = finish
    body = {"response": {"candidates": [cand], "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5, "totalTokenCount": 15}, "responseId": "p"}}
    return f"data: {json.dumps(body)}\r\n\r\n".encode()


def _start_mitm(cert: Path, key: Path) -> int:
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    port = srv.getsockname()[1]
    srv.listen(50)
    state = {"bg_called": False}

    def serve(conn):
        f = conn.makefile("rb")
        while True:
            line = f.readline()
            if not line:
                return
            _method, path, _ = line.decode("latin-1").split(" ", 2)
            headers = {}
            while True:
                h = f.readline().decode("latin-1")
                if h in ("\r\n", "\n", ""):
                    break
                k, v = h.split(":", 1)
                headers[k.strip().lower()] = v.strip()
            body = b""
            if "content-length" in headers:
                body = f.read(int(headers["content-length"]))
            elif headers.get("transfer-encoding") == "chunked":
                while True:
                    sz = int(f.readline().strip() or b"0", 16)
                    if sz == 0:
                        f.readline()
                        break
                    body += f.read(sz)
                    f.readline()
            text = body.decode("utf-8", "replace")
            if "streamGenerateContent" in path:
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n")
                if '"requestType":"agent"' in text and "DO-BGTASK" in text and "Tool is running as a background task" not in text and "finished with result" not in text and not state["bg_called"]:
                    state["bg_called"] = True
                    conn.sendall(_sse_parts([{"functionCall": {"name": "run_command", "args": {
                        "CommandLine": "sleep 6 && echo PROBE-BG-DONE",
                        "WaitMsBeforeAsync": 500,
                        "toolSummary": "Background sleep canary",
                    }}}], "STOP"))
                elif '"requestType":"agent"' in text and "DO-BGTASK" in text and "finished with result" not in text:
                    conn.sendall(_sse_parts([{"text": "Waiting for background task."}], "STOP"))
                else:
                    conn.sendall(_sse_parts([{"text": "BG-ALL-DONE"}], "STOP"))
                return
            if "fetchAvailableModels" in path:
                payload = MODELS
            elif "loadCodeAssist" in path:
                payload = {"currentTier": {"id": "standard-tier", "name": "Probe Tier", "userDefinedCloudaicompanionProject": False},
                           "allowedTiers": [{"id": "standard-tier", "name": "Probe Tier", "isDefault": True}],
                           "cloudaicompanionProject": "probe-project"}
            elif "listExperiments" in path:
                payload = {"flags": [{"name": n, "boolValue": True}
                                     for n in ("enable-customization-kind-hooks", "enable-hook-status")]}
            elif "fetchUserInfo" in path:
                payload = {"email": "probe@example.invalid", "name": "Probe"}
            else:
                payload = {}
            data = json.dumps(payload).encode()
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: " + str(len(data)).encode() + b"\r\n\r\n" + data)

    def handle(c):
        try:
            f = c.makefile("rb")
            line = f.readline().decode("latin-1")
            while f.readline() not in (b"\r\n", b"\n", b""):
                pass
            if not line.startswith("CONNECT "):
                c.close()
                return
            c.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(str(cert), str(key))
            ctx.set_alpn_protocols(["http/1.1"])
            serve(ctx.wrap_socket(c, server_side=True))
        except Exception:
            pass
        finally:
            try:
                c.close()
            except OSError:
                pass

    def loop():
        while True:
            try:
                c, _ = srv.accept()
                threading.Thread(target=handle, args=(c,), daemon=True).start()
            except OSError:
                return

    threading.Thread(target=loop, daemon=True).start()
    return port


def _run_inside_namespace() -> int:
    from scripts.ticket_board.notify_listener import PaneActivityGate, PaneHookStateStore
    from scripts.ticket_board.peer_identity import session_identity
    from ticket_board_notify_listener_test import constant_cursor_runner, targeted_capture_runner

    subprocess.run(["ip", "link", "set", "lo", "up"], check=False, capture_output=True)
    tmp = Path(tempfile.mkdtemp(prefix="syrd1016-agy."))
    sock = str(tmp / "tmux.sock")

    def tmux(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["tmux", "-S", sock, *args], text=True, capture_output=True)

    try:
        home, work, state_dir, sess_dir = tmp / "home", tmp / "work", tmp / "state", tmp / "sessions"
        for d in (home, work, state_dir, sess_dir):
            d.mkdir(parents=True)
        cli = home / ".gemini" / "antigravity-cli"
        (cli / "cache").mkdir(parents=True)
        claims = base64.urlsafe_b64encode(json.dumps({"email": "probe@example.invalid", "sub": "1"}).encode()).decode().rstrip("=")
        (cli / "antigravity-oauth-token").write_text(json.dumps({
            "token": {"access_token": "ya29.probe", "token_type": "Bearer", "refresh_token": "1//probe", "expiry": "2099-01-01T00:00:00Z"},
            "auth_method": "consumer", "id_token": f"eyJhbGciOiJub25lIn0.{claims}."}))
        (cli / "settings.json").write_text(json.dumps({"colorScheme": "dark", "model": "Probe Flash", "trustedWorkspaces": [str(work)]}))
        (cli / "cache" / "onboarding.json").write_text(json.dumps({
            "consumerOnboardingComplete": True, "enterpriseOnboardingComplete": False, "onboardingComplete": True}))

        inst_env = {**os.environ, "HOME": str(home), "TICKET_BOARD_PANE_STATE_DIR": str(state_dir),
                    "TICKET_BOARD_PANE_SESSION_DIR": str(sess_dir)}
        subprocess.run([sys.executable, str(ROOT / "scripts" / "ticket-board-install-pane-hooks"), "install",
                        "--home", str(home),
                        "--hook-source", str(ROOT / "scripts" / "ticket-board-pane-idle-hook"),
                        "--bin-path", str(home / "bin" / "ticket-board-pane-idle-hook"),
                        "--claude-permission-hook", str(ROOT / "scripts" / "ticket-board-claude-permission-hook"),
                        "--shell-guard", str(ROOT / "scripts" / "ticket-board-shell-guard")],
                       env=inst_env, check=True, capture_output=True)

        bundle = _make_tls(tmp / "tls")
        port = _start_mitm(tmp / "tls" / "leaf.pem", tmp / "tls" / "leaf.key")
        env = {
            "HOME": str(home), "PATH": "/usr/bin:/bin", "TERM": "xterm-256color", "LANG": "C.UTF-8", "SHELL": "/bin/sh",
            "HTTPS_PROXY": f"http://127.0.0.1:{port}", "HTTP_PROXY": f"http://127.0.0.1:{port}",
            "https_proxy": f"http://127.0.0.1:{port}", "http_proxy": f"http://127.0.0.1:{port}",
            "NO_PROXY": "127.0.0.1,localhost", "SSL_CERT_FILE": str(bundle),
            "TICKET_BOARD_PANE_TARGET": TARGET, "TICKET_BOARD_PANE_STATE_DIR": str(state_dir),
            "TICKET_BOARD_PANE_SESSION_DIR": str(sess_dir), "TICKET_BOARD_PROJECT": "p1016",
        }
        tmux("-f", "/dev/null", "new-session", "-d", "-x", "140", "-y", "40", "-s", "p1016-main", "-c", str(work),
             "env", "-i", *[f"{k}={v}" for k, v in env.items()], "agy", "--dangerously-skip-permissions")
        pane_pid = int(tmux("display-message", "-p", "-t", TARGET, "#{pane_pid}").stdout.strip())
        identity = session_identity(pane_pid)
        check(identity is not None and identity.pid == pane_pid, f"pane root identity for agy pid {pane_pid}: {identity}")

        # Wait for agy prompt to render
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            if "Probe Flash" in tmux("capture-pane", "-p", "-t", TARGET).stdout:
                break
            time.sleep(0.25)

        tmux("send-keys", "-t", TARGET, "-l", "DO-BGTASK")
        time.sleep(0.3)
        tmux("send-keys", "-t", TARGET, "Enter")

        state_file = state_dir / f"{TARGET.replace(':', '_')}.json"
        during = None
        deadline = time.monotonic() + 12.0
        while time.monotonic() < deadline:
            if state_file.is_file():
                data = json.loads(state_file.read_text())
                if data.get("state") == "idle" and data.get("source") == "gemini.Stop" and data.get("background_work"):
                    during = data
                    break
            time.sleep(0.15)
        check(during is not None, f"agy Stop while sleep 6 runs wrote background_work: {state_file.read_text() if state_file.is_file() else '(missing)'}")
        bg = during["background_work"]
        check((bg.get("pane_pid"), bg.get("pane_start_time")) == (identity.pid, identity.start_time)
              and bool(bg.get("session_id")),
              f"background_work is bound to agy's pane root and conversation id: {bg}")

        gate = PaneActivityGate(
            state_store=PaneHookStateStore(state_dir),
            cursor_position_runner=constant_cursor_runner(),
            capture_pane_runner=targeted_capture_runner(TARGET, "quiet\n"),
            pane_pid_runner=lambda *_a, **_k: subprocess.CompletedProcess([], 0, stdout="not a pid\n"),
            process_table_reader=lambda: (),
            sleeper=lambda _seconds: None,
        )
        gate.role_targets = {ROLE: TARGET}
        gate.role_identities = {ROLE: identity}
        check(gate.background_work_roles([ROLE]) == {ROLE}
              and gate.turn_end_idle_since_by_role([ROLE]) == {}
              and gate.idle_since_by_role([ROLE]) == {},
              "while agy awaits its background run_command, the gate suppresses unresolved-turn and idle reminders")

        # Wait for sleep 6 to finish and agy's reactive wakeup turn to end with fullyIdle=true
        after = None
        deadline = time.monotonic() + 18.0
        while time.monotonic() < deadline:
            data = json.loads(state_file.read_text())
            if data.get("state") == "idle" and data.get("source") == "gemini.Stop" and "background_work" not in data and data.get("updated_at", 0) > during["updated_at"]:
                after = data
                break
            time.sleep(0.2)
        check(after is not None, f"after reactive wakeup completes, agy Stop clears background_work: {state_file.read_text()}")
        check(gate.background_work_roles([ROLE]) == set() and ROLE in gate.turn_end_idle_since_by_role([ROLE]),
              "once the background run_command finishes, the gate treats the turn end as ordinary idle again")
        ver = subprocess.run(["agy", "--version"], capture_output=True, text=True).stdout.strip()
        print(f"agy_background_task_hook_test: {CHECKS} checks ok (agy {ver})")
        return 0
    finally:
        tmux("kill-server")
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    if os.environ.get("SYRD1016_IN_NS") == "1":
        return _run_inside_namespace()
    reason = skip_reason()
    if reason:
        print(f"agy_background_task_hook_test: SKIP: {reason}")
        return 0
    env = {k: v for k, v in os.environ.items() if not k.startswith(("TICKET_BOARD_", "DIRECTORCTL", "TMUX"))}
    done = subprocess.run(["unshare", "-rn", sys.executable, "-B", __file__],
                          env={**env, "SYRD1016_IN_NS": "1"})
    return done.returncode


if __name__ == "__main__":
    raise SystemExit(main())
