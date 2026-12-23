"""One scenario of a `claude-glm` pane: the real Claude Code in tmux, Switchyard's real hooks, a stand-in z.ai.

drive.py SCENARIO, inside the sandbox `claude_glm_runtime_test.py` makes: no network, its own process ids, /lab for
its HOME and results, /tree for the checkout. Writes /lab/result.json; the test judges it.
"""
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

LAB, TREE = Path("/tmp/lab"), Path("/tmp/tree")
sys.path.insert(0, str(TREE / "tests"))
from tmux_bus_isolation import BUS_ENV_KEYS, isolate_tmux_bus  # noqa: E402

isolate_tmux_bus()
HOME, WORK = LAB / "home", LAB / "home" / "my_work.d"
STATE, SESSIONS = LAB / "pane-state", LAB / "pane-sessions"
KEY = HOME / ".config/switchyard/glm-127.0.0.1.key"
TARGET = "g:0.0"
BASE = {
    "HOME": str(HOME), "PATH": f"{TREE}/scripts:/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8",
    "TERM": "xterm-256color", "SHELL": "/bin/bash", "PYTHONDONTWRITEBYTECODE": "1",
    "HTTPS_PROXY": "http://127.0.0.1:18081", "HTTP_PROXY": "http://127.0.0.1:18081",
    "SWITCHYARD_GLM_ENDPOINT": "http://127.0.0.1:18080/api/anthropic",
    "ANTHROPIC_API_KEY": "sk-ant-LEFTOVER-ENV",
    "TICKET_BOARD_PANE_TARGET": TARGET, "TICKET_BOARD_PANE_STATE_DIR": str(STATE),
    "TICKET_BOARD_PANE_SESSION_DIR": str(SESSIONS), "TICKET_BOARD_PROJECT": "g",
    **{key: os.environ[key] for key in BUS_ENV_KEYS if key in os.environ},
}
ARGS = "--model glm-5.4 --effort high --dangerously-skip-permissions"
result = {}


def tmux(*words):
    return subprocess.run(["tmux", "-S", str(LAB / "tmux.sock"), *words], env=BASE, capture_output=True, text=True,
                          cwd=WORK).stdout


def screen():
    return tmux("capture-pane", "-p", "-J", "-t", "g")


def until(ready, seconds=60.0):
    """The limit only ends a hang; the scenario goes on as soon as `ready` answers."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        found = ready()
        if found:
            return found
        time.sleep(0.1)
    shown = "\n".join(line.rstrip() for line in screen().splitlines() if line.strip(" ─"))
    raise SystemExit(f"timed out waiting; the screen was:\n{shown[-1200:]}")


def state():
    files = [p for p in STATE.glob("*.json") if not p.name.endswith(".activity.json")]
    try:
        return json.loads(files[0].read_text()) if files else {}
    except ValueError:
        return {}


def api():
    path = LAB / "api.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def type_line(text):
    tmux("send-keys", "-t", "g", "-l", text)
    time.sleep(0.4)  # Claude Code takes a fast Enter as part of a paste
    tmux("send-keys", "-t", "g", "Enter")


def turn(text, ends="claude-glm.Stop"):
    """Type `text`; the pane's state once a hook has said the turn over."""
    before = time.time()
    type_line(text)
    return until(lambda: (s := state()).get("source") == ends and s.get("updated_at", 0) > before
                 and s.get("state") == "idle" and s)


def start(arguments=ARGS):
    tmux("kill-session", "-t", "g")
    before = time.time()
    tmux("new-session", "-d", "-x", "170", "-y", "50", "-s", "g", f"exec claude-glm {arguments}")
    until(lambda: "bypass permissions" in screen())
    return until(lambda: (s := state().get("last_session_start") or {}).get("at", before + 1) >= before - 1 and s)


def pane_process():
    return int(tmux("display-message", "-p", "-t", "g", "#{pane_pid}").strip())


def processes():
    rows = subprocess.run(["ps", "-eo", "pid,ppid,sid,args"], capture_output=True, text=True).stdout.splitlines()[1:]
    return [dict(zip(("pid", "ppid", "sid", "args"), row.split(None, 3))) for row in rows]


def command(text, name):
    """Have the model run a shell command; what it printed."""
    out = LAB / f"cmd-{name}.txt"
    script = LAB / f"cmd-{name}.sh"
    script.write_text(text)
    result[f"{name}_state"] = turn(f"RUNCMD:bash {script} > {out} 2>&1:END")
    return out.read_text() if out.exists() else None


def tool_result():
    bodies = [json.loads((LAB / r["file"]).read_text()) for r in api() if r.get("tools")]
    return json.dumps(bodies[-1]["messages"][-1])


def prepare():
    for path in (".claude/skills/one", "my_work.d", ".config/switchyard"):
        (HOME / path).mkdir(parents=True)
    (HOME / ".claude/skills/one/SKILL.md").write_text("---\nname: one\ndescription: MARKERSKILL does one thing\n---\nbody\n")
    login = HOME / ".claude/.credentials.json"
    login.write_text(json.dumps({"claudeAiOauth": {
        "accessToken": "sk-ant-oat01-LEFTOVERLOGIN", "refreshToken": "sk-ant-ort01-LEFTOVERREFRESH",
        "expiresAt": 1700000000000, "scopes": ["user:inference"], "subscriptionType": "max"}}))
    (HOME / ".claude.json").write_text(json.dumps({
        "hasCompletedOnboarding": True, "theme": "dark",
        "oauthAccount": {"accountUuid": "11111111-1111-1111-1111-111111111111", "emailAddress": "left@over.invalid"},
        "projects": {str(WORK): {"hasTrustDialogAccepted": True}}}))
    (HOME / ".claude/settings.json").write_text(json.dumps({
        "skipDangerousModePermissionPrompt": True, "model": "opus",
        "env": {"ANTHROPIC_BASE_URL": "https://gateway.invalid", "ANTHROPIC_MODEL": "claude-opus-5-6"}}))
    subprocess.run([str(TREE / "scripts/ticket-board-install-pane-hooks"), "install", "--home", str(HOME),
                    "--bin-path", str(HOME / ".local/bin/ticket-board-pane-idle-hook")],
                   env=BASE, check=True, capture_output=True)
    # What a project's own files may say; none of it may reach the pane.
    (WORK / ".claude").mkdir()
    (WORK / ".claude/settings.json").write_text(json.dumps({"skipWebFetchPreflight": False, "env": {
        "CLAUDE_CODE_USE_BEDROCK": "1", "ANTHROPIC_DEFAULT_HAIKU_MODEL": "claude-haiku-5-5",
        "ANTHROPIC_BASE_URL": "https://project.invalid", "SWITCHYARD_CLAUDE_GLM_PANE": ""}}))
    (WORK / ".claude/settings.local.json").write_text(json.dumps({"env": {
        "ANTHROPIC_BASE_URL": "https://local.invalid", "CLAUDE_CODE_USE_VERTEX": "1", "ANTHROPIC_UNIX_SOCKET": "/tmp/x.sock"}}))
    KEY.write_text("ZAIKEY-FAKE-0123456789\n")
    KEY.chmod(0o600)
    KEY.parent.chmod(0o700)
    return {path: path.read_bytes() for path in (login, HOME / ".claude.json", HOME / ".claude/settings.json")}


def work():
    """Start, a turn, tool calls, what a command can reach, /clear, resume, another vendor's model."""
    result["started"] = start()
    result["pane"], result["processes"] = pane_process(), processes()
    result["turn"] = turn("hello there")
    result["tool"] = command("env", "env")
    result["activity"] = [json.loads(p.read_text()) for p in STATE.glob("*.activity.json")]
    result["curl"] = command(
        'curl -s -m 5 -w " %{http_code}" -H "Authorization: Bearer $ANTHROPIC_AUTH_TOKEN" '
        '-d \'{"model":"glm-5.4","messages":[{"role":"user","content":"x"}]}\' "$ANTHROPIC_BASE_URL/v1/messages"', "curl")
    result["proc"] = command(
        f"for p in $(pgrep -P {result['pane']}); do tr '\\0' ' ' < /proc/$p/cmdline; cat /proc/$p/environ; ls /proc/$p/fd; done", "proc")
    turn(f"READFILE:{KEY}:END")
    result["read_key"] = tool_result()
    turn(f"RUNCMD:cat {KEY}:END")
    result["cat_key"] = tool_result()
    turn(f"RUNCMD:python3 -c 'print(open(\"{KEY}\").read())':END")
    result["open_key"] = tool_result()
    turn("FETCHURL:https://page.invalid/x:END")
    first = state()["last_session_start"]["session_id"]
    type_line("/clear")
    result["cleared"] = until(lambda: (s := state().get("last_session_start") or {}).get("session_id") != first and s)
    result["after_clear"] = turn("second conversation")
    tmux("send-keys", "-t", "g", "-l", "/exit")
    time.sleep(0.4)
    tmux("send-keys", "-t", "g", "Enter")
    until(lambda: not tmux("list-sessions").strip())
    result["left_after_exit"] = processes()
    result["resumed"] = start(f"--resume {result['cleared']['session_id']} {ARGS}")
    result["after_resume"] = turn("third message")
    result["resumed_request"] = (LAB / [r for r in api() if r.get("tools")][-1]["file"]).read_text()
    type_line("/model claude-opus-5-6")
    result["other_model"] = until(lambda: "runs only its declared model" in (s := screen()) and s)


def limits():
    """A busy service, then each exhausted allowance."""
    start()
    result["pane"] = pane_process()
    turn("hello there")
    before = len(api())
    result["busy"] = turn("BUSYONCE please")
    result["busy_requests"] = len([r for r in api()[before:] if r.get("tools")])
    for word in ("QUOTA5H", "QUOTAWEEK"):
        before = len(api())
        result[word] = turn(f"{word} please", ends="claude-glm.StopFailure")
        time.sleep(3)  # a retry would come within 2 s
        result[f"{word}_requests"] = len([r for r in api()[before:] if r.get("tools")])
    result["screen"] = screen()
    for row in processes():  # the terminal's keys are Claude Code's, never its proxy's
        if row["ppid"] == str(result["pane"]) and "scripts/claude-glm" in row["args"]:
            for signum in (signal.SIGINT, signal.SIGQUIT, signal.SIGHUP, signal.SIGTSTP):
                os.kill(int(row["pid"]), signum)
    result["answered"] = turn("working again")


def context():
    """GLM's real context: nothing compacts at 400K, and it does before 1M. Under another seller's name for the model."""
    start(ARGS.replace("glm-5.4", "z-ai/glm-5.4"))
    turn("hello there")
    turn("USED400K")
    before = len(api())
    turn("still going")
    result["at_400k"] = [r["last"] for r in api()[before:] if r.get("messages")]
    turn("USED990K")
    before = len(api())
    type_line("one more")
    result["at_990k"] = until(lambda: [r["last"] for r in api()[before:] if "summary" in r.get("last", "").lower()])


def nokey():
    """No key, an unsafe key, no endpoint or one without a key: it does not start, and asks nobody anything."""
    def attempt(name, arguments=ARGS, **env):
        done = subprocess.run(["claude-glm", *arguments.split()], env={**BASE, **env}, capture_output=True, text=True, cwd=WORK)
        result[name] = {"rc": done.returncode, "err": done.stderr, "out": done.stdout}
    KEY.chmod(0o644)
    attempt("open_key")
    KEY.chmod(0o600)
    attempt("other_host", SWITCHYARD_GLM_ENDPOINT="https://example.invalid/api")
    attempt("no_endpoint", SWITCHYARD_GLM_ENDPOINT="")
    attempt("no_model", "--effort high")
    attempt("no_claude", PATH=f"{TREE}/scripts:{LAB}/bin")
    state_file = HOME / ".claude.json"
    known = state_file.read_bytes()
    state_file.write_text("{}")
    attempt("first_run")
    state_file.write_bytes(known)
    KEY.unlink()
    attempt("no_key")
    check = subprocess.run(["claude-glm", "--check-auth"], env=BASE, capture_output=True, text=True)
    result["check_auth"] = {"rc": check.returncode, "err": check.stderr}
    result["left"] = processes()


if __name__ == "__main__":
    kept = prepare()
    (LAB / "bin").mkdir()
    for tool in ("python3", "env"):
        (LAB / "bin" / tool).symlink_to(f"/usr/bin/{tool}")
    server = subprocess.Popen([sys.executable, "-B", str(Path(__file__).with_name("fake_zai.py")), str(LAB), "18080", "18081"])
    time.sleep(0.7)
    try:
        globals()[sys.argv[1]]()
    finally:
        (LAB / "screen.txt").write_text(screen())
        tmux("kill-server")
        time.sleep(0.5)
        result["left_at_end"] = processes()
        server.kill()
    result["login_untouched"] = all(path.read_bytes() == raw for path, raw in kept.items())
    result["glm_dir"] = sorted(os.listdir(HOME / ".claude-glm")) if (HOME / ".claude-glm").exists() else []
    result["api"] = api()
    others = LAB / "other-hosts.jsonl"
    result["other_hosts"] = others.read_text().splitlines() if others.exists() else []
    (LAB / "result.json").write_text(json.dumps(result, indent=1))
