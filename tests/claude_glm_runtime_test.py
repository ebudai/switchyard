#!/usr/bin/env python3
"""SYRD-1081: a `claude-glm` pane, end to end, through the installed Claude Code and with no network at all.

Each scenario of `fixtures/syrd1081_claude_glm/drive.py` runs in a sandbox of its own -- no network namespace but its
own loopback, its own process ids, HOME, /tmp and /run -- where a stand-in for z.ai answers and a proxy records every
other host asked for. Switchyard's own hook installer makes the hooks. The scenarios do not depend on each other, so
they run side by side; this file judges what each one recorded.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tests"), str(ROOT)]

from scripts.ticket_board import complexity_usage, pane_activity_gate, pane_state, quota_hold  # noqa: E402

SCENARIOS = ("work", "limits", "context", "nokey")
KEY = "ZAIKEY-FAKE-0123456789"
NEEDS = ("bwrap", "tmux", "claude", "curl", "ps")
CHECKS = 0


def check(cond: object, msg: object) -> None:
    global CHECKS
    assert cond, msg
    CHECKS += 1


def run_scenarios(base: Path) -> dict[str, dict[str, Any]]:
    running = {}
    for name in SCENARIOS:
        lab = base / name
        lab.mkdir()
        log = (lab / "log").open("w")
        running[name] = subprocess.Popen(
            ["bwrap", "--unshare-net", "--unshare-pid", "--die-with-parent", "--ro-bind", "/", "/", "--dev", "/dev",
             "--proc", "/proc", "--tmpfs", "/tmp", "--tmpfs", "/home", "--tmpfs", "/run", "--bind", str(lab), "/tmp/lab",
             "--ro-bind", str(ROOT), "/tmp/tree", "--clearenv", "--setenv", "PATH", "/usr/bin:/bin", "python3", "-B",
             "/tmp/tree/tests/fixtures/syrd1081_claude_glm/drive.py", name],
            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
    ended = {name: proc.wait() for name, proc in running.items()}
    for name, code in ended.items():
        assert code == 0, f"scenario {name} ended {code}:\n{(base / name / 'log').read_text()[-1500:]}"
    return {name: json.loads((base / name / "result.json").read_text()) for name in SCENARIOS}


def test_every_request(name: str, found: dict[str, Any], lab: Path) -> None:
    """Acceptance: a GLM model on every request, the configured endpoint only, and the leftover login never used."""
    # (`work` has the model fetch one page: that page's host is asked for, and nobody about it.)
    hosts = {json.loads(line)["path"] for line in found["other_hosts"]}
    check(hosts == ({"page.invalid:443"} if name == "work" else set()),
          f"{name}: something other than the endpoint was asked for: {hosts}")
    check(found["login_untouched"] is True, f"{name}: the account's own login, state or settings changed")
    model = "z-ai/glm-5.4" if name == "context" else "glm-5.4"
    for request in found["api"]:
        check(request["method"] == "POST" and request["path"].startswith("/api/anthropic/v1/messages"), request)
        check(request["model"] == model, f"{name}: a request for another model than the declared one: {request}")
        check(request["auth"] == f"Bearer {KEY}" and request["x_api_key"] is None, f"{name}: {request}")
        check("LEFTOVER" not in (lab / request["file"]).read_text(), f"{name}: the leftover login was sent")
    # The key: in its own file and in the stand-in's record of the header, and nowhere else.
    holders = {str(path.relative_to(lab)) for path in lab.rglob("*") if path.is_file() and not path.is_symlink()
               and KEY.encode() in path.read_bytes()}
    check(holders <= {"api.jsonl", "result.json", "home/.config/switchyard/glm-127.0.0.1.key"},
          f"{name}: the key reached {holders}")
    check(".credentials.json" not in found["glm_dir"], f"{name}: a login in the GLM directory")
    proxies = [row for row in found["left_at_end"] if "claude-glm" in row["args"] and "drive.py" not in row["args"]]
    check(proxies == [], f"{name}: left running after the pane closed: {proxies}")


def test_work(found: dict[str, Any], lab: Path) -> None:
    pane = str(found["pane"])
    root = next(row for row in found["processes"] if row["pid"] == pane)
    check(root["args"].split()[0].endswith("claude") and "scripts/claude-glm" not in root["args"],
          f"the pane's root process is Claude Code itself: {root}")
    check("ANTHROPIC_BASE_URL" in root["args"] and "AUTH_TOKEN" not in root["args"], "its address is pinned, and its token in no argument")
    helpers = [row for row in found["processes"] if row["ppid"] == pane and "claude-glm" in row["args"]]
    check(len(helpers) == 1 and helpers[0]["sid"] == root["sid"], f"its proxy is a helper in the pane's session: {helpers}")
    check(found["started"]["source"] == "startup" and found["started"]["pane_pid"] == found["pane"], found["started"])

    # Busy and idle, filed under this runtime and trusted by the gate; a tool call; the shell guard's hooks ran.
    check(found["turn"]["source"] == "claude-glm.Stop" and found["turn"]["turn_process"]["pane_pid"] == found["pane"],
          found["turn"])
    check(found["turn"]["source"] in pane_activity_gate.IDLE_TURN_END_SOURCES, "a finished turn is an idle pane")
    check([(a["source"], a["pane_pid"]) for a in found["activity"]] == [("claude-glm.PostToolUse", found["pane"])],
          found["activity"])
    check(any(not r["tools"] for r in found["api"]), "Claude Code's own small background requests are answered, by GLM")
    first_main = next(r for r in found["api"] if r["tools"])
    check("MARKERSKILL" in (lab / first_main["file"]).read_text(), "the account's skills are loaded")

    # What a command the model runs can get at.
    check(KEY not in found["tool"] and "LEFTOVER" not in found["tool"], "a command's environment holds no credential")
    check(found["curl"].endswith(" 403") and "only this pane's own Claude Code" in found["curl"],
          f"the pane's token is no use to a command: {found['curl']}")
    check("Permission denied" in found["proc"] and "claude-glm" in found["proc"],
          f"the proxy's environment and files are closed: {found['proc'][:400]}")
    check("denied" in found["read_key"] and KEY not in found["read_key"], found["read_key"])
    check("denied" in found["cat_key"] and KEY not in found["cat_key"], found["cat_key"])
    check("denied" in found["open_key"] and KEY not in found["open_key"], found["open_key"])

    # /clear, then resume, by the ids the hooks recorded.
    check(found["cleared"]["source"] == "clear" and found["cleared"]["session_id"] != found["started"]["session_id"],
          found["cleared"])
    check(found["left_after_exit"] and not [r for r in found["left_after_exit"] if "scripts/claude-glm" in r["args"]],
          "the proxy ends with Claude Code")
    check(found["resumed"]["source"] == "resume" and found["resumed"]["session_id"] == found["cleared"]["session_id"],
          found["resumed"])
    check("second conversation" in found["resumed_request"] and "third message" in found["resumed_request"]
          and "hello there" not in found["resumed_request"], "the resumed conversation is the one after /clear")
    check("model not changed" in found["other_model"], found["other_model"])

    usage = complexity_usage.usage_for_session("claude-glm", "glm-5.4", found["cleared"]["session_id"], home=lab / "home")
    check(usage and usage["output_tokens"] == 14 and usage["cached_input_tokens"] == 10000,
          f"token usage of its two turns, from the account's own transcripts: {usage}")


def test_limits(found: dict[str, Any], lab: Path) -> None:
    check(found["busy"]["source"] == "claude-glm.Stop" and found["busy_requests"] == 2,
          f"a busy service is retried and the turn finishes: {found['busy_requests']}")
    check("provider_error" not in found["busy"], "and leaves no failure behind")
    for word, limit, code in (("QUOTA5H", "five_hour", "1308"), ("QUOTAWEEK", "weekly", "1310")):
        state = found[word]
        check(found[f"{word}_requests"] == 1, f"{word}: an exhausted plan is not asked again: {found[f'{word}_requests']}")
        check(f"z.ai {code}: " in state["provider_error"]["message"], state["provider_error"])
        path = pane_state.PaneHookStateStore(lab / word)
        (lab / word).mkdir()
        recorded = next(p for p in (lab / "pane-state").glob("*.json") if not p.name.endswith(".activity.json"))
        (lab / word / recorded.name).write_text(json.dumps(state))
        read = path.read("g:0.0")
        registration = {"runtime": "claude-glm", "generation": 3, "pid": found["pane"],
                        "start_time": state["last_session_start"]["pane_start_time"]}
        evidence = quota_hold.evidence_for(SimpleNamespace(), "ops", "g:0.0", read, registration)
        check(evidence and evidence["limit"] == limit and evidence["source"] == "claude-glm.StopFailure", evidence)
        check(quota_hold.evidence_for(SimpleNamespace(), "ops", "g:0.0", read, {**registration, "pid": 1}) is None,
              "another process's failure is not this one's")
        check(quota_hold.account_of(read, registration), "GLM panes name the one plan they share")
    check(found["answered"]["source"] == "claude-glm.Stop" and "provider_error" not in found["answered"], found["answered"])


def test_context(found: dict[str, Any], _lab: Path) -> None:
    check(found["at_400k"] and not any("<summary>" in last for last in found["at_400k"]),
          "nothing compacts at 400K of GLM-5.4's 1M")
    check(found["at_990k"], "and it compacts before the 1M is full")


def test_nokey(found: dict[str, Any], _lab: Path) -> None:
    for name, reason in (("no_key", "glm-127.0.0.1.key is not readable"), ("open_key", "unsafe mode 0644"),
                         ("other_host", "glm-example.invalid.key is not readable"), ("no_claude", "not on this role's PATH"),
                         ("first_run", "not finished Claude Code's own first run"),
                         ("no_endpoint", "declares no endpoint"), ("no_model", "declares no model"),
                         ("check_auth", "glm-127.0.0.1.key is not readable")):
        check(found[name]["rc"] == 1 and reason in found[name]["err"], f"{name}: {found[name]}")
        check(KEY not in json.dumps(found[name]), f"{name} names no key")
    check(found["api"] == [] and not [r for r in found["left"] if "scripts/claude-glm" in r["args"]],
          "a role that may not start asks nothing and leaves nothing")


def main() -> int:
    missing = [name for name in NEEDS if shutil.which(name) is None]
    if missing:
        print(f"SKIP: the installed CLI cannot be driven here: {', '.join(missing)} not found")
        return 0
    with tempfile.TemporaryDirectory(prefix="s1081.") as raw:
        base = Path(raw)
        results = run_scenarios(base)
        for name, found in results.items():
            test_every_request(name, found, base / name)
            globals()[f"test_{name}"](found, base / name)
    print(f"OK: SYRD-1081 claude-glm pane through the real CLI ({CHECKS} checks passed)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
