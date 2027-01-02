# Anthropic Monthly API Credits and the `claude-sdk` Runtime

Switchyard can spend a User's monthly Anthropic API credits before falling back
to Claude plan quota or other providers, using the `claude-sdk` pane runtime
backed by Anthropic's Python `claude-agent-sdk` (SYRD-1032, SYRD-1033).

When several projects use the same credits, a host service shares them out, so that no ticket starts on a rest too small
for it: see [Shared allowances](shared-allowances.md).

## Why `claude-sdk` is separate from `claude`

The `claude` CLI runs against a Claude subscription plan (`claude.ai` OAuth).
Exporting `ANTHROPIC_API_KEY` to `claude` breaks plan billing, so Switchyard
forbids `billing: "api_credits"` on `claude` and strips `ANTHROPIC_API_KEY` /
`ANTHROPIC_AUTH_TOKEN` from every `claude` pane.

The `claude-sdk` runtime is the inverse:

* It is **API-key-only** and refuses to start without `ANTHROPIC_API_KEY`.
* It strips Claude OAuth tokens directly from `os.environ` at startup so neither
  the wrapper nor the SDK subprocess can ever silently bill a `claude.ai`
  subscription.
* It keeps the stored conversation for an hour, not an API key's 5 minutes, by
  starting Claude Code with `CLAUDE_CODE_PROMPT_CACHE_TTL=1h` unless that
  variable is already set; sub-agents keep 5 minutes.
* Switchyard injects `ANTHROPIC_API_KEY` at process start via
  `api_credits.py exec` only for the `claude-sdk` pane process—never in shell
  profiles, tmux global env, workflow JSON, git, or argv.
* Inside `claude-sdk`, the real `ANTHROPIC_API_KEY` stays in Python memory
  behind an in-process loopback HTTP reverse proxy (`127.0.0.1:0`) and is
  removed from `os.environ`. The SDK subprocess receives only an ephemeral
  per-pane proxy token and loopback URL, and the `PreToolUse` hook prepends an
  `unset ANTHROPIC_API_KEY ANTHROPIC_BASE_URL ...` via `updatedInput` to every
  `Bash` and `Monitor` tool call (without overriding permission decisions) so
  neither `env` in a tool command nor a model-started `claude` subprocess can
  read credentials or spend credits.
* A connection to that proxy which Claude Code drops, as a stopped turn does,
  prints nothing. Any other failure of a request inside the proxy is one line in
  the pane, `claude-sdk: the loopback proxy failed on a request: ...`, with the
  key and the token redacted.

## 1. Install `claude-agent-sdk` (User-owned host install)

Switchyard does not install Python packages automatically. Install the pinned
SDK package into the dedicated host-wide venv that `claude-sdk` automatically
execs (`/opt/switchyard/claude-sdk-venv`):

```bash
sudo python3 -m venv /opt/switchyard/claude-sdk-venv && sudo /opt/switchyard/claude-sdk-venv/bin/pip install 'claude-agent-sdk==0.2.204'
```

`claude-sdk` is a program of Switchyard's own, staged into the project's command
folder, `/usr/local/lib/switchyard/<project>`, when the project is provisioned
or upgraded. A role's pane has that folder on `PATH`; your own shell does not,
so give the path. As the project's owner account, with your project's name in
place of `syrd`:

```bash
/usr/local/lib/switchyard/syrd/claude-sdk --version
/usr/local/lib/switchyard/syrd/claude-sdk --check-auth
```

The auth check exits 0 once both the SDK install and the key file
(`~/.config/switchyard/anthropic-api-credits.key`, step 2) are there, and
otherwise says which is missing.

## 2. Store the API key outside the repo

Store the Anthropic API key in a tenant-uid-only file outside every repository
and workflow document:

* **Path**: `~/.config/switchyard/anthropic-api-credits.key` (override with
  `SWITCHYARD_ANTHROPIC_API_CREDITS_KEY_FILE` if needed)
* **Permissions**: mode `0600` (readable only by the tenant account), regular
  file (never a symlink), parent directory not group- or world-writable
* **Format**: single non-empty line containing the key and no whitespace

Create it without putting the key into shell history:

```bash
umask 077
mkdir -p ~/.config/switchyard
chmod 700 ~/.config/switchyard
read -rsp 'Anthropic API key: ' key && printf '\n'
printf '%s\n' "$key" > ~/.config/switchyard/anthropic-api-credits.key
unset key
chmod 600 ~/.config/switchyard/anthropic-api-credits.key
```

Switchyard refuses to read the key file if it is a symlink, owned by another
uid, group/world-readable, under a group/world-writable directory, or contains
multiple lines. The key value is never logged, written to the board, or placed
in process arguments.

## 3. Declare one credit-first implementer

Attach `claude-sdk` (with `billing: "api_credits"`) as the primary runtime on
**one** ephemeral implementer, with `claude` (plan quota) and another provider
as ordered fallbacks:

```json
{
  "name": "impl-1",
  "kind": "implementer",
  "active": true,
  "ephemeral": true,
  "runtime": "claude-sdk",
  "billing": "api_credits",
  "target": "syrd-impl-1:0.0",
  "fallbacks": [
    {"runtime": "claude", "model": "claude-opus-5-5", "effort": "high"},
    {"runtime": "agy", "model": "gemini-4-neon-medium"}
  ]
}
```

Notes:

* `billing` is optional and defaults to `"plan"` for all runtimes except
  `claude-sdk`, which always bills against the `anthropic_api_credits`
  allowance.
* Never put `api_key` or `anthropic_api_key` in workflow JSON—validation
  rejects it.
* **Cross-model review independence**: `claude-sdk` and `claude` both belong to
  the `claude` model family. A ticket implemented on `claude-sdk` cannot be
  audited by a `claude` reviewer under cross-model review rules.

## 4. Exhaustion, fallback, refill probe, and restore

When Anthropic returns a credit-exhaustion error (`credit balance is too low` /
`billing_error`):

1. `claude-sdk` emits a `claude-sdk.StopFailure` hook and settles to `idle` so
   the pane is at a safe boundary. A prompt that waits in the pane runs first:
   the pane stays busy until it is over.
2. The board records a quota hold on the `anthropic_api_credits` allowance
   alone—Claude plan panes (`claude`) and `agy` panes are unaffected.
3. The notify listener switches the held implementer at a safe boundary to its
   first unheld fallback (e.g. `claude` plan quota).
4. While the `anthropic_api_credits` hold stands, the listener runs a bounded,
   non-blocking child-process refill probe (`api_credits.py probe`, sending one
   `claude-haiku-5-5` request with `max_tokens=1`) every 4 hours
   (`TICKET_BOARD_API_CREDITS_PROBE_INTERVAL_SECONDS`, default `14400`).
   * While exhausted, the call costs **$0** and defers the hold for another
     interval.
   * On network/auth/key errors, the probe **fails closed** (never clears the
     hold) and retries after a bounded backoff.
   * A **refused key** (HTTP 401 or 403) is not used-up credits. The hold's
     history records it as `credits_probe_refused`, and the Director gets one
     notice naming the roles and the key file: the User has to put a valid key
     there (section 2, "Store the API key outside the repo"). The next notice comes only after the probe has answered
     something else in between, or after the key file has changed.
   * If the listener was down when the hold deadline passed, it still runs the
     refill probe before restoring primary rather than restoring unchecked.
     Until it answers, the credits are shown as held, also when the role has
     moved on to a further fallback.
5. Once the probe receives HTTP 200 (<$0.0001 once per refill), the hold is
   resolved (`credits_refilled`) and the implementer restores to `claude-sdk`
   at its next fresh-session boundary.

Check live status via `GET /api/provider-fallbacks`, which reports
`primary_billing`, `active_billing`, and `credits_allowance` per role.

## 5. Parity with `claude` CLI panes (and known gaps)

### Supported parity

* **Hooks & activity gate**: emits `SessionStart`, `UserPromptSubmit`,
  `PreToolUse`, `PostToolUse`, `Stop`, and `StopFailure` through
  `ticket-board-pane-idle-hook`, giving accurate mid-turn `busy` detection and
  idle settling. Only a turn makes the pane busy. Claude Code also sends
  messages between turns, such as when a background command is stopped or a
  skill file changes, and those leave the pane idle. While a prompt waits in
  the pane the record stays busy from one turn to the next
  (`claude-sdk.Waiting`), also after an interrupted or failed turn, so
  `restart-role`, a model switch and a stop pause wait for the last one.
* **Background commands**: one that finishes while the pane is idle wakes the
  role. Each of its messages is shown as `[background] ...`, with the prompt
  below. A prompt sent meanwhile gets its own reply. Text you were
  typing is put back behind the prompt, where you can go on editing it; the
  board does not type a notice until you send or clear it.
* **What the pane shows**: while a turn runs, one line says so, with the time it
  has taken and the running tool and its short description, for example
  `working 1m 05s · Bash: Run the tests`. It goes away when the turn ends.
  After five minutes without a message from the turn it counts in whole
  minutes, so that the screen holds still and a turn that hangs is still
  reported as stalled. Background work that still runs is named on the line
  above the prompt. Each message the role writes is printed above these lines as
  soon as it is complete, not when the turn ends, and a turn that fails or is
  interrupted leaves what was written on the screen. A sub-agent's text is not
  printed. Replies are wrapped at spaces to the pane's width, with
  Markdown headings, bold, lists, code and tables laid out as text; the
  transcript keeps the Markdown. A board notice is shown by its ticket line.
  After each turn a `usage:` line gives the requests, tokens and dollars for the
  turn and the session. A resumed session's tokens and dollars include its
  earlier runs; its requests are those of this pane.
* **Typing during a turn**: what you type stays on the prompt's row. A line sent
  then, or while a stop is still ending or an earlier line waits to begin, is shown as `queued: ...` and runs after it.
* **Shell guard**: enforces `ticket-board-shell-guard --runtime claude-sdk` on
  every `Bash` and `Monitor` tool call before execution.
* **Skills**: loads `~/.claude/skills/` and project `.claude/skills/` via the
  SDK's `setting_sources=["user", "project"]`.
* **Git identity & bounded background work**: inherits `GIT_CONFIG_PARAMETERS`
  for per-role commit authorship and `switchyard-bounded` on `PATH`.
* **Transcripts & session provenance**: writes Claude-compatible JSONL
  transcripts under `~/.claude/projects/<encoded-cwd>/<session_id>.jsonl`,
  including usage and cost totals, and supports `--resume <session_id>`.

* **Ctrl-C**: stops the running turn, also one Claude Code began itself for a
  background command that finished, and the turns that would follow it at once
  for commands that finished meanwhile. Their news stays in the conversation, and
  the role reads it with its next prompt. A command that finishes later wakes the
  role as before, except during a stop pause: the board interrupts that turn too.
  A prompt that waits is not lost: one sent before Ctrl-C and still waiting for the
  turn, or sent while the stop is under way, runs once the turn has ended. Ctrl-C
  again, before the turn has ended, drops all that waits. Ctrl-C when no turn is running yet, but a line was sent and waits to begin (Enter and Ctrl-C at once), stops that line's turn as it begins: the line stays in the conversation, unanswered, and lines sent behind it still run; Ctrl-C again before then drops those. A slash command such as `/clear` is not stopped this way. The first line of a new pane, and the first after `/clear`,
  waits for a new Claude Code to connect. Ctrl-C in that time waits for the
  connection too, and then stops the turn: the line stays in the conversation.
  Measured at a load of about 100, that took about 2 s. The wait is 30 s at most
  after Ctrl-C. A connection that has not come by then is given up: the pane says
  that the line was not sent, and is idle. It says the same, with the reason,
  when Claude Code fails after the Ctrl-C before it has the line. During a stop pause the
  board interrupts the turn of a prompt sent before Ctrl-C too; it stays in the
  conversation. A Claude Code that does not end its turn within about six seconds is
  replaced, and the next prompt goes to the new one.

### Known parity gaps

* **Terminal UI**: `claude-sdk` is a line-oriented interactive REPL rather than
  Claude Code's full-screen Ink TUI (no vim mode or interactive slash-command
  picker). After a resize, what prints next is wrapped to the new width; what is
  already on the screen is rewrapped by the terminal itself, which can break a
  word.
* **Single-line input / multi-line paste**: each newline in stdin submits one
  prompt, so pasting a multi-line message manually into the pane sends each
  line as a separate turn. Board notices are unaffected because `directorctl`
  delivers long or multi-line notices via a file reference on a single line.
* **Built-in slash commands**: only `/clear`, `/status`, `/usage`, and `/quit`
  are handled inside the pane. Model and effort changes happen at session
  boundaries via `--model` and `--effort`, not mid-session `/model`.
* **Interactive permission menus**: `claude-sdk` runs non-interactively in
  Switchyard panes (enforced by `ticket-board-shell-guard` and permission
  mode); there is no interactive per-tool approval prompt.
* **OAuth / `claude.ai` login**: intentionally unsupported; use the `claude`
  runtime for subscription-billed panes.
* **Desktop IDE plugins**: not loaded; only Switchyard hooks and file-based
  skills are active.
* **Restoring a returned ticket's conversation**: a returned ticket's prior
  conversation cannot be restored inside a running `claude-sdk` pane
  (`session_context.RESUME_COMMANDS` supports `claude` and `copilot` only), so
  the board parks the ticket and notifies the Director, as it does for `codex`
  and `agy`.
