#!/usr/bin/env python3
"""SYRD-1081: what Switchyard and the board make of the `claude-glm` runtime, beside `claude`.

The pane itself is `claude_glm_runtime_test.py`'s. Here: z.ai's words, the launcher's commands and refusals, families,
levels and the ranked order, and a real board on which a GLM limit holds GLM and nothing else.
"""

from __future__ import annotations

import copy
import http.client
import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tests"), str(ROOT)]

from tmux_bus_isolation import isolate_tmux_bus  # noqa: E402

isolate_tmux_bus()

from model_policy_fixture import not_commercial  # noqa: E402

not_commercial("pgu")  # SYRD-1092: GLM is a Chinese company's model

import psycopg  # noqa: E402

import provider_fallback_ranked_test as walk  # noqa: E402
import ticket_board_write_api_test as fixture  # noqa: E402
from assigned_implementation_queue_test import build_board, workflow  # noqa: E402
from scripts import claude_glm_launch as launch  # noqa: E402
from scripts import (  # noqa: E402
    agent_cli_promotion,
    launch_environment,
    provider_auth_status,
    role_command,
    session_provenance,
    team_launcher,
    workflow_launcher,
)
from scripts.ticket_board import (  # noqa: E402
    listener_health,
    notify_listener as nl,
    pane_activity_gate,
    provider_fallback,
    provider_fallback_ranked as ranked,
    runtime_catalog,
    ticket_complexity,
    workflow_config,
    zai_plan,
    zai_proxy,
)
from temporary_cluster import temporary_cluster  # noqa: E402

CHECKS = 0
ZAI = "https://api.z.ai/api/anthropic"
GOOD_ENDPOINTS = (ZAI, "https://seller.example", "https://seller.example:8443/a/b-c", "https://anthropic.com.example/x",
                  "https://notanthropic.com")
BAD_ENDPOINTS = ("http://api.z.ai/api", "https://api.anthropic.com", "https://anthropic.com/v1", "https://api.anthropic.com:443",
                 "http://localhost:1/", "http://127.0.0.1.example.com/", "https://user:pw@api.z.ai/x", "https://api.z.ai/x?key=1",
                 "https://api.z.ai/x#y", "https://api.z.ai/x\n", "https://", "ftp://api.z.ai", 7)


def check(cond: object, msg: object) -> None:
    global CHECKS
    assert cond, msg
    CHECKS += 1


def raises(kind: type[BaseException], call: Any, words: str) -> None:
    try:
        call()
    except kind as exc:
        check(words in str(exc), f"{words!r} not in {exc}")
        return
    raise AssertionError(f"expected {kind.__name__}: {words}")


def _dec(value: Any) -> Any:
    return value.decode() if isinstance(value, (bytes, memoryview)) else value


def at(text: str) -> float:
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc).timestamp()


def test_zai_words() -> None:
    seen = at("2026-12-23 14:00:00")

    def said(code: str, message: str) -> dict[str, Any]:
        _status, body, _retry = zai_proxy.rewrite_error(429, json.dumps({"error": {"code": code, "message": message}}).encode())
        text = json.loads(body)["error"]["message"]
        return zai_plan.classify(f"API Error: Request rejected (429) · {text}", observed=seen)

    # 23:10 can only be UTC+8's (15:10 UTC): read as UTC it is past the 5 hours the limit covers.
    five = said("1308", "Usage limit reached for 5 hour. Your limit will reset at 2026-12-23 23:10:00")
    check((five["kind"], five["limit"], five["reset_at"]) == ("quota", "five_hour", at("2026-12-23 15:10:00")), five)
    # 18:00 as UTC+8 is already past, so it is UTC's.
    check(said("1316", "x Resets at 2026-12-23 18:00:00.")["reset_at"] == at("2026-12-23 18:00:00"), "the reading still ahead")
    week = said("1310", "Weekly/Monthly Limit Exhausted. Your limit will reset at 2026-12-28 10:00:00")
    check((week["kind"], week["limit"], week["reset_at"]) == ("quota", "weekly", at("2026-12-28 02:00:00")), week)
    # A reset outside the window is no reset to wait for: the board's ordinary recheck decides.
    check(said("1308", "reset at 2027-06-01 00:00:00")["reset_at"] is None, "outside the window")
    check(said("1308", "no time at all")["kind"] == "quota", "still a spent plan")
    for code in ("1302", "1305", "1313", "1200"):
        check(said(code, "busy, limit 2026-12-23 23:10:00")["kind"] == "rate_limit", f"{code} is not an exhausted plan")
    for code in ("1113", "1309"):
        check(said(code, "expired")["kind"] == "billing", code)
    check(zai_plan.classify("Usage limit reached for 5 hour", observed=seen)["kind"] == "other",
          "words without z.ai's code prove nothing")
    retried = {code: zai_proxy.rewrite_error(429, json.dumps({"error": {"code": code, "message": "m"}}).encode())[2]
               for code in ("1308", "1310", "1316", "1317", "1318", "1319", "1320", "1321", "1113", "1309", "1302", "1305", "1313")}
    check([c for c, again in retried.items() if again] == ["1302", "1305", "1313"], retried)
    check(zai_proxy.rewrite_error(502, b"<html>") == (502, b"<html>", True), "what is not z.ai's error is passed on")
    check(zai_proxy.rewrite_error(200, b'{"error":{"code":"1305","message":"m"}}')[0] == 429, "an error is never a success")


def test_where_the_key_may_go() -> None:
    raises(ValueError, lambda: zai_plan.endpoint({}), "declares no endpoint")
    for bad in (b for b in BAD_ENDPOINTS if not str(b).endswith("\n")):  # a variable is stripped
        raises(ValueError, lambda bad=bad: zai_plan.endpoint({zai_plan.ENDPOINT_ENV: str(bad)}), "the role's endpoint")
    for good, host in ((ZAI, "api.z.ai"), ("https://seller.example:8443/api/", "seller.example")):
        url = zai_plan.endpoint({zai_plan.ENDPOINT_ENV: good})
        check(url == good.rstrip("/") and zai_plan.key_path(url, Path("/h")) == Path(f"/h/.config/switchyard/glm-{host}.key"),
              "each endpoint has a key of its own")
    check([zai_plan.points_at_zai(u) for u in (ZAI, "https://z.ai/x", "https://open.bigmodel.cn/api/anthropic", "https://notz.ai/x",
                                               "https://api.anthropic.com", None)] == [True] * 3 + [False] * 3, "z.ai's own hosts, in China too")
    check([zai_plan.speaks_zai(u) for u in (ZAI, "https://seller.example/api", "https://api.z.ai.example/x")] == [True, False, False],
          "z.ai's codes are read from z.ai alone")
    raises(launch.LaunchError, lambda: launch.claude_arguments(["--model", "claude-opus-5-6"]), "runs only GLM models")
    raises(launch.LaunchError, lambda: launch.claude_arguments(["--effort", "high"]), "declares no model")
    check(launch.claude_arguments(["--model=glm-5.4", "-r"]) == (["--model=glm-5.4[1m]", "-r"], "glm-5.4[1m]"), "either spelling")
    check(launch.claude_arguments(["--model", "z-ai/glm-5.4[1m]"])[1] == "z-ai/glm-5.4[1m]", "a seller's own name for it")
    kept = launch.pane_settings(
        {"model": "opus", "env": {"A": "b"}, "apiKeyHelper": "x", "hooks": {"Stop": []}, "theme": "dark",
         "permissions": {"allow": ["Bash"], "deny": ["Read(//etc/x)"]}}, Path("/k/glm-x.key"))
    check(sorted(kept) == ["hooks", "permissions", "theme"] and kept["permissions"] == {
        "allow": ["Bash"], "deny": ["Read(//etc/x)", "Read(//k/*.key)", "Edit(//k/*.key)", "Bash(*glm-x.key*)"]}, kept)
    raises(launch.LaunchError, lambda: launch.claude_arguments(["--model", "glm-5.4", "--settings", "x.json"]), "--settings is")
    raises(launch.LaunchError, lambda: launch.claude_arguments(["--model", "glm-5.4", "--settings={}"]), "--settings is")
    inherited = (
        {"ANTHROPIC_API_KEY": "leak", "ANTHROPIC_MODEL": "claude-opus-5-6", "CLAUDE_CODE_USE_BEDROCK": "1",
         "CLAUDE_CODE_OAUTH_TOKEN": "leak", "NO_PROXY": "a.example", "HOME": "/h"})
    pinned = launch.pinned_environment(inherited, own_config=Path("/h/.claude-glm"), port=9, model="glm-5.4[1m]")
    env = launch.pane_environment(inherited, pinned=pinned, token="NONCE")
    settings = json.loads(launch.pinned_settings(pinned))
    check({k: v for k, v in env.items() if k not in ("HOME", "ANTHROPIC_AUTH_TOKEN")}.items() <= settings["env"].items()
          and "NONCE" not in json.dumps(settings), "all the pane is given outranks a settings file, and the token is in no argument")
    check(all(settings["env"][f"CLAUDE_CODE_USE_{n}"] == "" for n in ("BEDROCK", "VERTEX", "FOUNDRY", "MANTLE", "GATEWAY", "ANTHROPIC_AWS",
              "ANTHROPIC_GOOGLE_CLOUD")) and settings["env"]["ANTHROPIC_UNIX_SOCKET"] == "", "no other service")
    names = [f"ANTHROPIC_DEFAULT_{tier}_MODEL" for tier in ("HAIKU", "SONNET", "OPUS", "FABLE")] + ["CLAUDE_CODE_SUBAGENT_MODEL"]
    check([env.get(name) for name in names] == ["glm-5.4[1m]"] * 5, "every name Claude Code has for a model is GLM's")
    check("leak" not in env.values() and "ANTHROPIC_MODEL" not in env and "CLAUDE_CODE_USE_BEDROCK" not in env
          and env["NO_PROXY"] == "a.example,127.0.0.1", env)


def test_the_pane_keeps_a_directory_of_its_own() -> None:
    with tempfile.TemporaryDirectory(prefix="s1081d.") as raw:
        home, key = Path(raw), Path(raw) / "glm-x.key"
        own, shared = home / ".claude-glm", home / ".claude"
        (home / ".claude.json").write_text(json.dumps({"hasCompletedOnboarding": True, "oauthAccount": {"emailAddress": "a"}}))
        launch.prepare_config_dir(home, key)
        check(own.stat().st_mode & 0o777 == 0o700 and {n: os.readlink(own / n) for n in ("projects", "skills")}
              == {n: str(shared / n) for n in ("projects", "skills")}, "links to the account's transcripts and skills")
        # A login that reached its state file is dropped, and the account's is not carried in.
        (own / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": "b"}, "numStartups": 3}))
        own.chmod(0o755)
        launch.prepare_config_dir(home, key)
        check(own.stat().st_mode & 0o777 == 0o700, "closed to others again")
        kept = json.loads((own / ".claude.json").read_text())
        check("oauthAccount" not in kept and kept["numStartups"] == 3 and kept["hasCompletedOnboarding"] is True, kept)
        # A link to another place is made right; something that is no link is somebody's, and the pane does not start.
        for name in ("projects", "skills"):
            (own / name).unlink()
            (own / name).symlink_to(home)
            launch.prepare_config_dir(home, key)
            check(os.readlink(own / name) == str(shared / name), f"{name}: a wrong link is replaced")
            (own / name).unlink()
            (own / name).mkdir()
            raises(launch.LaunchError, lambda: launch.prepare_config_dir(home, key), "is not the link to")
            (own / name).rmdir()
        login = own / ".credentials.json"
        login.write_text("{}")
        raises(launch.LaunchError, lambda: launch.prepare_config_dir(home, key), "is a Claude login")
        login.unlink()
        real, launch.os.geteuid = launch.os.geteuid, lambda: os.getuid() + 1
        try:
            raises(launch.LaunchError, lambda: launch.prepare_config_dir(home, key), "must be a real directory of this account")
        finally:
            launch.os.geteuid = real
        own.rename(home / "elsewhere")
        own.symlink_to(home / "elsewhere")
        raises(launch.LaunchError, lambda: launch.prepare_config_dir(home, key), "must be a real directory of this account")


def _role(cli: str, home: Path, **env: str) -> Any:
    return team_launcher.RoleConfig(
        role="ops", slot=1, detached=False, tmux_session="syrd-ops", target="syrd-ops:0.0", workdir=str(home), cli=[cli],
        model="glm-5.4" if cli == "claude-glm" else "claude-opus-5-6", model_arg="--model", effort="high", yolo=True,
        extra_args=[], resume_mode="flag", resume_flag="--resume", resume_subcommand="", fresh_session_per_ticket=False,
        live_commands=[], env=env)


def test_launcher() -> None:
    with tempfile.TemporaryDirectory(prefix="s1081w.") as raw:
        home = Path(raw)
        sessions = home / ".local/state/syrd-ticket-board/pane-sessions"
        sessions.mkdir(parents=True)
        (home / ".claude").mkdir()
        settings = home / ".claude/settings.json"

        glm = role_command.cli_command_for_role(_role("claude-glm", home), session_dir=sessions)
        tail = glm[glm.index("claude-glm"):]
        check(tail == ["claude-glm", "--model", "glm-5.4", "--effort", "high", "--dangerously-skip-permissions"], tail)
        plain = role_command.cli_command_for_role(_role("claude", home), session_dir=sessions)
        check(any(a == "-u" and b == "ANTHROPIC_BASE_URL" for a, b in zip(plain, plain[1:])),
              "a claude pane inherits no other endpoint")
        raises(ValueError, lambda: role_command.cli_command_for_role(
            _role("claude", home, ANTHROPIC_BASE_URL="https://api.z.ai/api/anthropic"), session_dir=sessions), "ANTHROPIC_BASE_URL")
        # Wherever Claude Code reads `env` from: the account, the project, and the checkout a worktree belongs to.
        repo, tree, bare = home / "repo", home / "tree", home / "bare.git"
        for command in (["init", "-q", str(repo)], ["-C", str(repo), "commit", "-q", "--allow-empty", "-m", "x"],
                        ["-C", str(repo), "worktree", "add", "-q", "--detach", str(tree)], ["clone", "-q", "--bare", str(repo), str(bare)],
                        ["-C", str(bare), "worktree", "add", "-q", "--detach", str(home / "bare-tree")]):
            subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t.invalid", *command], check=True, capture_output=True)
        (tree / "sub").mkdir()
        for workdir, path in ((tree, settings), (tree, tree / ".claude/settings.json"), (tree, tree / ".claude/settings.local.json"),
                              (tree, repo / ".claude/settings.local.json"), (tree / "sub", repo / ".claude/settings.local.json"),
                              (repo, repo / ".claude/settings.local.json"), (home / "bare-tree", bare / ".claude/settings.local.json")):
            path.parent.mkdir(exist_ok=True)
            for cli in ("claude", "claude-sdk"):
                path.write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": "https://api.z.ai/api/anthropic"}}))
                raises(ValueError, lambda: role_command.cli_command_for_role(_role(cli, workdir), session_dir=sessions),
                       f"{path} sends Claude Code to z.ai")
                role_command.cli_command_for_role(_role("claude-glm", workdir), session_dir=sessions)  # pinned: `--settings`
                path.unlink()
                role_command.cli_command_for_role(_role(cli, workdir), session_dir=sessions)
        settings.write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": "https://gateway.example"}}))
        role_command.cli_command_for_role(_role("claude", home), session_dir=sessions)

        check(session_provenance.role_runtime(_role("claude-glm", home)) == "claude-glm", "its own conversations")
        check(session_provenance.source_runtime({"source": "claude-glm.SessionStart"}) == "claude-glm", "by its hooks' name")

        # Trust the account gave, or gave in the pane's own state.
        check(not team_launcher._workdir_is_trusted("claude-glm", owner_home=home, workdir=home / "w"), "not yet trusted")
        (home / ".claude-glm").mkdir()
        (home / ".claude-glm/.claude.json").write_text(json.dumps({"projects": {str(home / "w"): {"hasTrustDialogAccepted": True}}}))
        check(team_launcher._workdir_is_trusted("claude-glm", owner_home=home, workdir=home / "w"), "trusted in its own state")
        check(not team_launcher._workdir_is_trusted("claude", owner_home=home, workdir=home / "w"), "which is not claude's")

    inherited = {"PATH": "/bin", "CLAUDE_CONFIG_DIR": "/h/.claude-glm", "ANTHROPIC_DEFAULT_OPUS_MODEL": "glm-5.4[1m]",
                 "ANTHROPIC_BASE_URL": "http://127.0.0.1:9", "ANTHROPIC_AUTH_TOKEN": "t"}
    check(launch_environment.launch_environment({**inherited, zai_plan.PANE_ENV: "1"}) == {"PATH": "/bin"},
          "a launch asked for in a GLM pane carries none of it to the other role")
    check("CLAUDE_CONFIG_DIR" in launch_environment.launch_environment(inherited), "an operator's own setting stays")
    # Asked as the owner, whose PATH has no Switchyard directory: found, and not ready for want of a key.
    with tempfile.TemporaryDirectory(prefix="s1081a.") as raw:
        home, me = Path(raw), team_launcher.current_user_name()

        def status() -> str:
            return provider_auth_status._cli_auth_status("claude-glm", owner_user=me, owner_home=home, runner=subprocess.run)

        check(status() == "unauthenticated", "no key")
        keys = home / ".config/switchyard"
        keys.mkdir(parents=True, mode=0o700)
        (keys / "glm-api.z.ai.key").write_text("ZAIKEY-FAKE\n")
        (keys / "glm-api.z.ai.key").chmod(0o600)
        check(status() == "unauthenticated", "a key, and Claude Code never set up")
        (home / ".claude.json").write_text('{"hasCompletedOnboarding": true}')
        if shutil.which("claude", path="/usr/local/bin:/usr/bin:/bin"):
            check(status() == "authenticated", "ready")
            ask = lambda *url: subprocess.run([str(ROOT / "scripts/claude-glm"), "--check-auth", *url], capture_output=True,  # noqa: E731
                                              text=True, env={"HOME": raw, "PATH": "/usr/local/bin:/usr/bin:/bin"})
            check(ask(ZAI).returncode == 0 and ZAI in ask(ZAI).stdout, "for the endpoint named")
            check("glm-seller.example.key is not readable" in ask("https://seller.example/api").stderr, "and for no other")
            (keys / "glm-seller.example.key").write_text("x\n")
            (keys / "glm-seller.example.key").chmod(0o644)
            check(status() == "unauthenticated", "a key others can read is not ready")
    offered = agent_cli_promotion.resolvable_agent_cli_promotions(which=lambda name, path=None: (
        None if path == team_launcher.DEFAULT_PANE_BASE_PATH else f"/home/op/{name}"))
    check(not {"claude-glm", "claude-sdk"} & {v.cli for v in offered} and offered, "nor offered for a host-wide copy")
    text = provider_auth_status.auth_blocker_text("claude-glm", "unauthenticated", "alice", "claude-glm --check-auth")
    check("glm-<the endpoint's host>.key" in text and "claude-glm --check-auth" in text, text)


def test_the_declaration_reaches_the_pane() -> None:
    doc = _workflow({})
    raw = {"project": "pgu", "roles": [{"role": r["name"], "cli": ["claude"], "env": {}} for r in doc["roles"]]}
    entry = lambda d, name, cfg: next(r for r in workflow_launcher.project_roles(cfg, d)["roles"] if r["role"] == name)  # noqa: E731
    check(entry(doc, "ops", raw)["env"].get(zai_plan.ENDPOINT_ENV) == ZAI, "the role's own endpoint, in its launch environment")
    check(zai_plan.ENDPOINT_ENV not in entry(doc, "audit", raw)["env"], "and in no other role's")
    once = workflow_launcher.project_roles(raw, doc)
    check(zai_plan.ENDPOINT_ENV not in entry(_workflow({"runtime": "claude", "endpoint": None}), "ops", once)["env"], "gone with the declaration")


def test_families_levels_and_ranking() -> None:
    check(provider_fallback.model_family("claude-glm", "") == "glm" == provider_fallback.model_family("claude-glm", "glm-5.4"), "family")
    check(provider_fallback.model_family("claude", "claude-opus-5-6") == "claude", "claude's is unchanged")
    for level in (1, 2, 3):
        found = ticket_complexity.resolve_for_role("claude-glm", "z-ai/glm-5.4", level, configured_effort="high")
        check((found.applied, found.model, found.effort) == (False, "z-ai/glm-5.4", "high"), found)
    check(runtime_catalog.default_model("claude-glm") == "glm-5.4", "an added role names its model")
    check("claude-glm" not in team_launcher.SUPPORTED_NEW_PROJECT_CLIS, "`switchyard new` does not offer it")
    check(ranked.order_ranked_providers(ranked.DEFAULT_PROVIDER_RANKING, cur_provider=ranked.provider_id_for("claude-glm", "glm-5.4"))
          == ["claude", "agy-gemini", "codex", "agy-claude"], "a GLM role falls back through the ordinary order")
    check("claude-glm" not in provider_fallback.RUNTIMES, "and none falls back to GLM, whose endpoint is another role's")
    with tempfile.TemporaryDirectory(prefix="s1081p.") as raw:
        (Path(raw) / "7").mkdir()
        (Path(raw) / "7/cmdline").write_bytes(b"/usr/bin/claude\0--model\0glm-5.4[1m]\0--effort\0high\0")
        check(listener_health.model_of(7, proc=Path(raw)) == "glm-5.4", "the live model is the declared one")


def test_socket_owner() -> None:
    """The proxy's question, asked of real sockets: this process holds the client end, and its parent does not."""
    import socket

    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
        with socket.create_connection(("127.0.0.1", port)) as client:
            mine = client.getsockname()[1]
            check(zai_proxy.owned_by(os.getpid(), mine, port), "the process that opened it")
            check(not zai_proxy.owned_by(os.getppid(), mine, port), "no other process")
        check(not zai_proxy.owned_by(os.getpid(), mine, port), "nor anyone once it is closed")


def test_what_the_proxy_forwards() -> None:
    proxy = zai_proxy.ZaiProxy(key="k", upstream="http://127.0.0.1:1", owner_pid=1, model="glm-5.4")
    real, zai_proxy.owned_by = zai_proxy.owned_by, lambda *_a: True
    try:
        def answer(command: str, path: str, model: str = "glm-5.4") -> int:
            request = SimpleNamespace(command=command, path=path, client_address=("127.0.0.1", 1))
            refused = proxy.refusal(request, json.dumps({"model": model}).encode())
            return refused[0] if refused else 200

        check([answer("POST", "/v1/messages?beta=true"), answer("POST", "/v1/messages/count_tokens")] == [200, 200], "messages")
        check([answer("GET", "/v1/messages"), answer("POST", "/v1/files"), answer("GET", "/v1/models")] == [404] * 3, "nothing else")
        check([answer("POST", "/v1/messages", m) for m in ("claude-opus-5-6", "", "glm-5.3-flash")] == [400] * 3, "the declared model only")
    finally:
        zai_proxy.owned_by = real


def test_the_proxy_passes_an_answer_on_as_it_comes() -> None:
    """A streamed answer is on the screen while it is written; and what the endpoint says beside an error is kept."""
    received = threading.Event()
    seen: list[dict[str, str]] = []

    class Endpoint(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            pass

        def do_POST(self) -> None:
            seen.append({k.lower(): v for k, v in self.headers.items()})
            asked = json.loads(self.rfile.read(int(self.headers["content-length"])))["messages"]
            if asked == "busy":
                self.send_response(529)
                self.send_header("Retry-After", "7")
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(b"data: first\n\n")
            self.wfile.flush()
            self.wfile.write(b"data: second\n\n" if received.wait(5) else b"data: the first was held back\n\n")

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Endpoint)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    proxy = zai_proxy.ZaiProxy(key="THEKEY", upstream=f"http://127.0.0.1:{server.server_port}", owner_pid=os.getpid(), model="glm-5.4")
    proxy.start()

    def ask(messages: str) -> http.client.HTTPResponse:
        conn = http.client.HTTPConnection("127.0.0.1", proxy.port, timeout=20)
        conn.request("POST", "/v1/messages", json.dumps({"model": "glm-5.4", "messages": messages}),
                     {"Authorization": f"Bearer {proxy.proxy_token}", "x-api-key": proxy.proxy_token})
        return conn.getresponse()

    try:
        answer = ask("stream")
        first = answer.read1(65536)
        received.set()
        check(first == b"data: first\n\n" and answer.read() == b"data: second\n\n", f"each piece as it comes: {first!r}")
        check(seen[0]["authorization"] == "Bearer THEKEY" and "x-api-key" not in seen[0], "with the key, and no other credential")
        busy = ask("busy")
        check((busy.status, busy.getheader("retry-after"), busy.getheader("x-should-retry")) == (529, "7", None), "when to try again")
        server.shutdown()
        server.server_close()
        try:
            gone = ask("stream").read()
        except http.client.HTTPException as exc:
            gone = repr(exc).encode()
        check(b"127.0.0.1 is not reachable" in gone, f"an endpoint that is not there is named: {gone!r}")
    finally:
        proxy.close()


def _workflow(ops: dict[str, Any], **top: Any) -> dict[str, Any]:
    wf = copy.deepcopy(workflow(ROOT))
    wf.update(top)
    for role in wf["roles"]:
        if role["name"] == "ops":
            role.update({"runtime": "claude-glm", "ephemeral": True, "endpoint": ZAI, **ops})
            for key in [k for k, v in ops.items() if v is None]:
                del role[key]
        elif role["name"] == "audit":
            role.update(runtime="claude", ephemeral=True)
    return wf


def test_board() -> None:
    with temporary_cluster(prefix="s1081pg.") as cluster:
        admin = build_board(fixture, cluster, ROOT, "glm_board")
        app = fixture.TicketBoardApp(
            cluster.root / "frames", cluster.root / "assets", project="pgu", ticket_prefix="PGU",
            database_url=fixture.conninfo(cluster.socket_dir, cluster.port, "glm_board", fixture.SERVICE_ROLE))
        with psycopg.connect(admin, autocommit=True) as conn:
            def one(statement: str, *args: Any) -> Any:
                return _dec(conn.execute(statement, args).fetchone()[0])

            # Python and SQL answer alike, for what is allowed and what is not.
            for label, doc, good in (
                ("ranked", _workflow({"fallbacks": "ranked"}), True),
                ("no endpoint", _workflow({"endpoint": None}), False),
                ("another runtime with an endpoint", _workflow({"runtime": "claude"}), True),
                ("another runtime without one", _workflow({"runtime": "claude", "endpoint": None}), True),
                *((f"endpoint {bad!r}", _workflow({"endpoint": bad}), False) for bad in BAD_ENDPOINTS),
                *((f"endpoint {ok!r}", _workflow({"endpoint": ok}), True) for ok in GOOD_ENDPOINTS),
                ("a fallback to GLM", _workflow({"fallbacks": [{"runtime": "claude-glm", "model": "glm-5.4"}]}), False),
                ("a model entry", _workflow({"fallbacks": [{"runtime": "claude", "model": "claude-opus-5-6"}]}), True),
                ("a glm ranking", _workflow({"fallbacks": "ranked"}, provider_ranking=["glm", "claude"]), False),
            ):
                answers = []
                for judge in (lambda: workflow_config.validate(copy.deepcopy(doc)),
                              lambda: (one("SELECT ticket_board.validate_declared_workflow(%s::jsonb)", json.dumps(doc)),
                                       one("SELECT ticket_board.validate_role_fallbacks(%s::jsonb)", json.dumps(doc)))):
                    try:
                        judge()
                        answers.append(True)
                    except (ValueError, psycopg.Error):
                        answers.append(False)
                check(answers == [good, good], f"{label}: python, sql = {answers}")
            for runtime, model in (("claude-glm", ""), ("claude-glm", "glm-5.4"), ("hermes", "z-ai/glm-5.4"),
                                   ("claude", ""), ("claude", "claude-opus-5-6"), ("codex", "gpt-6.1-sol")):
                check(one("SELECT ticket_board.model_family(%s, %s)", runtime, model)
                      == provider_fallback.model_family(runtime, model), (runtime, model))
            # (SQL answers NULL, not false, for a role with no fallbacks: neither lets it register.)
            for definition in ({"runtime": "claude", "ephemeral": True, "fallbacks": "ranked"},
                               {"runtime": "claude", "ephemeral": True}, {"runtime": "claude-glm"}):
                check(bool(one("SELECT ticket_board.role_allows_runtime(%s::jsonb, 'claude-glm')", json.dumps(definition)))
                      == provider_fallback.role_allows_runtime(definition, "claude-glm"), definition)

            app.apply_workflow(_workflow({"fallbacks": "ranked"}), expected_revision=0, dry_run=False, caller_role="director")
            for role, runtime, pid in (("ops", "claude-glm", 31), ("audit", "claude", 32)):
                conn.execute(
                    "INSERT INTO ticket_board.role_runtime_assignments (role, runtime, actual_target, worktree, session_dir, "
                    "process_pid, process_start_time, process_uid, generation) VALUES (%s, %s, %s, '/tmp', '/tmp', %s, 100, %s, 1) "
                    "ON CONFLICT (role) DO UPDATE SET runtime = EXCLUDED.runtime, process_pid = EXCLUDED.process_pid, "
                    "process_start_time = EXCLUDED.process_start_time, generation = EXCLUDED.generation",
                    (role, runtime, f"pgu-{role}:0.0", pid, os.getuid()))
            now = datetime.now(timezone.utc)
            evidence = {"runtime": "claude-glm", "generation": 1, "pid": 31, "start_time": 100, "session": "s", "target": "pgu-ops:0.0",
                        "source": "claude-glm.StopFailure", "observed_at": now.isoformat(), "turn": "stopfailure:1",
                        "message": "z.ai 1308: Usage limit reached", "limit": "five_hour", "reset_at": None,
                        "grace_seconds": 120, "recheck_seconds": 1800}
            conn.execute("SET ROLE ticket_board_listener")
            noted = one("SELECT ticket_board.note_provider_quota('ops', %s::jsonb)::text", json.dumps(evidence))
            conn.execute("RESET ROLE")
            check(one("SELECT count(*) FROM ticket_board.provider_quota_holds WHERE role = 'ops' AND runtime = 'claude-glm' "
                      "AND state = 'held'") == 1, f"the GLM role is held: {noted}")
            until = "SELECT ticket_board.provider_target_hold_until(%s, '', clock_timestamp())->>'held' = 'true'"
            held = {runtime: one(until, runtime) for runtime in ("claude-glm", "claude", "claude-sdk", "codex")}
            check(held == {"claude-glm": True, "claude": False, "claude-sdk": False, "codex": False},
                  f"a GLM limit holds GLM and no Claude role: {held}")


def test_a_spent_plan_falls_back_and_comes_back() -> None:
    """The listener's own walk: a held GLM implementer goes down the ranking, the Claude reviewer's family last, and
    returns to GLM when the plan does and its ticket is done."""
    with temporary_cluster(prefix="s1081fb.") as cluster:
        admin = build_board(fixture, cluster, ROOT, "glm_walk")
        urls = {role: fixture.conninfo(cluster.socket_dir, cluster.port, "glm_walk", role)
                for role in (fixture.SERVICE_ROLE, "ticket_board_listener")}
        app = fixture.TicketBoardApp(cluster.root / "frames", cluster.root / "assets", project="pgu", ticket_prefix="PGU",
                                     database_url=urls[fixture.SERVICE_ROLE])
        doc = _workflow({"fallbacks": "ranked", "target": "pgu-ops:0.0"})
        app.apply_workflow(doc, expected_revision=0, dry_run=False, caller_role="director")
        live: set[tuple[int, int]] = set()
        app.runtime_process_live = staticmethod(lambda pid, start: (int(pid), int(start)) in live)
        generation = {"ops": 0, "audit": 0}
        targets = {r["name"]: r["target"] for r in doc["roles"] if r["name"] in generation}

        def register(role: str, runtime: str) -> None:
            pid = 51000 + len(live)
            live.add((pid, 100))
            generation[role] = int(app.register_runtime_assignment(
                role=role, runtime=runtime, target=targets[role], worktree="/tmp", session_dir="/tmp", process_pid=pid,
                process_start_time=100, process_uid=os.getuid(), expected_generation=generation[role])["generation"])

        register("ops", "claude-glm")
        register("audit", "claude")
        hooks = cluster.root / "hooks"
        hooks.mkdir()
        for target in targets.values():
            walk._write_hook(hooks, target)
        gate = pane_activity_gate.PaneActivityGate(state_store=nl.PaneHookStateStore(hooks), process_table_reader=lambda: [])
        listener = nl.TicketBoardNotifyListener(conninfo=urls["ticket_board_listener"], sender=lambda _t, _m: None,
                                                activity_gate=gate.is_working, target_exists=lambda _t: True)
        listener.ranked_available_models = walk.DETERMINISTIC_MODELS
        asked: list[dict[str, Any]] = []

        def switcher(meta: dict[str, Any]) -> dict[str, Any]:
            asked.append(meta)
            if meta["action"] == "switch":
                register(meta["role"], meta["fallback_runtime"])
                return {"status": "switched", "runtime": meta["fallback_runtime"], "model": meta["fallback_model"]}
            register(meta["role"], meta["primary_runtime"])
            return {"status": "restored"}

        listener.fallback_switcher = switcher
        was, nl.session_is_live = nl.session_is_live, lambda ident: (ident.pid, ident.start_time) in live
        env = {**os.environ, "TICKET_BOARD_FALLBACK_SWITCH_BACKOFF_SECONDS": "0"}
        try:
            with psycopg.connect(admin, autocommit=True) as conn, \
                    psycopg.connect(urls["ticket_board_listener"], autocommit=True) as lconn:
                def step(now: float) -> dict[str, Any]:
                    listener.refresh_workflow(lconn)
                    check(provider_fallback.run(listener, lconn, environ=env, clock=lambda: now) == 1, f"one switch at {now}: {asked}")
                    return asked[-1]

                fixture.seed_postgres_ticket(admin, "PGU-1", title="t", state="in_progress", assignee="ops")
                conn.execute("INSERT INTO ticket_board.ticket_complexity (ticket_id, complexity) VALUES ('PGU-1', 2)")
                lconn.execute("SELECT ticket_board.record_role_session_clear('PGU-1', 'ops')")  # it is at work on it (SYRD-1167)
                walk._create_hold(conn, "ops", "claude-glm", limit="five_hour")
                first = step(1000.0)
                check((first["role"], first["fallback_runtime"]) == ("ops", "agy") and first["fallback_model"].startswith("gemini-"),
                      f"past claude, the reviewer's family, to the next provider: {first}")
                conn.execute("UPDATE ticket_board.provider_quota_holds SET state = 'ended', end_reason = 'test', "
                             "deadline = clock_timestamp() - interval '1 minute'")
                check(provider_fallback.run(listener, lconn, environ=env, clock=lambda: 1500.0) == 0, "the ticket in hand stays put")
                conn.execute("SET session_replication_role = replica")
                conn.execute("UPDATE ticket_board.tickets SET state = 'done' WHERE id = 'PGU-1'")
                conn.execute("SET session_replication_role = origin")
                back = step(2000.0)
                check(back["action"] != "switch" and back["primary_runtime"] == "claude-glm", f"back to its own plan: {back}")
        finally:
            nl.session_is_live = was


def main() -> int:
    test_zai_words()
    test_where_the_key_may_go()
    test_the_pane_keeps_a_directory_of_its_own()
    test_launcher()
    test_the_declaration_reaches_the_pane()
    test_families_levels_and_ranking()
    test_socket_owner()
    test_what_the_proxy_forwards()
    test_the_proxy_passes_an_answer_on_as_it_comes()
    test_board()
    test_a_spent_plan_falls_back_and_comes_back()
    print(f"OK: SYRD-1081 claude-glm wiring ({CHECKS} checks passed)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
