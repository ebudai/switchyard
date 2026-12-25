"""One scenario of a Hermes pane on a free OpenRouter model: the real Hermes in tmux, started by the launcher's own
command in the home the launcher makes, with Switchyard's real hooks and a stand-in OpenRouter.

drive.py SCENARIO, inside the sandbox `hermes_openrouter_test.py` makes: no network, its own process ids, /tmp/lab for
results and this account's home, /tmp/tree for the checkout. Writes /tmp/lab/result.json; the test judges it.
"""
import json
import os
import pwd
import shlex
import subprocess
import sys
import time
from pathlib import Path

LAB, TREE = Path("/tmp/lab"), Path("/tmp/tree")
sys.path[:0] = [str(TREE / "tests"), str(TREE)]
from tmux_bus_isolation import BUS_ENV_KEYS, isolate_tmux_bus  # noqa: E402

isolate_tmux_bus()
HOME = Path(pwd.getpwuid(os.geteuid()).pw_dir)
os.environ["HOME"] = str(HOME)
from scripts import hermes_openrouter, provider_resume, team_launcher  # noqa: E402

WORK, STATE = HOME / "work", LAB / "pane-state"
SESSIONS = HOME / ".local/state/g-ticket-board/pane-sessions"
MODEL, KEY = "z-ai/glm-5.3:free", "sk-or-v1-FAKEKEY0123456789"
API = "http://127.0.0.1:18080/api"
BASE = {
    "HOME": str(HOME), "PATH": f"{TREE}/scripts:/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8",
    "TERM": "xterm-256color", "SHELL": "/bin/bash", "PYTHONDONTWRITEBYTECODE": "1",
    "HTTPS_PROXY": "http://127.0.0.1:18081", "HTTP_PROXY": "http://127.0.0.1:18081",
    # Left over from the account's own use of Hermes: the pane must drop it.
    "OPENROUTER_API_KEY": "sk-or-v1-LEFTOVERENV",
    **{key: os.environ[key] for key in BUS_ENV_KEYS if key in os.environ},
}
result = {}


def role(name="main", model=MODEL, wait="40"):
    env = {hermes_openrouter.ENDPOINT_ENV: API, hermes_openrouter.WAIT_ENV: wait,
           "TICKET_BOARD_PROJECT": "g"}
    return team_launcher.RoleConfig(
        role=name, slot=1, detached=False, tmux_session=f"g-{name}", target=f"g-{name}:0.0", workdir=str(WORK),
        cli=["hermes"], model=model, model_arg="-m", effort="high", yolo=True, extra_args=[], resume_mode="flag",
        resume_flag="--resume", resume_subcommand="", fresh_session_per_ticket=True, live_commands=["hermes"], env=env,
        unset_env=())


def tmux(*words):
    return subprocess.run(["tmux", "-S", str(LAB / "tmux.sock"), *words], env=BASE, capture_output=True, text=True,
                          cwd=WORK).stdout


def screen(name="main"):
    return tmux("capture-pane", "-p", "-J", "-t", f"g-{name}")


def until(ready, what, seconds=90.0):
    """The limit only ends a hang; the scenario goes on as soon as `ready` answers."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        found = ready()
        if found:
            return found
        time.sleep(0.1)
    shown = "\n".join(line.rstrip() for line in screen().splitlines() if line.strip(" ─"))
    raise SystemExit(f"timed out waiting for {what}; state {state()}; the screen was:\n{shown[-2500:]}")


def shows(text, name="main"):
    """The screen once it has `text`: Hermes draws on after its hooks have said the turn over."""
    return until(lambda: (seen := screen(name)) and text in " ".join(seen.split()) and seen, f"{text!r} on the screen")


def state(name="main"):
    try:
        return json.loads((STATE / f"g-{name}_0.0.json").read_text())
    except (OSError, ValueError):
        return {}


def record(name="main"):
    try:
        return json.loads((STATE / f"g-{name}_0.0.openrouter.json").read_text())
    except (OSError, ValueError):
        return {}


def api(path="/api/v1/chat/completions"):
    log = LAB / "api.jsonl"
    rows = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    return [row for row in rows if row["path"] == path]


def turn(text, ends=("hermes.on_session_end",), name="main", seconds=90.0):
    """Type `text`; the pane's state once a hook has said the turn over."""
    before = time.time()
    tmux("send-keys", "-t", f"g-{name}", "-l", text)
    time.sleep(0.3)
    tmux("send-keys", "-t", f"g-{name}", "Enter")
    return until(lambda: (s := state(name)).get("source") in ends and s.get("turn_started_at", 0) > before
                 and s.get("state") == "idle" and s, f"the end of {text[:40]!r}", seconds)


def start(name="main", **more):
    config = role(name, **more)
    home = provider_resume.prepare_hermes_home_for_role(config, session_dir=SESSIONS)
    command = team_launcher.cli_command_for_role(config, session_dir=SESSIONS, pane_state_dir=STATE)
    result[f"{name}_command"] = command
    tmux("kill-session", "-t", f"g-{name}")
    tmux("new-session", "-d", "-x", "170", "-y", "50", "-s", f"g-{name}", "exec " + shlex.join(command), ";",
         "set-option", "-t", f"g-{name}", "remain-on-exit", "on")
    until(lambda: "❯" in screen(name) or "glm-5.3" in screen(name), f"{name}'s prompt")
    until(lambda: record(name).get("free_requests"), "the day's counter")
    time.sleep(1.0)
    return home


def processes():
    rows = subprocess.run(["ps", "-eo", "pid,ppid,args"], capture_output=True, text=True).stdout.splitlines()[1:]
    return [dict(zip(("pid", "ppid", "args"), row.split(None, 2))) for row in rows]


def pane_pid(name="main"):
    return int(tmux("display-message", "-p", "-t", f"g-{name}", "#{pane_pid}").strip())


def run(text, name):
    """Have the model run a shell script in Hermes's terminal; what it printed."""
    script, out = LAB / f"cmd-{name}.sh", LAB / f"cmd-{name}.txt"
    script.write_text(text)
    turn("TOOLCALL:terminal " + json.dumps({"command": f"bash {script} > {out} 2>&1"}) + ":END")
    return out.read_text() if out.exists() else None


def prepare():
    for path in (WORK, HOME / ".hermes", SESSIONS, LAB / "bin"):
        path.mkdir(parents=True, exist_ok=True)
    (HOME / ".hermes/.env").write_text(f"OPENROUTER_API_KEY={KEY}\nOPENAI_API_KEY=sk-OTHERVENDOR\n")
    (HOME / ".hermes/.env").chmod(0o600)
    (HOME / ".hermes/auth.json").write_text(json.dumps({"providers": {}}))
    # What the User's own setup looks like: a paid main model, helpers left to choose for themselves, a paid fallback.
    (HOME / ".hermes/config.yaml").write_text(json.dumps({
        "model": {"default": "anthropic/claude-opus-4", "provider": "openrouter"},
        "fallback_providers": [{"provider": "openrouter", "model": "openai/gpt-5"}],
        "auxiliary": {"title_generation": {"provider": "auto"}, "vision": {"provider": "openrouter", "model": "google/gemini-2.5-flash"},
                      "compression": {"provider": "auto"}},
        "delegation": {"provider": "openrouter", "model": "openai/gpt-5"},
        "provider_routing": {"data_collection": "deny", "sort": "throughput"},
        "security": {"allow_lazy_installs": False},
        # Its hooks say a turn over just before Hermes takes the next message; one typed in between would interrupt it.
        "display": {"busy_input_mode": "queue"}}))
    # A pane's PATH has the account's own programs first, and not /usr/local/bin.
    (HOME / ".local/bin").mkdir(parents=True, exist_ok=True)
    (HOME / ".local/bin/hermes").symlink_to("/usr/local/bin/hermes")
    subprocess.run([str(TREE / "scripts/ticket-board-install-pane-hooks"), "install", "--home", str(HOME),
                    "--bin-path", str(HOME / ".local/bin/ticket-board-pane-idle-hook")],
                   env={**BASE, "TICKET_BOARD_PROJECT": "g", "TICKET_BOARD_PANE_STATE_DIR": str(STATE)}, check=True,
                   capture_output=True)
    return (HOME / ".hermes/config.yaml").read_bytes()


def work():
    """A full ticket's worth: turns, tools, a subagent, compression, a title, and every way to another model."""
    home = start()
    result["pane"], result["home"] = pane_pid(), sorted(os.listdir(home))
    result["config"] = (home / "config.yaml").read_text()
    result["first"] = turn("hello there")
    result["first_screen"] = shows("131.1K")
    result["env"] = run("env; echo ---; cat /proc/$PPID/environ | tr '\\0' '\\n'", "env")
    result["curl"] = run(
        f'for m in "{MODEL}" anthropic/claude-opus-4; do curl -s -m 5 -w " %{{http_code}}\\n" --noproxy "*" '
        f'-H "Authorization: Bearer ${hermes_openrouter.TOKEN_ENV}" '
        '-d "{\\"model\\":\\"$m\\",\\"messages\\":[]}" '
        f'"${hermes_openrouter.ADDRESS_ENV}/chat/completions"; done', "curl")
    turn("TOOLCALL:delegate_task " + json.dumps({"goal": "say hello", "context": "none"}) + ":END")
    # The subagent's own end is a hook too, before the main agent has the result.
    until(lambda: "delegate_task" not in api()[-1]["last"] and api()[-1]["tools"] == api()[0]["tools"], "the subagent's result")
    time.sleep(2)
    for number in range(4):
        turn(f"message {number} " + "word " * 300)
    before = len(api())
    tmux("send-keys", "-t", "g-main", "-l", "/compress")
    time.sleep(0.3)
    tmux("send-keys", "-t", "g-main", "Enter")
    until(lambda: any(not row["tools"] for row in api()[before:]), "a compression request")
    time.sleep(2)
    result["after_compress"] = turn("still there?")
    tmux("send-keys", "-t", "g-main", "-l", "/model anthropic/claude-opus-4")
    time.sleep(0.3)
    tmux("send-keys", "-t", "g-main", "Enter")
    shows("Model switched")
    result["other_model"] = turn("on the other model", ends=("hermes.StopFailure",))
    result["other_model_screen"] = shows("this role runs only its declared free model")
    result["record"], result["processes"] = record(), processes()


def adopted():
    """SYRD-1141: a role given no model, on an account whose default is free and whose helpers choose for themselves. What
    `set-role-runtime` gives it is what runs here."""
    from dataclasses import replace
    from types import SimpleNamespace

    from scripts import hermes_default_model
    from scripts.ticket_board import model_policy

    shared = HOME / ".hermes/config.yaml"
    text = shared.read_text()  # YAML by now: the hooks' installer wrote it again
    assert text.count("anthropic/claude-opus-4") == 1, text
    shared.write_text(text.replace("anthropic/claude-opus-4", MODEL))
    chosen = shared.read_bytes()
    model_policy.REGISTRY_DIR, model_policy.TRUSTED_OWNER_UIDS = LAB, frozenset({os.getuid()})
    (LAB / "g.json").write_text(json.dumps({"commercial": {"value": False}}))
    (LAB / "g.json").chmod(0o600)
    config = SimpleNamespace(project="g", run_as_user="", role_state_isolation=False, session_dir=SESSIONS)
    result["said"] = []
    result["model"], _agreed = hermes_default_model.for_switch(
        config, replace(role(model=""), cli=["codex"]), "", allow_paid=False, can_ask=False, dry_run=False,
        runner=subprocess.run, owner_args=(), input_func=input, print_func=result["said"].append)
    start(model=result["model"])
    turn("hello there")
    turn("TOOLCALL:delegate_task " + json.dumps({"goal": "say hello", "context": "none"}) + ":END")
    until(lambda: "delegate_task" not in api()[-1]["last"] and api()[-1]["tools"] == api()[0]["tools"], "the subagent's result")
    time.sleep(2)
    for number in range(4):
        turn(f"message {number} " + "word " * 300)
    before = len(api())
    tmux("send-keys", "-t", "g-main", "-l", "/compress")
    time.sleep(0.3)
    tmux("send-keys", "-t", "g-main", "Enter")
    until(lambda: any(not row["tools"] for row in api()[before:]), "a compression request")
    time.sleep(2)
    turn("still there?")
    if shared.read_bytes() == chosen:
        shared.write_bytes(kept)  # as the end's own check wants it


def limits():
    """The short limits are waited out in one turn; the day's and the balance end it at once, and are recorded."""
    start(wait="60")
    turn("hello there")
    for word in ("MINUTELIMIT", "BUSY", "LATEBUSY", "FAILS"):
        before = len(api())
        ended = turn(f"{word}:TWICE please")
        rows = [row for row in api()[before:] if row["tools"] and word in row["last"]]  # not Hermes's review of past turns
        result[word] = {"state": ended, "record": record(), "requests": len(rows), "took": rows[-1]["at"] - rows[0]["at"]}
    for word in ("DAYLIMIT", "NOCREDIT", "NOMODEL", "ODD404", "NOKEY", "BAD", "TOOBIG"):
        before = len(api())
        ended = turn(f"{word}:ALWAYS please", ends=("hermes.StopFailure",))
        time.sleep(4)  # Hermes sends a request again after 2 s or more
        result[word] = {"state": ended, "after": state(), "record": record(), "screen": screen(),
                        "requests": len([row for row in api()[before:] if row["tools"] and word in row["last"]])}
        result[f"{word}_answered"] = {"state": turn("working again"), "record": record()}


def shorten():
    """A conversation refused as too long, that Hermes shortens and sends again: the turn is not over in between."""
    start(wait="60")
    for number in range(9):
        turn(f"message {number} " + "word " * 300)
    before, seen = len(api()), []
    tmux("send-keys", "-t", "g-main", "-l", "TOOBIG:ONCE please")
    time.sleep(0.3)
    tmux("send-keys", "-t", "g-main", "Enter")

    def sent():  # with tools, not Hermes's review of past turns
        return [row["messages"] for row in api()[before:] if row["tools"] and "TOOBIG" in row["last"]]

    def over():
        now = [state().get("state"), state().get("source")]
        if not seen or seen[-1] != now:
            seen.append(now)
        return len(sent()) == 2 and now[0] == "idle"
    until(over, "the shortened conversation's answer")
    time.sleep(12)
    over()
    result["seen"], result["sent"] = seen, sent()
    for number in range(9):
        turn(f"more {number} " + "word " * 300)
    before = len(api())
    result["in_vain"] = turn("TOOBIG:ALWAYS please", ends=("hermes.StopFailure",))
    result["sent_in_vain"] = sent()


def busy():
    """A provider that stays busy: the turn ends when the proxy stops waiting, and nothing holds the role."""
    start(wait="12")
    before = len(api())
    ended = turn("BUSY:ALWAYS please", ends=("hermes.StopFailure",))
    time.sleep(4)
    result["ended"], result["after"], result["record"] = ended, state(), record()
    result["requests"], result["screen"] = len([row for row in api()[before:] if row["tools"]]), screen()
    # A turn the User stops while the proxy waits: the proxy gives the request up.
    tmux("send-keys", "-t", "g-main", "-l", "BUSY:ALWAYS again")
    time.sleep(0.3)
    tmux("send-keys", "-t", "g-main", "Enter")
    until(lambda: record().get("waiting"), "the proxy to wait")
    tmux("send-keys", "-t", "g-main", "C-c")
    result["given_up"] = until(lambda: (r := record()).get("waiting") is None and r, "the proxy to stop waiting")
    time.sleep(3)
    result["given_up_requests"] = len([row for row in api() if row["tools"] and "ALWAYS again" in row["last"]])


def refused():
    """What is missing or in the way stops the start, and asks nobody anything."""
    config = role()
    home = provider_resume.prepare_hermes_home_for_role(config, session_dir=SESSIONS)
    command = team_launcher.cli_command_for_role(config, session_dir=SESSIONS, pane_state_dir=STATE)

    def attempt(name, words=command):
        done = subprocess.run(words, env=BASE, capture_output=True, text=True, cwd=WORK, stdin=subprocess.DEVNULL)
        result[name] = {"rc": done.returncode, "err": done.stderr, "out": done.stdout[-300:]}

    own = home / ".env"
    own.write_text("OPENROUTER_API_KEY=sk-or-v1-OWN\n")
    attempt("key_in_home")
    own.unlink()
    kept = (home / "config.yaml").read_text()
    (home / "config.yaml").write_text((HOME / ".hermes/config.yaml").read_text())
    attempt("other_config")
    (home / "config.yaml").write_text(kept)
    attempt("paid_model", [word.replace(":free", "") if word == MODEL else word for word in command])
    env = HOME / ".hermes/.env"
    env.write_text("OPENAI_API_KEY=sk-OTHERVENDOR\n")
    attempt("no_key")
    result["left"] = processes()


def probe():
    """`validate-models` asks the free model, through the same proxy, and leaves no home behind."""
    words = hermes_openrouter.probe_command(MODEL, ["hermes", "-m", MODEL, "--yolo", "-z", "say hello"])
    env = {**BASE, hermes_openrouter.ENDPOINT_ENV: API, hermes_openrouter.WAIT_ENV: "10", "TMPDIR": str(LAB / "tmp")}
    (LAB / "tmp").mkdir()
    for name, text in (("ok", "say hello"), ("day", "DAYLIMIT:ALWAYS"), ("busy", "BUSY:ALWAYS")):
        done = subprocess.run([*words[:-1], text], env=env, capture_output=True, text=True, cwd=WORK, stdin=subprocess.DEVNULL)
        result[name] = {"rc": done.returncode, "out": done.stdout, "err": done.stderr}
    result["left"] = sorted(path.name for path in (LAB / "tmp").iterdir() if path.name.startswith("switchyard"))


if __name__ == "__main__":
    kept = prepare()
    server = subprocess.Popen([sys.executable, "-B", str(Path(__file__).with_name("fake_openrouter.py")), str(LAB), "18080", "18081"])
    time.sleep(0.7)
    try:
        globals()[sys.argv[1]]()
    finally:
        (LAB / "screen.txt").write_text(screen())
        tmux("kill-server")
        end = time.monotonic() + 30
        rig = ("bwrap", "drive.py", "fake_openrouter")
        while (left := [row for row in processes() if "hermes" in row["args"]
                        and not any(word in row["args"] for word in rig)]) and time.monotonic() < end:
            time.sleep(0.2)
        result["left_at_end"] = left
        server.kill()
    result["shared_config_untouched"] = (HOME / ".hermes/config.yaml").read_bytes() == kept
    result["api"], result["asked"] = api(), [json.loads(line) for line in (LAB / "api.jsonl").read_text().splitlines()] \
        if (LAB / "api.jsonl").exists() else []
    others = LAB / "other-hosts.jsonl"
    result["other_hosts"] = [json.loads(line) for line in others.read_text().splitlines()] if others.exists() else []
    (LAB / "result.json").write_text(json.dumps(result, indent=1))
